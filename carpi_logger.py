#!/usr/bin/env python3
"""
carpi_logger.py - CarPi drive logger for the Audi A3 8V (EA888 Gen3).

Runs forever as a systemd service and writes one CSV per drive.

  WAIT    Listen only. Never transmits while the car's CAN bus is asleep, so the
          Pi can't keep the car awake and drain the battery.
  DETECT  Bus traffic seen (e.g. the gateway keep-alive 0x17F00010) -> ask the
          engine ECU if it's on. Limited number of tries per wake-up.
  LOG     Engine answered -> read its supported PIDs, open a new CSV, poll the values
          in the active preset, each as often as its weight says (carpi_presets.py).
  END     Engine silent for --end-after seconds (ignition off) -> close the file.

Presets: ~/carpi/active_preset.json picks the values and their weights (set from the phone
through carpi_ble.py; no file = the built-in default, the original 12 fast + 12 slow PIDs). If it
changes mid-drive, the current CSV is closed ("ended_by": "preset_change") and a new one starts
right away with the new values ("follows": the previous file).

Output (default ~/carpi/logs/), one folder per day, e.g. logs/2026-09-26/:
  drive-HHMMSS.csv    one row per poll loop; slow columns are blank on rows where
                      they weren't sampled (pandas: df.ffill())
  drive-HHMMSS.json   metadata: tag, supported PIDs, rows, duration. Refreshed every 30 s;
                      "complete": false means power was cut before the drive ended cleanly.
  The day and time come from the Pi's clock: without the PiRTC fitted, until NTP syncs they
  can be off (see clock_ok).
  clock_ok column     1 once the Pi's clock can be trusted: synced from the internet, set from the
                      GPS or the phone, or from a trusted PiRTC (carpi_clock.py; the .json's
                      "clock" says which). Rows with 0 may have wrong wall-clock times; elapsed_s
                      is always right.
GPS and motion sensor (carpi_sensors.py), when plugged in: extra columns (GPS speed, altitude,
heading, satellites; g-forces in the car's directions once the sensor is aligned, and its raw
axes). The position goes only into the private track, logs/gps/<day>/track-HHMMSS.csv, once a
second; never into the drive CSV.
Tag drives for before/after comparisons by putting one word in ~/carpi/tag.txt
(e.g. "pre-pcv"). The tag is copied into each new drive's metadata.

Uploads (carpi_sync.py): if publishing is switched off on the phone (~/carpi/upload.json) at any
moment during a drive, its metadata gets "publish": false and the public analyzer leaves it out.

Status for the phone: /run/carpi/status.json (state, current file, rows, request rate), and
/run/carpi/live.json (latest reading of every value, rewritten twice a second while logging) for
the Live tab. Both on tmpfs, so they cost the SD card nothing.

Read-only: standard OBD-II Mode 01 requests, same as any scan tool, plus five Mode 06 requests
for misfire counts (06 A0, 06 A2-A5; CarHealth). A preset can only choose among the PIDs below. Engine.read_did (UDS 0x22, also read-only) is used only by
probe_oil.py until the oil-temperature identifier is confirmed on the car.
"""
import argparse
import csv
import json
import os
import signal
import time
from datetime import datetime, timedelta
from pathlib import Path

import can

import carpi_clock
import carpi_presets
import carpi_sensors
import carpi_sync
import carpi_system

FUNCTIONAL_ID = 0x7DF   # "any OBD ECU"
ENGINE_TX = 0x7E0       # physical request ID for the engine ECU (also where flow control goes)
ENGINE_RX = 0x7E8       # engine ECU replies
KEEPALIVE_ID = 0x17F00010

REPLY_TIMEOUT = 0.10    # engine normally answers in 10-30 ms
DETECT_EVERY = 3.0      # seconds between "are you on?" checks while the bus is awake
DETECT_TRIES = 40       # per wake-up (~2 min), then stay silent until the bus sleeps and wakes
QUIET_RESET = 10.0      # this many seconds of bus silence = car asleep -> re-arm detection
FSYNC_EVERY = 5.0
META_EVERY = 30.0      # refresh the .json so a power cut loses at most this much metadata
CLOCK_SYNCED = Path("/run/systemd/timesync/synchronized")  # exists once NTP has set the clock
PHONE_CLOCK = Path("/run/carpi/clock_from_phone")          # carpi_admin.py: the phone set the clock
GPS_CLOCK = carpi_clock.FROM_GPS                           # the logger set it from the GPS
RTC_CLOCK = carpi_clock.FROM_RTC                           # ... or from the PiRTC at start-up
RTC_DEV = carpi_clock.RTC_DEV
RTC_RECORD = carpi_clock.RECORD                            # when CarPi last set the PiRTC
RTC_KEEP_EVERY = 60.0  # write the PiRTC once the time is good (internet, GPS, phone)
SENSORS_STATUS_EVERY = 1.0
STATUS_EVERY = 15.0
PRESET_CHECK_EVERY = 1.0
STATUS_FILE_EVERY = 2.0
LIVE_FILE_EVERY = 0.5   # latest values for the phone's Live tab (it asks twice a second)
POWER_EVERY = 5.0       # seconds between readings of the Pi's power flags and CPU temperature
UNDER_VOLTAGE_SINCE_BOOT = 1 << carpi_system.THROTTLE_PAST_SHIFT
PI = carpi_system       # where PiHealth reads from (tests swap in a fake)
NOT_VALUES = {"time", "elapsed_s", "clock_ok"}


def u16(d, i):
    return d[i] * 256 + d[i + 1]


DEFAULT_HZ = 20.0       # max rows a second (several values per request make ~15-20 possible)
PART_MB = 40.0          # a drive's CSV this big ends and the drive goes on in a new part ("follows")
MAX_PER_REQUEST = 6     # SAE J1979: one Mode 01 request on CAN names at most six PIDs
FC_SEPARATION_MS = 5    # ISO-TP flow control: ms the engine waits between a long reply's frames
BATCH_GIVE_UP = 3       # failed batches in a row before the rest of the drive goes one value at a time


def split_reply(payload, lengths):
    """A Mode 01 reply (41 pid data pid data ...) -> {pid: data}. ValueError if it isn't one, names a
    PID without a known length, or is cut short."""
    if not payload or payload[0] != 0x41:
        raise ValueError("not a Mode 01 reply")
    out, i = {}, 1
    while i < len(payload):
        pid = payload[i]
        if pid not in lengths:
            raise ValueError(f"PID 0x{pid:02X} has no known length")
        n = lengths[pid]
        if i + 1 + n > len(payload):
            raise ValueError(f"PID 0x{pid:02X} cut short")
        out[pid] = bytes(payload[i + 1:i + 1 + n])
        i += 1 + n
    return out


FUEL_STATUS = {1, 2, 4, 8, 16}


# pid: [(column, decoder(data_after_pid) -> value or None), ...]
PIDS = {
    0x04: [("load_pct", lambda d: d[0] * 100 / 255)],
    0x05: [("coolant_c", lambda d: d[0] - 40)],
    0x06: [("stft_pct", lambda d: (d[0] - 128) * 100 / 128)],
    0x07: [("ltft_pct", lambda d: (d[0] - 128) * 100 / 128)],
    0x0B: [("map_kpa", lambda d: d[0])],
    0x0C: [("rpm", lambda d: u16(d, 0) / 4)],
    0x0D: [("speed_kph", lambda d: d[0])],
    0x0E: [("timing_deg", lambda d: d[0] / 2 - 64)],
    0x0F: [("iat_c", lambda d: d[0] - 40)],
    0x11: [("throttle_pct", lambda d: d[0] * 100 / 255)],
    0x15: [("o2s2_v", lambda d: d[0] / 200),
           ("o2s2_trim_pct", lambda d: None if d[1] == 0xFF else (d[1] - 128) * 100 / 128)],
    0x1F: [("run_time_s", lambda d: u16(d, 0))],
    0x23: [("rail_kpa", lambda d: u16(d, 0) * 10)],
    0x2F: [("fuel_pct", lambda d: d[0] * 100 / 255)],
    0x33: [("baro_kpa", lambda d: d[0])],
    0x34: [("lambda", lambda d: u16(d, 0) * 2 / 65536),
           ("o2s1_ma", lambda d: u16(d, 2) / 256 - 128)],
    0x3C: [("cat_temp_c", lambda d: u16(d, 0) / 10 - 40)],
    0x42: [("volts", lambda d: u16(d, 0) / 1000)],
    0x43: [("abs_load_pct", lambda d: u16(d, 0) * 100 / 255)],
    0x44: [("lambda_cmd", lambda d: u16(d, 0) * 2 / 65536)],
    0x46: [("ambient_c", lambda d: d[0] - 40)],
    0x49: [("pedal_pct", lambda d: d[0] * 100 / 255)],
    0x56: [("lt_o2s2_trim_pct", lambda d: (d[0] - 128) * 100 / 128)],
    0x2E: [("purge_pct", lambda d: d[0] * 100 / 255)],
    # Fuel system 1: 1 open loop (cold), 2 closed loop, 4 open loop (load or fuel cut),
    # 8 open loop (fault), 16 closed loop with a fault. Anything else is left blank.
    0x03: [("fuel_status", lambda d: d[0] if d[0] in FUEL_STATUS else None)],
    # Boost pressure control: multi-frame reply. Absolute kPa; boost psi = (kPa - baro) / 6.895
    0x70: [("boost_cmd_kpa", lambda d: u16(d, 1) / 32 if d[0] & 0x01 else None),
           ("boost_act_kpa", lambda d: u16(d, 3) / 32 if d[0] & 0x02 else None)],
}
assert {f"{p:02X}" for p in PIDS} == set(carpi_presets.CATALOG), "PIDS and CATALOG disagree"


def clock_source():
    """Where the time came from: ntp | gps | phone | rtc | none (carpi_clock.py)."""
    return carpi_clock.source(CLOCK_SYNCED, GPS_CLOCK, PHONE_CLOCK, RTC_CLOCK)


def clock_ok():
    """1 once the wall clock can be trusted: internet, GPS, phone, or a trusted PiRTC."""
    return int(clock_source() != "none")


def make_clock():
    return carpi_clock.Clock(rtc_dev=RTC_DEV, record=RTC_RECORD, synced=CLOCK_SYNCED, gps=GPS_CLOCK,
                             phone=PHONE_CLOCK, rtc=RTC_CLOCK, log=log)


def make_sensors(clock):
    """Whatever GPS and motion sensor are plugged in (none on a PC: drives are as before)."""
    return carpi_sensors.discover(clock, log)


def utc_offset(local):
    """The Pi's offset from UTC at a naive local time, as "-05:00"."""
    z = local.astimezone().strftime("%z")          # "-0500"
    return f"{z[:3]}:{z[3:5]}"


def log(msg):
    print(f"{datetime.now():%H:%M:%S} {msg}", flush=True)


class SnapshotFile:
    """A small JSON file for carpi_ble.py, replaced atomically (tmp file + rename). Best effort:
    a missing or read-only folder just means no snapshot, never a logger crash."""

    def __init__(self, path, what):
        self.path = Path(path).expanduser() if path else None
        self.what = what
        self.warned = False

    def write(self, obj):
        if self.path is None:
            return
        try:
            tmp = self.path.with_name(self.path.name + ".tmp")
            tmp.write_text(json.dumps(dict(obj, updated=time.time())))
            os.replace(tmp, self.path)
        except OSError as e:
            if not self.warned:
                log(f"{self.what} file {self.path} not writable ({e}); phone {self.what} off")
                self.warned = True


class StatusFile(SnapshotFile):
    """State, current file, rows and request rate, for the phone's dashboard."""

    def __init__(self, path):
        super().__init__(path, "status")
        self.fields = {"state": "waiting", "req_per_s": None}
        self.last = 0.0

    def update(self, force=False, **fields):
        self.fields.update(fields)
        now = time.monotonic()
        if self.path is None or (not force and now - self.last < STATUS_FILE_EVERY):
            return
        self.last = now
        self.write(self.fields)


class LiveFile(SnapshotFile):
    """The latest reading of every value in the current drive, for the phone's Live tab:
    {"state", "drive", "values": {column: [value, seconds since it was read]}}."""

    def __init__(self, path):
        super().__init__(path, "live")

    def logging(self, drive, latest, seen_at):
        now = time.monotonic()
        values = {c: [v, round(now - seen_at[c], 2)] for c, v in latest.items() if c in seen_at}
        self.write({"state": "logging", "drive": drive, "values": values})

    def ended(self):
        self.write({"state": "ended", "drive": None, "values": {}})


class PiHealth:
    """The Pi's own health over one drive, kept in the drive's .json as "pi": when the logger came
    up and when the drive started (seconds after the kernel started), the power flags raised since
    boot (they stay set, so a dip between readings still shows), when under-voltage first showed in
    this drive, and the peak CPU temperature. It's saved with the regular .json refresh, never the
    moment a flag appears: the supply sags as the ignition turns off, and that last-second dip
    shouldn't flag every drive. A reading that fails leaves its field null; logging goes on."""

    def __init__(self, up_s):
        self.block = {"logger_up_s": _round1(up_s), "drive_start_s": _round1(self._try(PI.read_uptime_s)),
                      "power_flags": None, "under_voltage_first_s": None, "cpu_temp_max_c": None}
        self.last = None

    @staticmethod
    def _try(read):
        try:
            return read()
        except Exception:       # never stop a drive over a health reading
            return None

    def sample(self, elapsed_s, now):
        if self.last is not None and now - self.last < POWER_EVERY:
            return
        self.last = now
        bits = self._try(PI.read_throttled)
        if bits is not None:
            self.block["power_flags"] = carpi_system.throttle_flags(bits)["since_boot"]
            if bits & UNDER_VOLTAGE_SINCE_BOOT and self.block["under_voltage_first_s"] is None:
                self.block["under_voltage_first_s"] = _round1(elapsed_s)
        temp = self._try(PI.read_cpu_temp_c)
        if temp is not None:
            peak = self.block["cpu_temp_max_c"]
            self.block["cpu_temp_max_c"] = temp if peak is None else max(peak, temp)


def _round1(x):
    return None if x is None else round(float(x), 1)


# ---------- the car's own health: Mode 01 status values and Mode 06 misfire counts ----------

CAR_EVERY = 60.0        # seconds between readings of the light, the monitors and the misfire counts
# Readiness monitors (SAE J1979, PID 01 and 41). Byte B bits 0-2: available, bits 4-6: not complete.
MONITORS_B = ["misfire", "fuel_system", "components"]
# Spark ignition, bytes C (available) and D (not complete), bit 0 first
MONITORS_CD = ["catalyst", "heated_catalyst", "evap", "secondary_air", "ac", "o2_sensor", "o2_heater", "egr_vvt"]
# Mode 06, the only requests approved (Dec 15): which misfire tests exist, and cylinders 1-4
MISFIRE_SUPPORT_MID = 0xA0
MISFIRE_MIDS = [0xA2, 0xA3, 0xA4, 0xA5]
TID_AVG_10, TID_THIS_CYCLE = 0x0B, 0x0C   # average of the last 10 driving cycles / this (or the last) one
# Trouble codes, read-only (approved Dec 16): Mode 03 stored, Mode 07 pending. Never Mode 04, which clears them.
CODE_SERVICES = {"codes": 0x03, "pending": 0x07}
CODES_EVERY = 300.0     # seconds between code reads, besides the drive's start and a change in the count


def decode_dtcs(data):
    """A Mode 03/07 reply (after 43/47) -> ["P0171", ...]. On CAN the codes follow a count byte; a
    reply without it is accepted too. 2 bytes per code; empty slots (0000) are dropped. None if the
    reply doesn't fit either layout."""
    if not data:
        return None
    if len(data) == 1 + 2 * data[0]:
        raw = data[1:]
    elif len(data) % 2 == 0:
        raw = data
    else:
        return None
    codes = []
    for i in range(0, len(raw), 2):
        a, b = raw[i], raw[i + 1]
        if a or b:
            codes.append(f"{'PCBU'[a >> 6]}{(a >> 4) & 3}{a & 0xF:X}{b:02X}")
    return codes


def mil_and_codes(data):
    """PID 01 byte A: (check-engine light on, stored-code count), or (None, None)."""
    if not data:
        return None, None
    return bool(data[0] & 0x80), data[0] & 0x7F


def monitors(data):
    """PID 01 / 41 bytes B-D -> {monitor: complete} for the monitors this engine has, or None."""
    if data is None or len(data) < 4:
        return None
    b, c, d = data[1], data[2], data[3]
    out = {name: not b & (0x10 << i) for i, name in enumerate(MONITORS_B) if b & (1 << i)}
    if b & 0x08:        # compression ignition: bytes C and D name other monitors (this car is petrol)
        return out
    out.update({name: not d & (1 << i) for i, name in enumerate(MONITORS_CD) if c & (1 << i)})
    return out


def u16_or_none(data):
    return u16(data, 0) if data is not None and len(data) >= 2 else None


def u8_or_none(data):
    return data[0] if data else None


def supported_mids(data):
    """06 A0: the misfire test IDs (A1-C0) the engine supports."""
    if data is None or len(data) < 4:
        return set()
    bits = int.from_bytes(data[:4], "big")
    return {0xA1 + i for i in range(32) if bits & (1 << (31 - i))}


def misfire_counts(mid, data):
    """One cylinder's Mode 06 reply -> (this cycle, average of the last 10), None where missing.
    The reply is 9-byte records (MID, TID, unit, value, min, max); Engine.request already took off
    the first MID. Anything laid out differently records nothing rather than a guess."""
    if not data:
        return None, None
    raw = bytes([mid]) + bytes(data)
    if len(raw) % 9 or any(raw[i] != mid for i in range(0, len(raw), 9)):
        return None, None
    found = {raw[i + 1]: u16(raw, i + 3) for i in range(0, len(raw), 9)}
    return found.get(TID_THIS_CYCLE), found.get(TID_AVG_10)


class CarHealth:
    """The car's own health over one drive, kept in the drive's .json as "car": the check-engine
    light and stored-code count, the readiness monitors (since codes were cleared, and this drive),
    distance and warm-ups since codes were cleared, distance with the light on, and Mode 06 misfire
    counts per cylinder. Read once at the drive's start and every CAR_EVERY seconds. Read-only
    requests only, and only Mode 01 values the car lists as supported; Mode 06 stops for the drive
    when the engine doesn't answer it. A request that fails leaves its field null."""

    def __init__(self, engine, supported):
        self.engine, self.supported = engine, set(supported)
        self.block = {"mil": None, "dtc_count": None, "ready": None, "this_drive": None,
                      "km_since_cleared": None, "warmups_since_cleared": None, "km_with_mil": None,
                      "misfires": None, "codes": None, "pending": None}
        self.mids = []
        self.last = None
        self.codes_read = None          # when the codes were last read
        self.codes_count = None         # the stored-code count they were read at

    def _ask(self, pid, service=0x01):
        if service == 0x01 and pid not in self.supported:
            return None
        try:
            return self.engine.request(pid, service)
        except Exception:       # never stop a drive over a health reading
            return None

    def _read_codes(self, now):
        for key, service in CODE_SERVICES.items():
            try:
                self.block[key] = self.engine.read_codes(service)
            except Exception:
                self.block[key] = None
        self.codes_read, self.codes_count = now, self.block["dtc_count"]

    def start(self, now):
        b = self.block
        b["km_with_mil"] = u16_or_none(self._ask(0x21))
        b["warmups_since_cleared"] = u8_or_none(self._ask(0x30))
        b["km_since_cleared"] = u16_or_none(self._ask(0x31))
        mids = supported_mids(self._ask(MISFIRE_SUPPORT_MID, 0x06))
        self.mids = [m for m in MISFIRE_MIDS if m in mids]
        self.update(now, force=True)

    def update(self, now, force=False):
        """Read the values that change during a drive; True if it did (at most every CAR_EVERY)."""
        if not force and self.last is not None and now - self.last < CAR_EVERY:
            return False
        self.last = now
        data = self._ask(0x01)
        if data is not None:
            self.block["mil"], self.block["dtc_count"] = mil_and_codes(data)
            self.block["ready"] = monitors(data)
        this_drive = monitors(self._ask(0x41))
        if this_drive is not None:
            self.block["this_drive"] = this_drive
        if (self.codes_read is None or self.block["dtc_count"] != self.codes_count
                or now - self.codes_read >= CODES_EVERY):
            self._read_codes(now)
        if self.mids:
            counts = [misfire_counts(m, self._ask(m, 0x06)) for m in self.mids]
            if all(c == (None, None) for c in counts):
                self.mids = []          # not answering: stop asking for the rest of this drive
            else:
                self.block["misfires"] = {"this_cycle": [c[0] for c in counts], "avg_10": [c[1] for c in counts]}
        return True

    def summary(self):
        """A compact copy for status.json, so the phone's status reply stays small."""
        b = self.block
        ready = b["ready"] or {}
        misfires = b["misfires"] or {}
        return {"mil": b["mil"], "codes": b["dtc_count"], "ready": sum(ready.values()), "monitors": len(ready),
                "not_ready": [name for name, done in ready.items() if not done],
                "km_cleared": b["km_since_cleared"], "warmups": b["warmups_since_cleared"],
                "misfires": misfires.get("this_cycle"), "misfires_avg": misfires.get("avg_10"),
                "dtcs": b["codes"], "pending": b["pending"]}


class NegativeResponse(Exception):
    """The engine refused a UDS request (7F <service> <code>)."""
    MEANINGS = {
        0x11: "the service isn't supported",
        0x12: "the sub-function isn't supported",
        0x13: "the request has the wrong length",
        0x22: "conditions aren't right (e.g. engine state)",
        0x31: "this identifier isn't supported",
        0x33: "security access is required",
        0x7F: "not available in the current diagnostic session",
    }

    def __init__(self, code):
        self.code = code
        super().__init__(f"0x{code:02X}: {self.MEANINGS.get(code, 'unknown reason')}")


class Engine:
    """Talks to the engine ECU over SocketCAN, with minimal ISO-TP for multi-frame replies."""

    def __init__(self, bus):
        self.bus = bus
        self.req_id = ENGINE_TX
        self.last_activity = 0.0
        self.requests = 0
        self.separation = FC_SEPARATION_MS   # ms between a long reply's frames (probe_rate.py)

    def recv(self, timeout):
        rx = self.bus.recv(timeout=timeout)
        if rx is not None:
            self.last_activity = time.monotonic()
        return rx

    def drain(self):
        while self.recv(0) is not None:
            pass

    def _send(self, arb_id, data):
        try:
            self.bus.send(can.Message(arbitration_id=arb_id, is_extended_id=False,
                                      data=data + [0x55] * (8 - len(data))), timeout=0.05)
            return True
        except can.CanError:
            return False

    def _transact(self, req, req_id=None):
        """Send one single-frame request (up to 7 bytes) and return the engine's reply payload,
        reassembled if it's multi-frame, or None if nothing came back."""
        self.drain()
        self.requests += 1
        if not self._send(self.req_id if req_id is None else req_id, [len(req)] + list(req)):
            return None
        return self._receive(REPLY_TIMEOUT)

    def _receive(self, timeout):
        """One reply from the engine (minimal ISO-TP), or None."""
        deadline = time.monotonic() + timeout
        buf, expected, seq = None, 0, 1
        while (remaining := deadline - time.monotonic()) > 0:
            rx = self.recv(remaining)
            if rx is None:
                break
            if rx.arbitration_id != ENGINE_RX or rx.is_extended_id or not rx.data:
                continue
            d = bytes(rx.data)
            kind = d[0] >> 4
            if kind == 0:                                    # single frame
                return d[1:1 + (d[0] & 0x0F)]
            if kind == 1:                                    # first frame -> send flow control
                expected = ((d[0] & 0x0F) << 8) | d[1]
                buf, seq = bytearray(d[2:8]), 1
                self._send(ENGINE_TX, [0x30, 0x00, self.separation])    # block size 0, then the gap
                deadline = time.monotonic() + REPLY_TIMEOUT
            elif kind == 2 and buf is not None:              # consecutive frame
                if (d[0] & 0x0F) != (seq & 0x0F):
                    return None
                seq += 1
                buf += d[1:8]
                if len(buf) >= expected:
                    return bytes(buf[:expected])
                deadline = time.monotonic() + REPLY_TIMEOUT
        return None

    def request(self, pid, service=0x01):
        """One Mode 01 request. Returns the data bytes after the PID, or None."""
        p = self._transact([service, pid])
        if p is not None and len(p) >= 2 and p[0] == service + 0x40 and p[1] == pid:
            return p[2:]
        return None

    def request_many(self, pids, lengths):
        """One Mode 01 request for 2-6 PIDs (lengths: each one's reply length). {pid: data} with every
        one of them, or None: no reply, refused, unreadable, or some missing."""
        if not 2 <= len(pids) <= MAX_PER_REQUEST:
            raise ValueError(f"2 to {MAX_PER_REQUEST} PIDs per request")
        p = self._transact([0x01] + list(pids))
        try:
            got = split_reply(p, lengths) if p is not None else None
        except ValueError:
            return None
        return got if got is not None and set(got) == set(pids) else None

    def read_codes(self, service):
        """Trouble codes: service 0x03 (stored) or 0x07 (pending), read-only. A list, or None."""
        if service not in CODE_SERVICES.values():
            raise ValueError(f"not a code-reading service: {service:#04x}")
        p = self._transact([service])
        if p is not None and len(p) >= 1 and p[0] == service + 0x40:
            return decode_dtcs(p[1:])
        return None

    def read_did(self, did, pending_wait=2.0):
        """UDS ReadDataByIdentifier (0x22) for one identifier, on the engine's physical address,
        in whatever diagnostic session the engine is already in. Returns the data bytes after the
        identifier, or None if there was no reply. Raises NegativeResponse if the engine refuses.
        Read-only by definition: 0x22 can't change anything in the ECU."""
        hi, lo = did >> 8, did & 0xFF
        p = self._transact([0x22, hi, lo], req_id=ENGINE_TX)
        give_up = time.monotonic() + pending_wait
        while p is not None and p[:3] == bytes([0x7F, 0x22, 0x78]) and time.monotonic() < give_up:
            p = self._receive(give_up - time.monotonic())   # "response pending": the answer follows
        if p is None:
            return None
        if len(p) >= 3 and p[0] == 0x7F and p[1] == 0x22:
            raise NegativeResponse(p[2])
        if len(p) >= 3 and p[0] == 0x62 and p[1] == hi and p[2] == lo:
            return bytes(p[3:])
        return None

    def detect(self):
        """Is the engine ECU answering? Tries physical addressing first, then functional."""
        for req_id in (ENGINE_TX, FUNCTIONAL_ID):
            self.req_id = req_id
            data = self.request(0x00)
            if data is not None and len(data) >= 4:
                return True
        self.req_id = ENGINE_TX
        return False

    def supported(self):
        pids, base = set(), 0x00
        while base <= 0xC0:
            data = self.request(base)
            if data is None or len(data) < 4:
                break
            bits = int.from_bytes(data[:4], "big")
            pids.update(base + i + 1 for i in range(32) if bits & (1 << (31 - i)))
            if (base + 0x20) not in pids:
                break
            base += 0x20
        return pids


class RowReader:
    """Reads a row's PIDs, up to MAX_PER_REQUEST per request (the engine answers them in one reply),
    split by the reply lengths learned at the drive's start (one request each; a PID that doesn't
    answer then is always asked alone). A failed request is reread one PID at a time; BATCH_GIVE_UP
    failures in a row send the rest of the drive one at a time (per_request 1, fallback_s: when)."""

    def __init__(self, engine, pids):
        self.engine = engine
        self.lengths = {}
        for pid in pids:
            data = engine.request(pid)
            if data is not None:
                self.lengths[pid] = len(data)
        self.per_request, self.failures, self.fallback_s = MAX_PER_REQUEST, 0, None

    def read(self, pids, elapsed):
        """{pid: data bytes} for the PIDs that answered. elapsed: seconds into the drive."""
        out = {}
        alone = [p for p in pids if p not in self.lengths]
        batch = [p for p in pids if p in self.lengths]
        for i in range(0, len(batch), MAX_PER_REQUEST):
            group = batch[i:i + MAX_PER_REQUEST]
            if self.per_request == 1 or len(group) == 1:
                alone += group
                continue
            got = self.engine.request_many(group, self.lengths)
            if got is None:
                alone += group
                self.failures += 1
                if self.failures >= BATCH_GIVE_UP:
                    self.per_request, self.fallback_s = 1, round(elapsed, 1)
                    log(f"the engine stopped answering several values per request: one at a time from "
                        f"{elapsed:.0f} s into the drive")
            else:
                self.failures = 0
                out.update(got)
        for pid in alone:
            data = self.engine.request(pid)
            if data is not None:
                out[pid] = data
        return out


def read_tag(path):
    try:
        return path.read_text().strip().split()[0]
    except (OSError, IndexError):
        return ""


def write_meta(path, meta):
    """Write, flush to the SD card, then rename, so a power cut leaves the old .json or the new
    one, never an empty or half-written file. Without the fsync, ext4 can keep the rename and
    lose the data: a drive cut off seconds after its first write got a 0-byte .json (Nov 7)."""
    tmp = path.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(json.dumps(meta, indent=2))
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    _fsync_dir(path.parent)


def _fsync_dir(folder):
    """Make a rename in this folder durable too (Linux; skipped where folders can't be opened)."""
    try:
        fd = os.open(folder, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def new_drive_stem(daydir, started):
    """drive-HHMMSS, or drive-HHMMSS-2, -3... if that name is taken. Without an RTC the clock
    can repeat after a power-cut reboot, and a repeated name must never overwrite a drive."""
    base = f"drive-{started:%H%M%S}"
    stem, n = daydir / base, 1
    while stem.with_suffix(".csv").exists() or stem.with_suffix(".json").exists():
        n += 1
        stem = daydir / f"{base}-{n}"
    return stem


def choose_preset(args, supported):
    """(preset as read from the file, preset in use, {pid: weight} for PIDs the car answers to).
    The first is what a mid-drive change is compared against; the second can be the default
    when the file is bad or names nothing this car supports."""
    source = carpi_presets.read_active(Path(args.preset_file).expanduser())
    if source is None:
        log(f"{args.preset_file} unreadable or invalid; using the default preset")
    for preset in ([source] if source else []) + [carpi_presets.DEFAULT]:
        weights = {int(k, 16): w for k, w in preset["weights"].items() if int(k, 16) in supported}
        if weights:
            if preset is not source and source is not None:
                log(f"the car supports none of preset '{source['name']}'; using the default")
            return source, preset, weights
    return source, carpi_presets.DEFAULT, {}


def save_supported(args, supported):
    """Remember what the car answers to, so the phone can grey out the rest even when the
    engine is off. Written only when it changes."""
    path = Path(args.supported_file).expanduser()
    data = {"pids": sorted(f"{p:02X}" for p in supported)}
    if carpi_presets.read_json(path) != data:
        try:
            carpi_presets.atomic_write(path, json.dumps(data))
        except OSError as e:
            log(f"couldn't save {path}: {e}")


def log_drive(engine, args, status, follows=None, live=None, up_s=None, sensors=None):
    """Log one drive (or one segment of it). Returns (how it ended, CSV name or None if nothing
    was saved). Ends on engine silence; with "preset_change" when the active preset changes, or
    "part_full" when the CSV reaches --part-mb (the drive then goes on in a new file that "follows").
    up_s: when the logger came up, in seconds after the kernel started (for the "pi" record).
    sensors: the GPS / motion sensor (carpi_sensors.Sensors); None = none fitted."""
    live = live or LiveFile(None)
    sensors = sensors or carpi_sensors.Sensors()
    if hasattr(time, "tzset"):          # not on Windows
        time.tzset()                    # a time zone set from the phone applies from this drive on
    started = datetime.now()
    supported = engine.supported()
    save_supported(args, supported)
    source, preset, weights = choose_preset(args, supported)
    if not weights:
        log("the car supports none of the known PIDs; nothing to log")
        time.sleep(args.end_after)
        return "no_values", None
    pids = list(weights)
    top = max(weights.values())
    schedule = carpi_presets.Schedule(weights)
    reader = RowReader(engine, pids)      # learns each value's reply length: one request each
    columns = ["time", "elapsed_s", "clock_ok"] + [c for p in pids for c, _ in PIDS[p]]

    daydir = Path(args.logdir).expanduser() / f"{started:%Y-%m-%d}"
    daydir.mkdir(parents=True, exist_ok=True)
    stem = new_drive_stem(daydir, started)
    csv_path, meta_path = stem.with_suffix(".csv"), stem.with_suffix(".json")
    columns += sensors.start_drive(carpi_sensors.track_path(Path(args.logdir).expanduser(), csv_path))
    meta = {
        "start": started.isoformat(timespec="seconds"),
        "utc_offset": utc_offset(started),
        "tag": read_tag(Path(args.tag_file).expanduser()),
        "request_id": f"0x{engine.req_id:X}",
        "supported_pids": sorted(f"{p:02X}" for p in supported),
        "preset": {"id": preset["id"], "name": preset["name"]},
        "weights": {f"{p:02X}": w for p, w in weights.items()},
        "fast_pids": [f"{p:02X}" for p in pids if weights[p] == top],     # read on every row
        "slow_pids": [f"{p:02X}" for p in pids if weights[p] < top],
        "per_request": reader.per_request,   # values per request (1 once the engine stopped taking several)
        "batch_fallback_s": None,            # seconds into the drive when that happened
    }
    if follows:
        meta["follows"] = follows
    upload_file = Path(args.upload_file).expanduser()
    if not carpi_sync.read_settings(upload_file)["publish"]:
        meta["publish"] = False          # publishing switched off on the phone: keep this drive private
    pi = PiHealth(up_s)
    pi.sample(0.0, time.monotonic())
    meta["pi"] = pi.block                # the same dict: every write_meta saves its latest readings
    car = CarHealth(engine, supported)
    car.start(time.monotonic())
    meta["car"] = car.block              # same: saved with every .json refresh
    meta.update(sensors.meta())          # clock source; gps / imu blocks when fitted
    write_meta(meta_path, meta)
    name = f"{daydir.name}/{csv_path.name}"
    log(f"drive started -> {name} (tag '{meta['tag']}', preset '{preset['name']}', "
        f"{len(pids)} PIDs via 0x{engine.req_id:X})")

    rows, ended_by = 0, "stopped"
    t0 = time.monotonic()
    req0 = engine.requests
    last_reply = last_sync = last_status = last_meta = last_check = last_live = last_sensors = last_rtc = t0
    latest = {}
    seen_at = {}         # column -> when it was last read (monotonic), for the live snapshot
    prev_ok = None       # clock_ok on the previous row
    status.update(force=True, state="logging", drive=name, rows=0, elapsed_s=0,
                  preset=meta["preset"], rows_per_s=None, car=car.summary(), per_request=reader.per_request)
    with open(csv_path, "x", newline="", buffering=1) as f:   # "x": never truncate an existing file
        writer = csv.DictWriter(f, fieldnames=columns, restval="")
        writer.writeheader()
        try:
            while True:
                loop_start = time.monotonic()
                row = {}
                per_request = reader.per_request
                for pid, data in reader.read(schedule.next_row(), loop_start - t0).items():
                    for col, decode in PIDS[pid]:
                        try:
                            value = decode(data)
                        except IndexError:
                            value = None
                        if value is not None:
                            row[col] = round(value, 3)
                if reader.per_request != per_request:
                    meta.update(per_request=reader.per_request, batch_fallback_s=reader.fallback_s)
                    write_meta(meta_path, meta)
                    status.update(force=True, per_request=reader.per_request)
                now = time.monotonic()
                if row:
                    row["time"] = datetime.now().isoformat(timespec="milliseconds")
                    row["elapsed_s"] = round(now - t0, 3)
                    row["clock_ok"] = ok = clock_ok()
                    if prev_ok == 0 and ok and "start_corrected" not in meta:
                        # the clock just became trustworthy: record when this drive really started
                        meta["start_corrected"] = (datetime.now() - timedelta(seconds=now - t0)).isoformat(timespec="seconds")
                        write_meta(meta_path, meta)
                    prev_ok = ok
                    row.update(sensors.row(now, now - t0, row.get("speed_kph", latest.get("speed_kph"))))
                    writer.writerow(row)
                    rows += 1
                    last_reply = now
                    latest.update(row)
                    seen_at.update((c, now) for c in row if c not in NOT_VALUES)
                elif now - last_reply > args.end_after:
                    ended_by = "engine_off"
                    break
                else:
                    time.sleep(0.2)
                if now - last_check > PRESET_CHECK_EVERY:
                    last_check = now
                    current = carpi_presets.read_active(Path(args.preset_file).expanduser())
                    if current is not None and current != source:
                        log(f"preset changed to '{current['name']}'; starting a new file")
                        ended_by = "preset_change"
                        break
                    if os.fstat(f.fileno()).st_size >= args.part_mb * 1e6:
                        log(f"this part reached {args.part_mb:g} MB; the drive goes on in a new file")
                        ended_by = "part_full"
                        break
                    if "publish" not in meta and not carpi_sync.read_settings(upload_file)["publish"]:
                        meta["publish"] = False          # off at any moment = private, even if back on later
                        write_meta(meta_path, meta)
                        log("publishing switched off: this drive stays private")
                pi.sample(now - t0, now)
                if car.update(now):
                    status.update(car=car.summary())
                if now - last_sensors >= SENSORS_STATUS_EVERY:
                    status.update(sensors=sensors.summary(now))
                    last_sensors = now
                if now - last_rtc >= RTC_KEEP_EVERY and sensors.clock is not None:
                    sensors.clock.keep_rtc()
                    last_rtc = now
                if now - last_live >= LIVE_FILE_EVERY:
                    live.logging(name, latest, seen_at)
                    last_live = now
                if now - last_sync > FSYNC_EVERY:
                    os.fsync(f.fileno())
                    sensors.fsync()
                    last_sync = now
                if now - last_meta > META_EVERY:
                    meta.update(rows=rows, duration_s=round(now - t0, 1), complete=False)
                    meta.update(sensors.meta())
                    write_meta(meta_path, meta)
                    last_meta = now
                elapsed = now - t0
                if elapsed > 0:
                    status.update(rows=rows, elapsed_s=round(elapsed, 1),
                                  rows_per_s=round(rows / elapsed, 2),
                                  req_per_s=round((engine.requests - req0) / elapsed, 1))
                time.sleep(max(0.0, 1 / args.hz - (time.monotonic() - loop_start)))
                if now - last_status > STATUS_EVERY:
                    log(f"  {rows} rows | rpm {latest.get('rpm', '-')} | coolant {latest.get('coolant_c', '-')} C"
                        f" | stft {latest.get('stft_pct', '-')}% ltft {latest.get('ltft_pct', '-')}%"
                        f" | boost {latest.get('boost_act_kpa', '-')} kPa")
                    last_status = now
        finally:
            live.ended()
            os.fsync(f.fileno())
            sensors.end_drive()
            duration = round(time.monotonic() - t0, 1)
            if rows == 0:
                csv_path.unlink(missing_ok=True)
                meta_path.unlink(missing_ok=True)
                name = None
                log("engine answered once but no data followed; nothing saved")
            else:
                meta.update(end=datetime.now().isoformat(timespec="seconds"),
                            rows=rows, duration_s=duration, complete=True, ended_by=ended_by)
                meta.update(sensors.meta())
                write_meta(meta_path, meta)
                log(f"drive ended ({ended_by}): {rows} rows, {duration} s -> {name}")
    return ended_by, name


def run(args):
    bus = can.Bus(interface=args.interface, channel=args.channel, can_filters=[
        dict(can_id=ENGINE_RX, can_mask=0x7FF, extended=False),
        dict(can_id=KEEPALIVE_ID, can_mask=0x1FFFFFFF, extended=True),
    ])
    engine = Engine(bus)
    status = StatusFile(args.status_file)
    live = LiveFile(args.live_file)
    clock = make_clock()
    log(f"clock: {clock.at_start()}")    # the PiRTC sets it here if nothing better has
    sensors = make_sensors(clock)
    tries_left = DETECT_TRIES
    was_quiet = True
    up_s = PiHealth._try(PI.read_uptime_s)   # how long after the kernel started the logger came up
    drives = 0
    log(f"CarPi logger up on {args.channel}; waiting for the car")
    status.update(force=True, state="waiting", hz=args.hz, sensors=sensors.summary())
    last_sensors = last_rtc = time.monotonic()
    try:
        while True:
            rx = engine.recv(1.0)
            now = time.monotonic()
            if now - last_sensors >= SENSORS_STATUS_EVERY:
                status.update(sensors=sensors.summary(now))
                last_sensors = now
            if now - last_rtc >= RTC_KEEP_EVERY:
                clock.keep_rtc()
                last_rtc = now
            quiet_for = time.monotonic() - engine.last_activity
            if rx is None:
                if quiet_for > QUIET_RESET and not was_quiet:
                    log("bus asleep; detection re-armed")
                    was_quiet, tries_left = True, DETECT_TRIES
                    status.update(force=True, state="waiting")
                status.update()
                continue
            if was_quiet:
                log("bus awake")
                was_quiet = False
            if tries_left <= 0:
                status.update(state="ignition_off")
                continue                      # car awake but ignition off: stay silent
            tries_left -= 1
            status.update(state="detecting")
            if engine.detect():
                ended_by, follows = log_drive(engine, args, status, live=live, up_s=up_s, sensors=sensors)
                drives += 1
                while ended_by in ("preset_change", "part_full"):    # engine still running: no re-detect
                    ended_by, follows = log_drive(engine, args, status, follows, live=live, up_s=up_s,
                                                  sensors=sensors)
                    drives += 1
                status.update(force=True, state="detecting", drive=None, rows=None,
                              elapsed_s=None, rows_per_s=None)
                if args.once:
                    return
                tries_left = DETECT_TRIES     # catch a quick restart after ignition off
            else:
                time.sleep(DETECT_EVERY)
    finally:
        sensors.close()
        bus.shutdown()


def main():
    ap = argparse.ArgumentParser(description="CarPi OBD-II drive logger")
    ap.add_argument("--channel", default="can0")
    ap.add_argument("--interface", default="socketcan")
    ap.add_argument("--logdir", default="~/carpi/logs")
    ap.add_argument("--tag-file", default="~/carpi/tag.txt")
    ap.add_argument("--preset-file", default="~/carpi/active_preset.json")
    ap.add_argument("--supported-file", default="~/carpi/supported.json")
    ap.add_argument("--status-file", default="/run/carpi/status.json",
                    help="status snapshot for carpi_ble.py ('' = off)")
    ap.add_argument("--live-file", default="/run/carpi/live.json",
                    help="latest values for the phone's Live tab ('' = off)")
    ap.add_argument("--upload-file", default="~/carpi/upload.json",
                    help="upload settings from the phone; with publishing off, drives are marked private")
    ap.add_argument("--end-after", type=float, default=8.0,
                    help="seconds of engine silence that end a drive")
    ap.add_argument("--hz", type=float, default=DEFAULT_HZ, help="max rows per second")
    ap.add_argument("--part-mb", type=float, default=PART_MB,
                    help="a drive's CSV this big ends and the drive goes on in a new file")
    ap.add_argument("--once", action="store_true", help="exit after one drive (testing)")
    args = ap.parse_args()
    signal.signal(signal.SIGTERM, _stop)   # systemd stop/shutdown -> close the CSV cleanly
    run(args)


def _stop(signum, frame):
    raise SystemExit(0)


if __name__ == "__main__":
    main()