"""The logger against a simulated engine ECU on a python-can virtual bus."""
import csv
from datetime import datetime
import json
import re
import threading
import time
import uuid
from argparse import Namespace

import can
import pytest

import carpi_logger as cl
import carpi_presets as cp
import carpi_sensors

SUPPORTED = {int(k, 16) for k in cp.CATALOG}
# PID -> data bytes after the PID (decoded values are only sanity-checked)
VALUES = {0x0C: [0x0C, 0x80], 0x05: [130], 0x06: [0x88], 0x07: [0x84], 0x15: [0x80, 0xFF],
          0x34: [0x80, 0x00, 0x80, 0x00], 0x44: [0x80, 0x00], 0x23: [0x00, 0x39],
          0x42: [0x36, 0xB0], 0x3C: [0x1F, 0x40], 0x43: [0x00, 0x30], 0x1F: [0x01, 0x00],
          0x03: [0x02, 0x00], 0x2E: [0x1A],
          # car health: light off, 0 codes, EVAP not ready; 1,834 km and 41 warm-ups since codes cleared
          0x01: [0x00, 0x07, 0x65, 0x04], 0x41: [0x00, 0x07, 0x65, 0x05], 0x21: [0, 0], 0x30: [41],
          0x31: [0x07, 0x2A]}
HEALTH_PIDS = {0x01, 0x21, 0x30, 0x31, 0x41}
MISFIRES = {0xA2: (0, 0), 0xA3: (0, 0), 0xA4: (1, 3), 0xA5: (0, 0)}     # MID -> (10-cycle avg, this cycle)
BOOST = [0x03, 0x0C, 0x40, 0x0C, 0x40, 0, 0, 0, 0]       # 98 kPa commanded and actual


class FakeEcu(threading.Thread):
    """Answers Mode 01 on 0x7E8 (multi-frame for 0x70), Mode 06 misfire tests when mode06 is set,
    and sends the gateway keep-alive."""

    def __init__(self, channel):
        super().__init__(daemon=True)
        self.bus = can.Bus(interface="virtual", channel=channel)
        self.supported = set(SUPPORTED)
        self.engine_on = True
        self.stop = False
        self.mode06 = False
        self.codes = None           # {0x03: [b, ...], 0x07: [...]}: code replies after the count byte
        self.services = set()       # every service the logger asked for (single-frame requests)
        self.pending = []           # consecutive frames waiting for the logger's flow control
        self.many = "all"           # several PIDs in one request: "all", "silent", "first" or "refuse"
        self.multi = []             # how many PIDs each multi-PID request named
        self.fc = []                # every flow-control frame the logger sent (first 3 bytes)

    def send(self, data):
        self.bus.send(can.Message(arbitration_id=cl.ENGINE_RX, is_extended_id=False,
                                  data=data + [0xAA] * (8 - len(data))))

    def send_long(self, payload):
        """An ISO-TP multi-frame reply: the first frame now, the rest after flow control."""
        rest = payload[6:]
        self.pending = [[0x21 + i] + rest[i * 7:(i + 1) * 7] for i in range((len(rest) + 6) // 7)]
        self.send([0x10, len(payload)] + payload[:6])

    def answer06(self, mid):
        if mid == cl.MISFIRE_SUPPORT_MID:
            return self.send([6, 0x46, mid, 0x78, 0, 0, 0])          # A2-A5 supported
        if mid not in MISFIRES:
            return self.send([3, 0x7F, 0x06, 0x12])                   # not supported
        avg, this = MISFIRES[mid]
        recs = [mid, 0x0B, 0x24, 0, avg, 0, 0, 0xFF, 0xFF, mid, 0x0C, 0x24, 0, this, 0, 0, 0xFF, 0xFF]
        self.send_long([0x46] + recs)

    def answer(self, pid):
        if pid % 0x20 == 0:                                       # supported-PID bitmap
            bits = 0
            for p in range(pid + 1, pid + 0x21):
                more = p == pid + 0x20 and any(q > p for q in self.supported)
                if p in self.supported or more:
                    bits |= 1 << (31 - (p - pid - 1))
            return self.send([6, 0x41, pid] + list(bits.to_bytes(4, "big")))
        if pid not in self.supported:
            return
        if pid == 0x70:
            return self.send_long([0x41, 0x70] + BOOST)
        data = VALUES.get(pid, [0x40])
        self.send([2 + len(data), 0x41, pid] + data)

    def answer_many(self, pids):
        """Several PIDs in one request (SAE J1979 on CAN): one reply with every supported one."""
        self.multi.append(len(pids))
        if self.many == "silent":
            return
        if self.many == "refuse":
            return self.send([3, 0x7F, 0x01, 0x12])
        payload = [0x41]
        for pid in pids[:1] if self.many == "first" else pids:
            if pid in self.supported and pid % 0x20:
                payload += [pid] + (BOOST if pid == 0x70 else VALUES.get(pid, [0x40]))
        if len(payload) > 7:
            self.send_long(payload)
        elif len(payload) > 1:
            self.send([len(payload)] + payload)

    def run(self):
        next_keepalive = 0.0
        while not self.stop:
            if time.monotonic() > next_keepalive:
                self.bus.send(can.Message(arbitration_id=cl.KEEPALIVE_ID, is_extended_id=True,
                                          data=[0x20, 0x10, 0, 0, 0, 0, 0, 0]))
                next_keepalive = time.monotonic() + 0.5
            rx = self.bus.recv(0.02)
            if rx is None or not self.engine_on or rx.arbitration_id not in (cl.ENGINE_TX, cl.FUNCTIONAL_ID):
                continue
            d = list(rx.data)
            if 1 <= d[0] <= 7:
                self.services.add(d[1])
            if d[0] == 0x30:
                self.fc.append(d[:3])
            if d[0] == 0x30 and self.pending:                      # flow control -> the rest
                for frame in self.pending:
                    self.send(frame)
                self.pending = []
            elif d[0] == 0x02 and d[1] == 0x01:
                self.answer(d[2])
            elif 3 <= d[0] <= 7 and d[1] == 0x01:
                self.answer_many(d[2:1 + d[0]])
            elif d[0] == 0x02 and d[1] == 0x06 and self.mode06:
                self.answer06(d[2])
            elif d[0] == 0x01 and self.codes is not None and d[1] in self.codes:
                body = self.codes[d[1]]
                self.send([2 + len(body), d[1] + 0x40, len(body) // 2] + body)
        self.bus.shutdown()


@pytest.fixture
def rig(tmp_path, monkeypatch):
    monkeypatch.setattr(cl, "PRESET_CHECK_EVERY", 0.2)
    monkeypatch.setattr(cl, "STATUS_FILE_EVERY", 0.2)
    monkeypatch.setattr(cl, "LIVE_FILE_EVERY", 0.2)
    for name in ("GPS_CLOCK", "RTC_CLOCK", "RTC_DEV", "RTC_RECORD"):      # never the Pi's real clock files
        monkeypatch.setattr(cl, name, tmp_path / name.lower())
    monkeypatch.setattr(cl, "make_sensors", lambda clock: carpi_sensors.Sensors(clock=clock))   # nothing fitted
    channel = f"carpi-{uuid.uuid4().hex}"
    args = Namespace(channel=channel, interface="virtual", logdir=str(tmp_path / "logs"),
                     tag_file=str(tmp_path / "tag.txt"),
                     preset_file=str(tmp_path / "active_preset.json"),
                     supported_file=str(tmp_path / "supported.json"),
                     status_file=str(tmp_path / "status.json"),
                     live_file=str(tmp_path / "live.json"), upload_file=str(tmp_path / "upload.json"),
                     end_after=1.0, hz=50, part_mb=40.0, once=True)
    ecu = FakeEcu(channel)
    ecu.start()
    logger = threading.Thread(target=cl.run, args=(args,), daemon=True)
    yield Namespace(args=args, ecu=ecu, logger=logger, store=cp.Store(tmp_path), tmp=tmp_path)
    ecu.stop = True
    ecu.join(2)


def _wait(cond, timeout=10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.05)
    return False


def _status(rig):
    try:
        return json.loads((rig.tmp / "status.json").read_text())
    except (OSError, ValueError):
        return {}


def _live(rig):
    try:
        return json.loads((rig.tmp / "live.json").read_text())
    except (OSError, ValueError):
        return {}


def _drives(rig):
    out = []
    for path in sorted((rig.tmp / "logs").glob("*/*.csv")):
        with open(path, newline="") as f:
            rows = list(csv.DictReader(f))
        meta = json.loads(path.with_suffix(".json").read_text())
        out.append((path, rows, meta))
    return sorted(out, key=lambda d: "follows" in d[2])   # a rollover's second file "follows" the first


def _finish(rig):
    rig.ecu.engine_on = False                     # ignition off
    rig.logger.join(15)
    assert not rig.logger.is_alive()


def test_default_preset_drive(rig):
    rig.store.set_tag("baseline")
    rig.logger.start()
    assert _wait(lambda: _status(rig).get("rows", 0) >= 30)
    assert _status(rig)["preset"] == {"id": "default", "name": "Full (default)"}
    _finish(rig)

    [(path, rows, meta)] = _drives(rig)
    assert meta["complete"] and meta["ended_by"] == "engine_off" and meta["tag"] == "baseline"
    assert meta["preset"]["id"] == "default" and "follows" not in meta
    assert len(meta["fast_pids"]) == 12 and len(meta["slow_pids"]) == 14
    rows = rows[:-1]                     # the last row can be cut short by the ignition going off
    header = list(rows[0])
    assert header[:4] == ["time", "elapsed_s", "clock_ok", "rpm"]
    assert all(float(r["rpm"]) == 800 for r in rows)                       # 0x0C80 / 4
    assert all(float(r["boost_act_kpa"]) == 98 for r in rows)              # multi-frame worked
    slow_cols = ["coolant_c", "iat_c", "ltft_pct", "volts", "baro_kpa", "ambient_c",
                 "fuel_pct", "cat_temp_c", "o2s2_v", "lt_o2s2_trim_pct", "abs_load_pct",
                 "run_time_s", "purge_pct", "fuel_status"]
    assert all(1 <= sum(bool(r[c]) for c in slow_cols) <= 2 for r in rows)   # 14 slow values over 12 rows
    assert {float(r["fuel_status"]) for r in rows if r["fuel_status"]} == {2}          # closed loop
    assert {round(float(r["purge_pct"]), 1) for r in rows if r["purge_pct"]} == {10.2}  # 0x1A
    assert {"0C", "70"} <= set(json.loads((rig.tmp / "supported.json").read_text())["pids"])


def test_rows_read_up_to_six_values_per_request(rig):
    rig.logger.start()
    assert _wait(lambda: _status(rig).get("rows", 0) >= 30)
    assert _status(rig)["per_request"] == 6                # the phone's rate estimate uses it
    _finish(rig)
    [(path, rows, meta)] = _drives(rig)
    assert max(rig.ecu.multi) == 6 and meta["per_request"] == 6 and meta["batch_fallback_s"] is None
    assert all(float(r["rpm"]) == 800 and float(r["boost_act_kpa"]) == 98 for r in rows[:-1])


@pytest.mark.parametrize("many", ["silent", "first", "refuse"])
def test_a_car_that_wont_answer_several_at_once_is_read_one_at_a_time(rig, many):
    rig.ecu.many = many
    rig.logger.start()
    assert _wait(lambda: _status(rig).get("rows", 0) >= 20)
    assert _status(rig)["per_request"] == 1
    _finish(rig)
    [(path, rows, meta)] = _drives(rig)
    assert meta["per_request"] == 1 and isinstance(meta["batch_fallback_s"], (int, float))
    assert all(float(r["rpm"]) == 800 for r in rows[:-1])
    n = len(rig.ecu.multi)
    assert n == cl.BATCH_GIVE_UP                                # then it stopped asking that way


def test_up_to_20_rows_a_second_and_40_mb_parts_by_default():
    assert cl.DEFAULT_HZ == 20.0 and cl.PART_MB == 40.0


def test_a_drive_past_the_part_size_goes_on_in_a_new_part(rig):
    rig.args.part_mb = 0.003                               # 3 KB parts: a few dozen rows each
    rig.logger.start()
    assert _wait(lambda: len(list((rig.tmp / "logs").glob("*/*.csv"))) >= 3)
    _finish(rig)
    drives = _drives(rig)
    names = {f"{p.parent.name}/{p.name}": meta for p, _, meta in drives}
    first = [m for m in names.values() if "follows" not in m]
    assert len(first) == 1 and first[0]["ended_by"] == "part_full"
    parts = [m for m in names.values() if "follows" in m]
    assert all(m["follows"] in names for m in parts)       # each part names the one before it
    assert sum(m["ended_by"] == "part_full" for m in names.values()) == len(names) - 1


def test_preset_change_mid_drive_starts_new_file(rig):
    rig.logger.start()
    assert _wait(lambda: _status(rig).get("rows", 0) >= 20)
    rig.store.activate("pulls")
    assert _wait(lambda: _status(rig).get("preset", {}).get("id") == "pulls")
    assert _wait(lambda: _status(rig).get("rows", 0) >= 20)
    _finish(rig)

    (p1, rows1, meta1), (p2, rows2, meta2) = _drives(rig)
    assert meta1["ended_by"] == "preset_change" and meta1["complete"]
    assert meta2["follows"] == f"{p1.parent.name}/{p1.name}"
    assert meta2["preset"]["id"] == "pulls" and meta2["ended_by"] == "engine_off"
    pulls_cols = [c for pid in cp.BUILTIN["pulls"]["weights"] for c in cp.CATALOG[pid][3]]
    assert list(rows2[0])[3:] == pulls_cols
    assert "volts" in rows1[0] and "volts" not in rows2[0]


def test_bad_preset_file_means_default_and_no_flapping(rig):
    (rig.tmp / "active_preset.json").write_text("{ not json")
    rig.logger.start()
    assert _wait(lambda: _status(rig).get("rows", 0) >= 20)
    time.sleep(0.6)                               # several preset checks
    _finish(rig)
    [(_, _, meta)] = _drives(rig)
    assert meta["preset"]["id"] == "default" and meta["ended_by"] == "engine_off"


def test_unsupported_values_fall_back_to_default(rig):
    rig.store.save({"name": "Ghost", "weights": {"0E": 5}})
    rig.store.activate("ghost")
    rig.ecu.supported.discard(0x0E)
    rig.logger.start()
    assert _wait(lambda: _status(rig).get("rows", 0) >= 10)
    time.sleep(0.6)
    _finish(rig)
    [(_, rows, meta)] = _drives(rig)
    assert meta["preset"]["id"] == "default" and "timing_deg" not in rows[0]



def test_live_snapshot_during_and_after_a_drive(rig):
    rig.logger.start()
    assert _wait(lambda: _status(rig).get("rows", 0) >= 40)   # a few rounds of the slow values
    snap = _live(rig)
    assert snap["state"] == "logging" and snap["drive"].endswith(".csv")
    assert time.time() - snap["updated"] < 2
    values = snap["values"]
    assert not {"time", "elapsed_s", "clock_ok"} & set(values)
    value, age = values["rpm"]
    assert value == 800 and 0 <= age < 2                      # a fast value: read on every row
    assert values["boost_act_kpa"][0] == 98                   # multi-frame value made it too
    assert values["coolant_c"][0] == 90                       # a slow value (130 - 40)
    assert {"rpm", "coolant_c", "volts", "run_time_s"} <= set(values)
    _finish(rig)
    assert _live(rig)["state"] == "ended" and _live(rig)["values"] == {}


def test_unwritable_live_file_never_stops_logging(rig):
    rig.args.live_file = str(rig.tmp / "missing-folder" / "live.json")
    rig.logger.start()
    assert _wait(lambda: _status(rig).get("rows", 0) >= 20)
    _finish(rig)
    [(_, rows, meta)] = _drives(rig)
    assert meta["complete"] and len(rows) >= 20


def test_clock_set_from_the_phone_mid_drive(rig, monkeypatch):
    marker = rig.tmp / "clock_from_phone"
    monkeypatch.setattr(cl, "CLOCK_SYNCED", rig.tmp / "never-synced")
    monkeypatch.setattr(cl, "PHONE_CLOCK", marker)
    rig.logger.start()
    assert _wait(lambda: _status(rig).get("rows", 0) >= 15)
    marker.write_text("1793000000\n")                     # the phone just set the clock
    assert _wait(lambda: _status(rig).get("rows", 0) >= 40)
    _finish(rig)
    [(_, rows, meta)] = _drives(rig)
    flags = [int(r["clock_ok"]) for r in rows]
    assert flags[0] == 0 and flags[-1] == 1
    assert flags == sorted(flags)                         # 0 until the marker, then 1
    start = datetime.fromisoformat(meta["start"])
    corrected = datetime.fromisoformat(meta["start_corrected"])
    assert abs((corrected - start).total_seconds()) < 5   # same clock here, so nearly equal


def test_no_start_correction_when_the_clock_was_good_all_along(rig, monkeypatch):
    synced = rig.tmp / "synchronized"
    synced.write_text("")
    monkeypatch.setattr(cl, "CLOCK_SYNCED", synced)
    monkeypatch.setattr(cl, "PHONE_CLOCK", rig.tmp / "no-marker")
    rig.logger.start()
    assert _wait(lambda: _status(rig).get("rows", 0) >= 15)
    _finish(rig)
    [(_, rows, meta)] = _drives(rig)
    assert all(r["clock_ok"] == "1" for r in rows) and "start_corrected" not in meta


def test_purge_and_fuel_system_decoding():
    [(col, purge)] = cl.PIDS[0x2E]
    assert col == "purge_pct" and purge(bytes([0x80])) == pytest.approx(50.2, abs=0.1)
    [(col, status)] = cl.PIDS[0x03]
    assert col == "fuel_status" and status(bytes([2, 0])) == 2 and status(bytes([1, 0])) == 1
    assert status(bytes([64, 0])) is None and status(bytes([0, 0])) is None    # not a standard code


def test_purge_and_fuel_system_are_in_the_catalog_and_the_trim_study():
    assert cp.CATALOG["2E"][2] == cp.CATALOG["03"][2] == "Fueling"
    weights = cp.BUILTIN["fuel-trim"]["weights"]
    assert weights["2E"] == 6 and weights["03"] == 6
    assert cp.BUILTIN["default"]["weights"]["2E"] == 1


def test_utc_offset_format():
    off = cl.utc_offset(datetime(2026, 11, 2, 12, 0))
    assert re.fullmatch(r"[+-]\d\d:\d\d", off)
    z = datetime(2026, 11, 2, 12, 0).astimezone().strftime("%z")
    assert off == f"{z[:3]}:{z[3:]}"


def test_each_drive_reloads_the_zone_and_records_its_offset(rig, monkeypatch):
    calls = []
    monkeypatch.setattr(cl.time, "tzset", lambda: calls.append(1), raising=False)
    rig.logger.start()
    assert _wait(lambda: _status(rig).get("rows", 0) >= 5)
    _finish(rig)
    [(_, rows, meta)] = _drives(rig)
    assert calls and re.fullmatch(r"[+-]\d\d:\d\d", meta["utc_offset"])


def _meta_now(rig):
    files = sorted((rig.tmp / "logs").glob("*/*.json"))
    return json.loads(files[0].read_text()) if files else {}


def test_publishing_off_from_the_start_marks_the_drive_private(rig):
    (rig.tmp / "upload.json").write_text('{"auto": true, "publish": false}')
    rig.logger.start()
    assert _wait(lambda: _status(rig).get("rows", 0) >= 5)
    _finish(rig)
    [(_, rows, meta)] = _drives(rig)
    assert meta["publish"] is False


def test_publishing_switched_off_mid_drive_sticks(rig):
    upload = rig.tmp / "upload.json"
    rig.logger.start()
    assert _wait(lambda: _status(rig).get("rows", 0) >= 5)
    assert "publish" not in _meta_now(rig)
    upload.write_text('{"publish": false}')
    assert _wait(lambda: _meta_now(rig).get("publish") is False, timeout=3)   # written at once
    upload.write_text('{"publish": true}')                  # back on: this drive stays private
    time.sleep(0.6)
    _finish(rig)
    [(_, rows, meta)] = _drives(rig)
    assert meta["publish"] is False


def test_no_upload_settings_means_no_publish_key(rig):
    rig.logger.start()
    assert _wait(lambda: _status(rig).get("rows", 0) >= 5)
    _finish(rig)
    [(_, rows, meta)] = _drives(rig)
    assert "publish" not in meta


def test_each_drive_records_the_pis_power_health(rig, monkeypatch):
    class Pi:                                   # a Pi that has seen under-voltage since boot
        read_throttled = staticmethod(lambda: 0x10000)
        read_cpu_temp_c = staticmethod(lambda: 47.2)
        read_uptime_s = staticmethod(lambda: 31.4)
    monkeypatch.setattr(cl, "PI", Pi)
    rig.logger.start()
    assert _wait(lambda: _status(rig).get("rows", 0) >= 5)
    _finish(rig)
    [(_, rows, meta)] = _drives(rig)
    assert meta["pi"] == {"logger_up_s": 31.4, "drive_start_s": 31.4, "power_flags": ["under-voltage"],
                          "under_voltage_first_s": 0.0, "cpu_temp_max_c": 47.2}


def test_each_drive_records_the_cars_health(rig):
    rig.ecu.supported |= HEALTH_PIDS
    rig.ecu.mode06 = True
    rig.ecu.codes = {0x03: [], 0x07: [0x21, 0x87]}               # nothing stored, P2187 pending
    rig.logger.start()
    assert _wait(lambda: (_status(rig).get("car") or {}).get("misfires") is not None)
    assert _status(rig)["car"] == {"mil": False, "codes": 0, "ready": 6, "monitors": 7, "not_ready": ["evap"],
                                   "km_cleared": 1834, "warmups": 41, "misfires": [0, 0, 3, 0],
                                   "misfires_avg": [0, 0, 1, 0], "dtcs": [], "pending": ["P2187"]}
    _finish(rig)
    [(_, rows, meta)] = _drives(rig)
    car = meta["car"]
    assert (car["mil"], car["dtc_count"], car["km_with_mil"], car["warmups_since_cleared"]) == (False, 0, 0, 41)
    assert car["ready"]["evap"] is False and car["this_drive"]["catalyst"] is False
    assert car["misfires"] == {"this_cycle": [0, 0, 3, 0], "avg_10": [0, 0, 1, 0]}
    assert (car["codes"], car["pending"]) == ([], ["P2187"])
    assert {0x01, 0x03, 0x06, 0x07} <= rig.ecu.services and 0x04 not in rig.ecu.services   # never clears codes
    assert all(float(r["rpm"]) == 800 for r in rows[:-1])        # the rows carried on around the reads


def test_a_car_without_these_values_records_nulls(rig):
    rig.logger.start()                                            # no health PIDs, no Mode 06
    assert _wait(lambda: _status(rig).get("rows", 0) >= 5)
    _finish(rig)
    [(_, rows, meta)] = _drives(rig)
    assert set(meta["car"].values()) == {None}


def test_meta_reaches_the_card_before_the_rename(tmp_path, monkeypatch):
    """A power cut right after a drive's first .json write left a 0-byte file (Nov 7): the
    rename reached the SD card before the data did. The temp file must be fsynced first."""
    events = []
    real_fsync, real_replace = cl.os.fsync, cl.os.replace
    monkeypatch.setattr(cl.os, "fsync", lambda fd: (events.append("fsync"), real_fsync(fd)))
    monkeypatch.setattr(cl.os, "replace", lambda a, b: (events.append("replace"), real_replace(a, b)))
    path = tmp_path / "drive-120000.json"
    cl.write_meta(path, {"start": "2026-11-07T22:05:22", "rows": 0})
    assert "replace" in events and "fsync" in events[:events.index("replace")]
    assert json.loads(path.read_text(encoding="utf-8"))["start"] == "2026-11-07T22:05:22"
    assert not path.with_suffix(".json.tmp").exists()


# ---------- GPS, motion sensor, clock ----------

class AlwaysFix:
    """A GPS tracker with a fresh fix at every moment, at 54 km/h."""
    def latest(self, now, max_age=0.5):
        return {"t": now, "utc": None, "lat": 41.5, "lon": -81.5, "kph": 54.0, "heading": 90.0,
                "alt_m": 300.0, "sats": 9, "hdop": 0.8}

    def state(self, now):
        return ("fix", 9, 0.8)


class Reader:
    def __init__(self, tracker=None):
        self.tracker = tracker

    def take(self):
        return [(0.10, 0.0, 1.0, 0.0, 0.0, 2.0)] * 3

    def ok(self, now=None):
        return True

    def stop(self):
        pass


def _with_sensors(monkeypatch, tmp_path):
    aligner = carpi_sensors.carpi_imu.Aligner(tmp_path / "align.json")
    aligner.up, aligner.forward, aligner.source = (0, 0, 1), (1, 0, 0), "saved"
    monkeypatch.setattr(cl, "make_sensors", lambda clock: carpi_sensors.Sensors(
        gps=Reader(AlwaysFix()), imu=Reader(), clock=clock, aligner=aligner))


def test_nothing_fitted_means_the_same_drive_as_before(rig):
    rig.logger.start()
    assert _wait(lambda: _status(rig).get("rows", 0) >= 10)
    _finish(rig)
    [(path, rows, meta)] = _drives(rig)
    assert not set(rows[0]) & set(carpi_sensors.COLUMNS)
    assert "gps" not in meta and "imu" not in meta and meta["clock"] in ("ntp", "phone", "none")
    assert not (rig.tmp / "logs" / "gps").exists()
    assert _status(rig)["sensors"] == {"gps": {"state": "none"}, "imu": {"state": "none"},
                                       "clock": meta["clock"]}


def test_gps_and_motion_columns_the_private_track_and_the_records(rig, monkeypatch):
    _with_sensors(monkeypatch, rig.tmp)
    rig.logger.start()
    assert _wait(lambda: _status(rig).get("rows", 0) >= 30)
    assert _wait(lambda: (_status(rig).get("sensors") or {}).get("gps", {}).get("state") == "fix")
    assert _live(rig)["values"]["accel_fwd_g"][0] == 0.1
    _finish(rig)
    [(path, rows, meta)] = _drives(rig)
    assert set(carpi_sensors.COLUMNS) <= set(rows[0])
    assert not any(carpi_sensors.is_position(c) for c in rows[0])         # never a position in a drive
    assert all(r["gps_speed_kph"] == "54.0" and r["accel_fwd_g"] == "0.1" for r in rows)
    assert rows[0]["imu_gz_dps"] == "2.0" and rows[0]["yaw_dps"] == "2.0"
    [track] = (rig.tmp / "logs" / "gps").glob("*/track-*.csv")
    assert track.parent.name == path.parent.name and track.stem[6:] == path.stem[6:]
    with open(track, newline="") as f:
        points = list(csv.DictReader(f))
    assert points and points[0]["lat"] == "41.5" and points[0]["lon"] == "-81.5"
    assert meta["gps"]["fix_pct"] == 100.0 and meta["gps"]["sats_max"] == 9
    assert meta["imu"]["aligned"] and meta["imu"]["source"] == "saved"


def test_a_gps_set_clock_counts_as_trusted(rig, monkeypatch):
    monkeypatch.setattr(cl, "CLOCK_SYNCED", rig.tmp / "never-synced")
    monkeypatch.setattr(cl, "PHONE_CLOCK", rig.tmp / "no-phone")
    (rig.tmp / "gps_clock").write_text("1797000000\n")
    rig.logger.start()
    assert _wait(lambda: _status(rig).get("rows", 0) >= 5)
    _finish(rig)
    [(_, rows, meta)] = _drives(rig)
    assert all(r["clock_ok"] == "1" for r in rows) and meta["clock"] == "gps"
