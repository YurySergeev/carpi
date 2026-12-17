#!/usr/bin/env python3
"""check_drives.py FOLDER: the safety check carpi-data's workflow runs before publishing.

Exit 0 if every file in FOLDER is a plausible CarPi drive, a drive's points of interest
(poi/<drive>.json, carpi_poi.py), a drive's GPS track (gps/<day>/track-HHMMSS.csv,
carpi_sensors.py) or one of the repo's own three files, otherwise print each problem and exit 1,
so nothing gets published and the last good analyzer stays up.

Positions (latitude / longitude) are allowed only in a track, with exactly the track's columns:
a drive CSV with a column that could hold one fails, and so does a point of interest with such
a key. carpi-data is private; deploy/publish.py never copies gps/. The Pi's key can only write carpi-data; this check is what keeps anything that isn't a
drive (a page, a script, a link to some other file) away from the public analyzer.

A cut-off last line or NUL padding at the end of a CSV passes: that's normal power-cut damage.

Standard library + carpi_presets and carpi_sensors only.
"""
import csv
import io
import json
import math
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import carpi_presets  # noqa: E402
import carpi_sensors  # noqa: E402

REPO_FILES = {"README.md", ".gitignore", ".github/workflows/publish.yml"}
DRIVE = re.compile(r"\d{4}-\d{2}-\d{2}/drive-\d{6}(-\d+)?\.(csv|json)")
LEGACY = re.compile(r"drive-\d{4}-\d{2}-\d{2}_\d{6}\.(csv|json)")
POI = re.compile(r"poi/(\d{4}-\d{2}-\d{2}/drive-\d{6}(?:-\d+)?|drive-\d{4}-\d{2}-\d{2}_\d{6})\.json")
TRACK = re.compile(r"gps/\d{4}-\d{2}-\d{2}/track-\d{6}(-\d+)?\.csv")
TRACK_COLUMNS = list(carpi_sensors.TRACK_COLUMNS)
MAX_CSV, MAX_JSON = 45_000_000, 64_000                  # the logger splits a drive at 40 MB (PART_MB)
COLUMNS = ({"time", "elapsed_s", "clock_ok"} | {c for *_, cols in carpi_presets.CATALOG.values() for c in cols}
           | set(carpi_sensors.COLUMNS))
assert not any(carpi_sensors.is_position(c) for c in COLUMNS), "a drive column could hold a position"
TIME = re.compile(r"[0-9T:.+\- ]{1,32}")                 # 2026-09-25T22:38:18.173
OFFSET = re.compile(r"[+-]\d\d:\d\d")
SHORT, LONG = 16, 200


def _text(v, n=LONG):
    return v is None or (isinstance(v, str) and len(v) <= n)


def _number(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _short_list(v):
    return isinstance(v, list) and len(v) <= 256 and all(_text(x, SHORT) and x is not None for x in v)


# The Pi's power record ("pi", carpi_logger.PiHealth): numbers or null, and the firmware's flag
# names (carpi_system.THROTTLE_BITS; a test keeps the two lists the same).
PI_NUMBERS = {"logger_up_s", "drive_start_s", "under_voltage_first_s", "cpu_temp_max_c"}
PI_FLAGS = {"under-voltage", "clock capped", "throttled", "soft temperature limit"}


def _pi(v):
    if not isinstance(v, dict) or not set(v) <= PI_NUMBERS | {"power_flags"}:
        return False
    flags = v.get("power_flags")
    return (all(v.get(k) is None or _number(v[k]) for k in PI_NUMBERS)
            and (flags is None or (isinstance(flags, list) and set(flags) <= PI_FLAGS)))


# The car's health record ("car", carpi_logger.CarHealth): the readiness monitor names (a test keeps
# them the same as the logger's), whole non-negative numbers, and at most 8 cylinders of misfires.
CAR_MONITORS = {"misfire", "fuel_system", "components", "catalyst", "heated_catalyst", "evap",
                "secondary_air", "ac", "o2_sensor", "o2_heater", "egr_vvt"}
CAR_COUNTS = {"dtc_count", "km_since_cleared", "warmups_since_cleared", "km_with_mil"}
DTC = re.compile(r"[PCBU][0-3][0-9A-F]{3}")      # a trouble code: P0171


def _dtcs(v):
    return v is None or (isinstance(v, list) and len(v) <= 32
                         and all(isinstance(x, str) and DTC.fullmatch(x) for x in v))


def _count(v):
    return v is None or (isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 10**7)


def _monitors(v):
    return v is None or (isinstance(v, dict) and set(v) <= CAR_MONITORS
                         and all(isinstance(x, bool) for x in v.values()))


def _misfires(v):
    return v is None or (isinstance(v, dict) and set(v) <= {"this_cycle", "avg_10"} and all(
        isinstance(xs, list) and len(xs) <= 8 and all(_count(x) for x in xs) for xs in v.values()))


def _car(v):
    return (isinstance(v, dict) and set(v) <= CAR_COUNTS | {"mil", "ready", "this_drive", "misfires", "codes", "pending"}
            and _dtcs(v.get("codes")) and _dtcs(v.get("pending"))
            and (v.get("mil") is None or isinstance(v["mil"], bool))
            and all(_count(v.get(k)) for k in CAR_COUNTS)
            and _monitors(v.get("ready")) and _monitors(v.get("this_drive")) and _misfires(v.get("misfires")))


# A drive's points of interest (poi/<drive>.json, carpi_poi.py; tests keep the names the same)
POI_KINDS = {"warmup", "battery", "accel", "distance", "pull", "hard_brake", "g_peak", "top_speed", "peak_boost",
             "timing_dip", "lean_boost", "low_volts", "high_trim", "long_idle", "codes", "misfires", "power"}
POI_LEVELS = {"info", "warn", "crit"}
POI_TRIP = {"duration_s", "running_s", "moving_s", "idle_s", "efficiency_pct", "distance_km", "stops",
            "avg_moving_kph", "top_speed_kph", "max_rpm", "full_throttle_s", "rapid_accels", "hard_brakes",
            "fuel_l", "start_coolant_c", "ambient_c", "iat_rise_c",
            "climb_m", "alt_min_m", "alt_max_m", "speedo_error_pct", "gps_fix_pct"}


def _poi_value(v):
    """A point's value: a number, true/false, null, a short text, or a short list of those."""
    one = lambda x: x is None or isinstance(x, bool) or _number(x) or (isinstance(x, str) and len(x) <= SHORT)
    return one(v) or (isinstance(v, list) and len(v) <= 16 and all(one(x) for x in v))


def _poi_point(p):
    return (isinstance(p, dict) and set(p) == {"kind", "level", "t0", "t1", "text", "v"}
            and p["kind"] in POI_KINDS and p["level"] in POI_LEVELS
            and all(p[k] is None or _number(p[k]) for k in ("t0", "t1"))
            and isinstance(p["text"], str) and len(p["text"]) <= LONG
            and isinstance(p["v"], dict) and len(p["v"]) <= 24
            and all(isinstance(k, str) and len(k) <= SHORT and not carpi_sensors.is_position(k) and _poi_value(x)
                    for k, x in p["v"].items()))


def check_poi(data, drive_id):
    """The first problem in a drive's points-of-interest file, or None."""
    try:
        doc = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return "not valid JSON"
    if not isinstance(doc, dict):
        return "not a JSON object"
    keys = {"version", "drive", "error"} if "error" in doc else {"version", "drive", "trip", "points"}
    if set(doc) != keys:
        return "unexpected keys"
    if not (isinstance(doc["version"], int) and not isinstance(doc["version"], bool) and 0 < doc["version"] < 1000):
        return "bad version"
    if doc["drive"] != drive_id:
        return "names another drive"
    if "error" in doc:
        return None if _text(doc["error"]) and doc["error"] is not None else "bad error"
    trip = doc["trip"]
    if not (isinstance(trip, dict) and set(trip) <= POI_TRIP and all(v is None or _number(v) for v in trip.values())):
        return "bad trip"
    points = doc["points"]
    if not (isinstance(points, list) and len(points) <= 200):
        return "bad points"
    for i, p in enumerate(points):
        if not _poi_point(p):
            return f"bad point {i}"
    return None


# The sensor records (carpi_sensors.Sensors.meta): the clock's source, GPS reception, the motion
# sensor's alignment (unit vectors in its own axes; never a position).
CLOCK_SOURCES = {"ntp", "gps", "phone", "rtc", "none"}
GPS_NUMBERS = {"first_fix_s", "fix_pct", "sats_max", "hdop_median"}


def _gps(v):
    return isinstance(v, dict) and set(v) <= GPS_NUMBERS and all(x is None or _number(x) for x in v.values())


def _vector(v):
    return v is None or (isinstance(v, list) and len(v) == 3 and all(_number(x) and abs(x) <= 1.01 for x in v))


def _imu(v):
    return (isinstance(v, dict) and set(v) <= {"aligned", "aligned_at_s", "up", "forward", "source"}
            and isinstance(v.get("aligned", False), bool)
            and (v.get("aligned_at_s") is None or _number(v["aligned_at_s"]))
            and _vector(v.get("up")) and _vector(v.get("forward"))
            and v.get("source") in (None, "saved", "this drive"))


META = {                       # key -> check; anything else in a drive's .json fails
    "start": _text, "end": _text, "start_corrected": _text, "tag": _text, "follows": _text,
    "request_id": lambda v: _text(v, SHORT), "ended_by": lambda v: _text(v, SHORT),
    "utc_offset": lambda v: isinstance(v, str) and OFFSET.fullmatch(v) is not None,
    "publish": lambda v: isinstance(v, bool), "complete": lambda v: isinstance(v, bool),
    "rows": _number, "duration_s": _number,
    "per_request": lambda v: isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= 6,
    "batch_fallback_s": lambda v: v is None or _number(v),
    "supported_pids": _short_list, "fast_pids": _short_list, "slow_pids": _short_list,
    "preset": lambda v: isinstance(v, dict) and set(v) <= {"id", "name"} and all(_text(x) for x in v.values()),
    "weights": lambda v: isinstance(v, dict) and len(v) <= 256
               and all(_text(k, SHORT) and _number(w) for k, w in v.items()),
    "pi": _pi,
    "car": _car,
    "clock": lambda v: v in CLOCK_SOURCES,
    "gps": _gps,
    "imu": _imu,
}


def check_csv(data):
    """The first problem in a drive CSV, or None."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return "not UTF-8 text"
    text = text.rstrip("\x00")
    if "\x00" in text:
        return "NUL bytes inside the file"
    if text and not text.endswith("\n"):
        text = text[:text.rfind("\n") + 1]                   # drop a line cut off by a power cut
    rows = csv.reader(io.StringIO(text, newline=""))
    header = next(rows, None)
    if not header:
        return "empty"
    for name in header:
        if carpi_sensors.is_position(name):
            return f"a position column {name[:40]!r} (positions belong only in the private gps/ track)"
        if name not in COLUMNS:
            return f"unknown column {name[:40]!r}"
    if len(set(header)) != len(header):
        return "a column appears twice"
    for n, row in enumerate(rows, start=2):
        if len(row) > len(header):
            return f"line {n}: more values than columns"
        for name, value in zip(header, row):
            if not value:
                continue
            if name == "time":
                if not TIME.fullmatch(value):
                    return f"line {n}: odd time value"
                continue
            try:
                ok = math.isfinite(float(value))
            except ValueError:
                ok = False
            if not ok:
                return f"line {n}: {name} isn't a number"
    return None


def check_track(data):
    """The first problem in a GPS track, or None: exactly the track's columns, numbers only,
    latitudes and longitudes in range."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return "not UTF-8 text"
    text = text.rstrip("\x00")
    if "\x00" in text:
        return "NUL bytes inside the file"
    if text and not text.endswith("\n"):
        text = text[:text.rfind("\n") + 1]                   # drop a line cut off by a power cut
    rows = csv.reader(io.StringIO(text, newline=""))
    header = next(rows, None)
    if not header:
        return "empty"
    if header != TRACK_COLUMNS:
        return "not the track's columns"
    limits = {"lat": 90.0, "lon": 180.0}
    for n, row in enumerate(rows, start=2):
        if len(row) > len(header):
            return f"line {n}: more values than columns"
        for name, value in zip(header, row):
            if not value:
                continue
            try:
                x = float(value)
                ok = math.isfinite(x)
            except ValueError:
                ok = False
            if not ok:
                return f"line {n}: {name} isn't a number"
            if name in limits and abs(x) > limits[name]:
                return f"line {n}: {name} out of range"
    return None


def check_json(data):
    """The first problem in a drive's metadata, or None."""
    try:
        meta = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return "not valid JSON"
    if not isinstance(meta, dict):
        return "not a JSON object"
    for key, value in meta.items():
        if key not in META:
            return f"unknown key {key[:40]!r}"
        if not META[key](value):
            return f"bad value for {key!r}"
    return None


def problems(root):
    """Every problem under root (except .git/), as "path: what's wrong"."""
    root = Path(root)
    found = []
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if rel == ".git" or rel.startswith(".git/"):
            continue
        if path.is_symlink():
            found.append(f"{rel}: a symlink")
            continue
        if path.is_dir():
            continue
        if rel in REPO_FILES:
            continue
        poi = POI.fullmatch(rel)
        if poi:
            size = path.stat().st_size
            problem = f"too big ({size:,} bytes)" if size > MAX_JSON else check_poi(path.read_bytes(), poi.group(1))
            if problem:
                found.append(f"{rel}: {problem}")
            continue
        if TRACK.fullmatch(rel):
            size = path.stat().st_size
            problem = f"too big ({size:,} bytes)" if size > MAX_CSV else check_track(path.read_bytes())
            if problem:
                found.append(f"{rel}: {problem}")
            continue
        if not (DRIVE.fullmatch(rel) or LEGACY.fullmatch(rel)):
            found.append(f"{rel}: unexpected file")
            continue
        size = path.stat().st_size
        csv_file = rel.endswith(".csv")
        if size > (MAX_CSV if csv_file else MAX_JSON):
            found.append(f"{rel}: too big ({size:,} bytes)")
            continue
        problem = (check_csv if csv_file else check_json)(path.read_bytes())
        if problem:
            found.append(f"{rel}: {problem}")
    return found


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1:
        print(__doc__)
        return 2
    found = problems(argv[0])
    for p in found:
        print(p)
    if found:
        print(f"{len(found)} problem(s): not publishing.")
        return 1
    n = sum(1 for p in Path(argv[0]).rglob("drive-*.csv"))
    print(f"OK: {n} drive(s) look like CarPi drives.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
