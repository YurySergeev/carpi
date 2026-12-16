"""carpi_clock.py: where the Pi's time came from, the PiRTC, and setting the time from the GPS."""
import calendar
import json

import pytest

import carpi_clock as cc

DEC16 = calendar.timegm((2026, 12, 16, 3, 4, 5))


def test_the_rtc_ioctls_and_time_struct():
    assert cc.RTC_RD_TIME == 0x80247009 and cc.RTC_SET_TIME == 0x4024700A
    raw = cc.pack_rtc(DEC16)
    assert cc.struct.unpack("9i", raw) == (5, 4, 3, 16, 11, 126, 3, 349, 0)   # a Wednesday, day 350
    assert cc.unpack_rtc(raw) == DEC16
    assert cc.pack_rtc(DEC16 + 0.6) == cc.pack_rtc(DEC16 + 1)                 # whole seconds, rounded


class Rig:
    def __init__(self, tmp, rtc=None, now=DEC16 - 3600):
        self.tmp, self.rtc, self.clock_now, self.set_to, self.rtc_writes, self.logs = tmp, rtc, now, [], [], []
        self.paths = {k: tmp / k for k in ("synchronized", "clock_from_gps", "clock_from_phone", "clock_from_rtc")}
        self.clock = cc.Clock(rtc_dev=tmp / "rtc0", record=tmp / "rtc.json", synced=self.paths["synchronized"],
                              gps=self.paths["clock_from_gps"], phone=self.paths["clock_from_phone"],
                              rtc=self.paths["clock_from_rtc"], now=lambda: self.clock_now,
                              set_time=self._set, read_rtc=self._read, write_rtc=self._write, log=self.logs.append)

    def _set(self, t):
        self.set_to.append(t)
        self.clock_now = t

    def _read(self, dev):
        if self.rtc is None:
            raise OSError("no RTC")
        return self.rtc

    def _write(self, dev, t):
        if self.rtc is None and not (self.tmp / "rtc0").exists():
            raise OSError("no RTC")
        self.rtc_writes.append(t)
        self.rtc = round(t)

    def record(self, set_at, source="ntp"):
        (self.tmp / "rtc.json").write_text(json.dumps({"set_at": set_at, "source": source}))

    def mark(self, name):
        self.paths[name].write_text("")


def test_the_source_goes_internet_gps_phone_rtc(tmp_path):
    r = Rig(tmp_path)
    assert r.clock.source() == "none"
    for name, src in (("clock_from_rtc", "rtc"), ("clock_from_phone", "phone"), ("clock_from_gps", "gps"),
                      ("synchronized", "ntp")):
        r.mark(name)
        assert r.clock.source() == src
    assert cc.source(*(tmp_path / "nothing" for _ in range(4))) == "none"


def test_a_trusted_rtc_sets_the_clock_at_start(tmp_path):
    r = Rig(tmp_path, rtc=DEC16)
    r.record(DEC16 - 86400)
    assert r.clock.at_start() == "rtc"
    assert r.set_to == [DEC16] and r.paths["clock_from_rtc"].exists()


def test_an_rtc_that_already_agrees_isnt_stepped_but_counts(tmp_path):
    r = Rig(tmp_path, rtc=DEC16, now=DEC16 - 0.5)
    r.record(DEC16 - 86400)
    assert r.clock.at_start() == "rtc" and r.set_to == []


@pytest.mark.parametrize("why, rtc, record_at", [
    ("never set by CarPi", DEC16, None),
    ("a dead cell starts at 2000", calendar.timegm((2000, 1, 1, 0, 0, 0)), calendar.timegm((1999, 12, 1, 0, 0, 0))),
    ("behind its last trusted write", DEC16, DEC16 + 600),
    ("behind the time saved at shutdown", DEC16 - 7200, DEC16 - 86400),
])
def test_an_rtc_that_cant_be_trusted_is_left_alone(tmp_path, why, rtc, record_at):
    r = Rig(tmp_path, rtc=rtc)
    if record_at is not None:
        r.record(record_at)
    assert r.clock.at_start() == "none", why
    assert r.set_to == [] and not r.paths["clock_from_rtc"].exists()


def test_no_rtc_or_a_garbled_record_is_none(tmp_path):
    r = Rig(tmp_path)
    r.record(DEC16 - 86400)
    assert r.clock.at_start() == "none"
    r = Rig(tmp_path, rtc=DEC16)
    (tmp_path / "rtc.json").write_text("{oops")
    assert r.clock.at_start() == "none"


def test_with_internet_time_the_rtc_is_written_once(tmp_path):
    r = Rig(tmp_path, rtc=DEC16 - 99)
    r.mark("synchronized")
    assert r.clock.at_start() == "ntp" and r.set_to == []
    r.clock.keep_rtc()
    r.clock.keep_rtc()
    assert r.rtc_writes == [r.clock_now]
    assert json.loads((tmp_path / "rtc.json").read_text()) == {"set_at": r.clock_now, "source": "ntp"}


def test_a_phone_set_clock_is_kept_in_the_rtc_too(tmp_path):
    r = Rig(tmp_path, rtc=DEC16 - 99)
    r.mark("clock_from_phone")
    r.clock.keep_rtc()
    assert json.loads((tmp_path / "rtc.json").read_text())["source"] == "phone"


def test_keep_rtc_without_an_rtc_is_quiet(tmp_path):
    r = Rig(tmp_path)
    r.mark("synchronized")
    r.clock.keep_rtc()
    assert r.rtc_writes == [] and r.logs == [] and not (tmp_path / "rtc.json").exists()


def test_the_gps_sets_the_clock_and_the_rtc_once(tmp_path):
    r = Rig(tmp_path, rtc=DEC16 - 5000)
    assert r.clock.from_gps(DEC16) is True
    assert r.set_to == [DEC16] and r.paths["clock_from_gps"].exists() and r.clock.source() == "gps"
    assert r.rtc_writes == [DEC16]
    assert json.loads((tmp_path / "rtc.json").read_text()) == {"set_at": DEC16, "source": "gps"}
    assert r.clock.from_gps(DEC16 + 50) is False and r.set_to == [DEC16]
    r.clock.keep_rtc()
    assert r.rtc_writes == [DEC16]                       # already written from the GPS


def test_the_gps_corrects_an_rtc_set_clock(tmp_path):
    r = Rig(tmp_path, rtc=DEC16, now=DEC16)
    r.mark("clock_from_rtc")
    assert r.clock.from_gps(DEC16 + 2.5) is True and r.set_to == [DEC16 + 2.5]


def test_a_gps_within_a_second_confirms_without_stepping(tmp_path):
    r = Rig(tmp_path, now=DEC16)
    assert r.clock.from_gps(DEC16 + 0.4) is True and r.set_to == [] and r.clock.source() == "gps"


def test_the_gps_never_overrides_internet_or_phone_time(tmp_path):
    for marker in ("synchronized", "clock_from_phone"):
        r = Rig(tmp_path / marker)
        (tmp_path / marker).mkdir()
        r.paths = {k: tmp_path / marker / k for k in r.paths}
        r.mark(marker)
        assert r.clock.from_gps(DEC16) is False and r.set_to == []


def test_a_gps_date_from_before_2026_is_ignored(tmp_path):
    r = Rig(tmp_path)
    rollover = calendar.timegm((2007, 5, 3, 0, 0, 0))          # a week-rollover date
    assert r.clock.from_gps(rollover) is False and r.set_to == []
    assert r.clock.from_gps(DEC16) is True                      # a good fix later still counts


def test_without_permission_to_set_the_time_it_says_so_once(tmp_path):
    r = Rig(tmp_path)

    def refuse(t):
        raise PermissionError("no CAP_SYS_TIME")

    r.clock.set_time = refuse
    assert r.clock.from_gps(DEC16) is False
    assert r.clock.from_gps(DEC16 + 10) is False
    assert len(r.logs) == 1 and "permission" in r.logs[0] and not r.paths["clock_from_gps"].exists()
