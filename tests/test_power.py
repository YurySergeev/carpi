"""The Pi's power health: the shared readers in carpi_system and the logger's per-drive record."""
import os

import pytest

import carpi_logger as cl
import carpi_system as cs


def _fake_root(tmp_path, throttled=None, temp=None, uptime=None):
    files = {"sys/devices/platform/soc/soc:firmware/get_throttled": throttled,
             "sys/class/thermal/thermal_zone0/temp": temp, "proc/uptime": uptime}
    for rel, text in files.items():
        if text is not None:
            path = tmp_path / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
    return tmp_path


# ---------- readers ----------

# the firmware's folder is named "soc:firmware", which Windows can't create
linux_paths = pytest.mark.skipif(os.name == "nt", reason="':' isn't allowed in Windows file names")


def test_readers_parse_the_kernel_files(tmp_path):
    root = _fake_root(tmp_path, temp="41300\n", uptime="12.34 50.00\n")
    assert cs.read_cpu_temp_c(root) == pytest.approx(41.3)
    assert cs.read_uptime_s(root) == pytest.approx(12.3)


@linux_paths
def test_throttled_bits_come_from_the_firmware_file(tmp_path):
    assert cs.read_throttled(_fake_root(tmp_path, throttled="50005\n")) == 0x50005


def test_throttled_bits_come_from_vcgencmd_without_the_file(monkeypatch):
    monkeypatch.setattr(cs, "_read", lambda path: None)
    monkeypatch.setattr(cs.shutil, "which", lambda name: "/usr/bin/vcgencmd")
    assert cs.read_throttled("/", run=lambda cmd: "throttled=0x50000\n") == 0x50000


def test_readers_return_none_when_a_file_is_missing_or_garbled(tmp_path):
    root = _fake_root(tmp_path, temp="hot", uptime="")
    assert cs.read_throttled(root) is None          # not the real root: vcgencmd isn't tried
    assert cs.read_cpu_temp_c(root) is None
    assert cs.read_uptime_s(root) is None


@linux_paths
def test_the_phone_card_uses_the_same_reader(tmp_path):
    root = _fake_root(tmp_path, throttled="50000", temp="40000", uptime="99.0 1.0")
    s = cs.Sampler(root=root, can="can-missing", disk=tmp_path)
    s.sample()
    assert s.system["throttle"] == {"now": [], "since_boot": ["under-voltage"]}
    assert s.system["uptime_s"] == 99


# ---------- the logger's record ----------

class FakePi:
    """Scripted readings: bits[i] / temps[i] for the i-th reading (the last one repeats)."""

    def __init__(self, bits=(0,), temps=(45.0,), uptime=30.0, fail=False):
        self.bits, self.temps, self.uptime, self.fail, self.reads = list(bits), list(temps), uptime, fail, 0

    def read_throttled(self):
        if self.fail:
            raise OSError("vcgencmd broke")
        value = self.bits[min(self.reads, len(self.bits) - 1)]
        self.reads += 1
        return value

    def read_cpu_temp_c(self):
        return self.temps[min(self.reads - 1, len(self.temps) - 1)]

    def read_uptime_s(self):
        return self.uptime


UV_NOW_AND_SINCE = 0x50005           # under-voltage now + since boot, throttled now + since boot


def test_a_clean_drive(monkeypatch):
    monkeypatch.setattr(cl, "PI", FakePi(bits=[0], temps=[45.0, 52.5, 48.0]))
    pi = cl.PiHealth(up_s=11.84)
    for t in (0, 5, 10):
        pi.sample(t, now=t)
    assert pi.block == {"logger_up_s": 11.8, "drive_start_s": 30.0, "power_flags": [],
                        "under_voltage_first_s": None, "cpu_temp_max_c": 52.5}


def test_under_voltage_mid_drive_is_timed(monkeypatch):
    monkeypatch.setattr(cl, "PI", FakePi(bits=[0, 0, UV_NOW_AND_SINCE, 0x50000]))
    pi = cl.PiHealth(up_s=None)
    for t in (0, 5, 10.04, 15):
        pi.sample(t, now=t)
    assert pi.block["power_flags"] == ["under-voltage", "throttled"]
    assert pi.block["under_voltage_first_s"] == 10.0        # stays: the first time it showed


def test_under_voltage_already_set_when_the_drive_starts(monkeypatch):
    monkeypatch.setattr(cl, "PI", FakePi(bits=[0x10000]))
    pi = cl.PiHealth(up_s=12.0)
    pi.sample(0, now=0)
    assert pi.block["under_voltage_first_s"] == 0.0


def test_readings_are_spaced_out(monkeypatch):
    fake = FakePi()
    monkeypatch.setattr(cl, "PI", fake)
    pi = cl.PiHealth(up_s=None)
    for t in (0, 1, 2, 4.9, 5.1, 6):
        pi.sample(t, now=t)
    assert fake.reads == 2                                   # at 0 and 5.1 (POWER_EVERY = 5)


def test_no_readings_mean_nulls(monkeypatch):
    class Nothing:
        read_throttled = read_cpu_temp_c = read_uptime_s = staticmethod(lambda: None)
    monkeypatch.setattr(cl, "PI", Nothing)
    pi = cl.PiHealth(up_s=None)
    pi.sample(0, now=0)
    assert pi.block == {"logger_up_s": None, "drive_start_s": None, "power_flags": None,
                        "under_voltage_first_s": None, "cpu_temp_max_c": None}


def test_a_failing_reader_never_stops_logging(monkeypatch):
    monkeypatch.setattr(cl, "PI", FakePi(fail=True))
    pi = cl.PiHealth(up_s=10.0)
    pi.sample(0, now=0)                                      # no exception
    assert pi.block["power_flags"] is None
