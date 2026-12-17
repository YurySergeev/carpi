#!/usr/bin/env python3
"""
carpi_poi.py - the points of interest in each finished drive, kept in their own folder of the logs:
logs/poi/<drive id>.json (logs/poi/2026-12-16/drive-101500.json). They upload with the drives.

Standard library only (carpi_stats does the reading). On the Pi, carpi_drives' worker writes a drive's
file right after the drive ends, then catches up on older drives. On a PC:

    python3 carpi_poi.py                          every drive in ~/carpi/logs without an up-to-date file
    python3 carpi_poi.py --logs data --force      redo every drive in data/
    python3 carpi_poi.py --logs logs 2026-12-16/drive-101500

A file is {"version", "drive", "trip", "points"} ({"version", "drive", "error"} if the drive can't be
read). The trip: time running, moving and idling, distance, stops, top speed, full-throttle time,
rapid accelerations and hard brakes (Bouncie's 8 mph within a second), an estimated fuel use, and the
weather. The points ({kind, level, t0, t1, text, v}, times in seconds into the drive):

    warmup      a cold start: minutes to 80 °C, and the idling within them
    battery     volts before the crank and the dip while cranking (when logging began first)
    accel       the drive's best 0-30, 0-60, 30-50 and 50-70 mph
    distance    the drive's best 1/8 and 1/4 mile from a stop at full throttle, with trap speed
    pull        each full-throttle stretch: gears, rpm, speeds, boost, spool, timing; redline >= 6,000
    hard_brake  slowing by 8 mph a second or more (0.36 g, by the motion sensor when it's fitted)
    g_peak      the drive's hardest braking, acceleration and cornering, and its biggest bump, in g
    top_speed, peak_boost
    timing_dip, lean_boost, low_volts, high_trim, long_idle   the analyzer's warnings (carpi_stats)
    codes, misfires, power                                    from the drive's .json

Runs are timed from the speed readings themselves (every row, 0.13 s apart, whole km/h), with
crossings interpolated, so they're good to about a tenth of a second. With the GPS fitted, the GPS
times that same run instead ("source": "gps", "(GPS)" in the text; speedometers read a few percent
high) where it covered it with a good fix (6+ satellites, HDOP 2.5 or less, a reading at least every
half second) and its speed followed the car's all through it, up to 1.5 s behind (this receiver's
speed can hold still for seconds while the car pulls hard). The trip then also has the climb, the
lowest and highest altitude, the speedometer's error against the GPS at a steady 50 km/h or more,
and the share of rows with a fix. The motion sensor's readings count only where it agreed with the
car's own acceleration, from its speed (_imu_checked): it can be knocked, swing on its cable, or
shift on its mount and read wrong until it re-learns which way is forward.
Positions are never read here (they're only in the private track). Ideas from Dragy, Torque Pro,
hobDrive, Bouncie and OBDeleven.
"""
import argparse
import bisect
import json
import math
import os
import re
import statistics
import sys
import time
from pathlib import Path

import carpi_stats as cs

VERSION = 3                           # 2: GPS-timed runs, g_peak, motion-sensor braking, altitude
                                      # 3: GPS and motion sensor checked against the car's speed
FOLDER = "poi"
LOGS = Path("~/carpi/logs").expanduser()
# Drive names, as carpi_drives and deploy/check_drives.py allow them (a test keeps them the same)
DRIVE_ID = re.compile(r"(\d{4}-\d{2}-\d{2})/drive-(\d{6})(?:-(\d+))?")
LEGACY_ID = re.compile(r"drive-(\d{4}-\d{2}-\d{2})_(\d{6})")
SETTLE_S = 15.0         # a CSV changed more recently than this may still be written

KPH_PER_MPH = 1.609344
M_PER_MILE = 1609.344
G = 9.80665
RUNNING_RPM = 400
WARM_C, COLD_START_C = 80, 40         # carpi_app/health.py's lines
REDLINE_RPM = 6000
HARD_MPH_S = 8.0                      # Bouncie: rapid acceleration / hard braking
JERK_WINDOW_S = (1.0, 1.6)            # ... measured over about a second of speed readings
RUNS = [(0, 30), (0, 60), (30, 50), (50, 70)]           # mph
DISTANCES = [(0.125, "1/8 mile"), (0.25, "1/4 mile")]
LAUNCH_MAX_S, ROLL_MAX_S = 30.0, 15.0
DROP_KPH = 3.0                        # a run ends once speed falls this far below its best so far
GEARS = {6: 19.0, 5: 24.1, 4: 31.7, 3: 46.1, 2: 73.5}    # rpm per km/h: carpi_app/dyno.py (a test checks)
GEAR_TOL = 0.05
ORDINAL = {1: "1st", 2: "2nd", 3: "3rd", 4: "4th", 5: "5th", 6: "6th"}
CRANK_WARN_V = 9.6
# fuel from absolute load (SAE J1979 PID 43): air g/s = load x 1.184 g/L x 1.984 L x rpm / 120
DISPLACEMENT_L, AIR_G_PER_L, STOICH, FUEL_G_PER_L = 1.984, 1.184, 14.7, 745.0
FUEL_CUT_LAMBDA = 1.5                 # leaner than this: the engine has cut fuel (coasting)
MAX_POINTS = 200
REPLY_BYTES = 3800                    # the phone's reply (carpi_control lines are < 4 KB)
PHONE_V = {"warmup"}                  # kinds whose values the phone formats itself (temperatures)
GPS_MAX_GAP_S = 0.5                   # a GPS-timed run needs a good reading at least this often
GPS_LAG_S, GPS_LAG_STEP_S = 1.5, 0.25  # the GPS's speed may run up to 1.5 s behind the car's...
GPS_AGREE_KPH, GPS_AGREE_PCT = 5.0, 0.08    # ...and must stay within 5 km/h or 8 % of it through a run
IMU_HARD_G = HARD_MPH_S * KPH_PER_MPH / 3.6 / G     # 0.36 g: 8 mph a second, by the motion sensor
G_WINDOW_S = 0.5                      # g averaged over half a second (a pothole isn't braking)
SPEED_G_S = 1.0                       # the car's own acceleration: its speed change over a second
IMU_AGREE_G = 0.15                    # the motion sensor agrees with that within 0.15 g (Dec 16: 99 % within 0.1)
IMU_CHECK_S, IMU_AGREE_SHARE = 1.5, 0.75    # ...for 3/4 of its readings within 1.5 s, or isn't trusted then
IMU_NEAR_S = 0.5                      # a reading's trust comes from the forward reading this close to it
G_MIN = 0.1                           # smaller peaks aren't worth a point
CLIMB_STEP_M = 3.0                    # GPS altitude wanders a metre or two: climbs count past this
SPEEDO_MIN_KPH, SPEEDO_MIN_PAIRS = 50.0, 20
SENSOR_TRIP = ("climb_m", "alt_min_m", "alt_max_m", "speedo_error_pct", "gps_fix_pct")

LEVELS = ("info", "warn", "crit")
WARNINGS = ("timing_dip", "lean_boost", "low_volts", "high_trim", "long_idle")
KINDS = ("warmup", "battery", "accel", "distance", "pull", "hard_brake", "g_peak", "top_speed", "peak_boost",
         *WARNINGS, "codes", "misfires", "power")
TRIP_KEYS = ("duration_s", "running_s", "moving_s", "idle_s", "efficiency_pct", "distance_km", "stops",
             "avg_moving_kph", "top_speed_kph", "max_rpm", "full_throttle_s", "rapid_accels", "hard_brakes",
             "fuel_l", "start_coolant_c", "ambient_c", "iat_rise_c", *SENSOR_TRIP)
LABELS = {spec[0]: spec[1] for spec in cs.DETECTORS}


def _r(x, nd=1):
    """A finite number rounded, else None (no NaN in the files)."""
    if x is None or not isinstance(x, (int, float)) or not math.isfinite(x):
        return None
    return round(x, nd) if nd else int(round(x))


def _point(kind, t0, t1, text, level="info", **v):
    return {"kind": kind, "level": level, "t0": _r(t0), "t1": _r(t1), "text": text[:160], "v": v}


def _cross(t0, v0, t1, v1, target):
    """When a straight line from (t0, v0) to (t1, v1) passes target."""
    return t1 if v1 == v0 else t0 + (target - v0) * (t1 - t0) / (v1 - v0)


def _speed_interp(ts, vs, t):
    """The car's speed (km/h) at time t, on a straight line between its readings (the first or last
    reading outside them)."""
    k = bisect.bisect_left(ts, t)
    if k == 0:
        return vs[0]
    if k >= len(ts):
        return vs[-1]
    t0, t1 = ts[k - 1], ts[k]
    return vs[k] if t1 == t0 else vs[k - 1] + (vs[k] - vs[k - 1]) * (t - t0) / (t1 - t0)


def _gear(rpm, kph):
    if not (kph >= 5 and rpm > RUNNING_RPM):
        return None
    ratio = rpm / kph
    for g, r in GEARS.items():
        if abs(ratio / r - 1) <= GEAR_TOL:
            return g
    return 1 if ratio > 100 else None


class _Rows:
    """The drive's forward-filled columns (carpi_stats.Drive), with row lookups by time."""

    def __init__(self, d):
        self.d, self.n = d, d.n
        self.t = d.data["elapsed_s"]
        self.flags = d.flags

    def col(self, name):
        a = self.d.data.get(name)
        return a if a is not None else [math.nan] * self.n

    def has(self, name):
        a = self.d.data.get(name)
        return a is not None and any(x == x for x in a)

    def span(self, t0, t1):
        return bisect.bisect_left(self.t, t0 - 0.05), bisect.bisect_right(self.t, t1 + 0.05)

    def dt(self, k):
        return min(max(self.t[k] - self.t[k - 1], 0.0), 1.0) if k else 0.0

    def hard_share(self, t0, t1):
        a, b = self.span(t0, t1)
        return sum(1 for k in range(a, b) if self.flags[k] & cs.HARD) / max(1, b - a)

    def max_in(self, name, t0, t1):
        a, b = self.span(t0, t1)
        vals = [x for x in self.col(name)[a:b] if x == x]
        return max(vals) if vals else math.nan


# ---------- acceleration runs ----------

def _runs(rows, ts, vs, gts=(), gvs=()):
    """The drive's best of each run, by the car's speed. The GPS times that same run instead where
    its speed followed the car's all through it (Dec 16: it can hold still for seconds while the car
    pulls hard, then catch up, which made a 4.3 s run look like 1.9 s)."""
    best = _best_runs(rows, ts, vs, "obd")
    if len(gts) > 1 and ts:
        follows = lambda t0, t1: _gps_follows(ts, vs, gts, gvs, t0, t1)
        for key, g in _best_runs(rows, gts, gvs, "gps", GPS_MAX_GAP_S, follows).items():
            o = best.get(key)
            if o is None or (g["t0"] <= o["t1"] + GPS_LAG_S and o["t0"] <= g["t1"] + GPS_LAG_S):
                best[key] = g
    return [best[k] for k in sorted(best, key=lambda k: (isinstance(k[0], str), k))]


def _gps_follows(ts, vs, gts, gvs, t0, t1):
    """Did the GPS speed (gts, gvs) follow the car's (ts, vs) through a run from t0 to t1, running
    the same time behind it all through (up to GPS_LAG_S)? Every GPS reading from GPS_LAG_S before
    the run (they make its start) to its end must be within GPS_AGREE_KPH or GPS_AGREE_PCT of the car's."""
    a, b = bisect.bisect_left(gts, t0 - GPS_LAG_S), bisect.bisect_right(gts, t1)
    readings = list(zip(gts[a:b], gvs[a:b]))

    def close(t, gps, lag):
        car = _speed_interp(ts, vs, t - lag)
        return abs(gps - car) <= max(GPS_AGREE_KPH, GPS_AGREE_PCT * car)

    lags = [step * GPS_LAG_STEP_S for step in range(int(round(GPS_LAG_S / GPS_LAG_STEP_S)) + 1)]
    return bool(readings) and any(all(close(t, g, lag) for t, g in readings) for lag in lags)


def _best_runs(rows, ts, vs, source, max_gap=None, check=None):
    """{key: point}: the best 0-30/0-60 and distances from a stop, then the rolling runs, timed by
    the speed readings (ts, vs); with max_gap, only runs without a longer gap between readings;
    with check(t0, t1), only runs it passes."""
    best = {}
    tag = " (GPS)" if source == "gps" else ""

    def unbroken(t0, t1):
        if check is not None and not check(t0, t1):
            return False
        if max_gap is None:
            return True
        a = max(bisect.bisect_right(ts, t0) - 1, 0)
        b = min(bisect.bisect_left(ts, t1), len(ts) - 1)
        return all(ts[k + 1] - ts[k] <= max_gap for k in range(a, b))

    def keep(key, point):
        if point and (key not in best or point["v"]["s"] < best[key]["v"]["s"]):
            best[key] = point

    def run_point(lo, hi, t_start, t_end):
        if not unbroken(t_start, t_end):
            return None
        full = rows.hard_share(t_start, t_end) >= 0.5
        s = t_end - t_start
        return _point("accel", t_start, t_end, f"{lo}–{hi} mph in {s:.1f} s{', full throttle' if full else ''}{tag}",
                      from_mph=lo, to_mph=hi, s=_r(s, 2), pedal_max=_r(rows.max_in("pedal_pct", t_start, t_end)),
                      full_throttle=full, source=source)

    n = len(vs)
    for a in range(n - 1):                                   # from a stop
        if not (vs[a] <= 0.5 < vs[a + 1]):
            continue
        t_start = _cross(ts[a], vs[a], ts[a + 1], vs[a + 1], 0.5)
        top, dist, prev_t, prev_v = 0.5, 0.0, t_start, 0.5
        for j in range(a + 1, n):
            if ts[j] - t_start > LAUNCH_MAX_S or vs[j] < top - DROP_KPH:
                break
            seg = (prev_v + vs[j]) / 2 / 3.6 * (ts[j] - prev_t)
            for miles, label in DISTANCES:
                target = miles * M_PER_MILE
                if dist < target <= dist + seg:
                    f = (target - dist) / seg
                    t_x, v_x = prev_t + f * (ts[j] - prev_t), prev_v + f * (vs[j] - prev_v)
                    s, trap = t_x - t_start, v_x / KPH_PER_MPH
                    if rows.hard_share(t_start, t_x) >= 0.5 and unbroken(t_start, t_x):   # every light has an 1/8 mile
                        keep(("distance", miles), _point(
                            "distance", t_start, t_x, f"{label} in {s:.1f} s at {trap:.0f} mph{tag}",
                            miles=miles, s=_r(s, 2), trap_mph=_r(trap), full_throttle=True, source=source))
            dist += seg
            for lo, hi in RUNS:
                target = hi * KPH_PER_MPH
                if lo == 0 and prev_v < target <= vs[j]:
                    keep((lo, hi), run_point(lo, hi, t_start, _cross(prev_t, prev_v, ts[j], vs[j], target)))
            top = max(top, vs[j])
            prev_t, prev_v = ts[j], vs[j]
    for lo, hi in RUNS:                                      # rolling
        if lo == 0:
            continue
        lo_k, hi_k = lo * KPH_PER_MPH, hi * KPH_PER_MPH
        i = 1
        while i < n:
            if not (vs[i - 1] < lo_k <= vs[i]):
                i += 1
                continue
            t_lo = _cross(ts[i - 1], vs[i - 1], ts[i], vs[i], lo_k)
            top, j = vs[i], i
            while j + 1 < n and ts[j + 1] - t_lo <= ROLL_MAX_S and vs[j + 1] >= top - DROP_KPH:
                j += 1
                if vs[j - 1] < hi_k <= vs[j]:
                    keep((lo, hi), run_point(lo, hi, t_lo, _cross(ts[j - 1], vs[j - 1], ts[j], vs[j], hi_k)))
                    break
                top = max(top, vs[j])
            i = j + 1
    return best


# ---------- braking and quick speed changes ----------

def _jerks(ts, vs):
    """Speed changes of HARD_MPH_S or more over about a second: (braking events, accelerations)."""
    out = {"brake": [], "accel": []}
    for i in range(len(ts)):
        j = bisect.bisect_left(ts, ts[i] + JERK_WINDOW_S[0])
        if j >= len(ts):
            break
        if ts[j] - ts[i] > JERK_WINDOW_S[1]:
            continue                                         # a gap in the readings
        rate = (vs[j] - vs[i]) / (ts[j] - ts[i]) / KPH_PER_MPH
        kind = "brake" if rate <= -HARD_MPH_S else "accel" if rate >= HARD_MPH_S else None
        if kind:
            ev = out[kind]
            if ev and i <= ev[-1][1]:
                ev[-1] = [ev[-1][0], j, max(ev[-1][2], abs(rate))]
            else:
                ev.append([i, j, abs(rate)])
    return out["brake"], out["accel"]


def _brake_points(ts, vs, brakes):
    pts = []
    for i, j, rate in brakes:
        a, b = vs[i] / KPH_PER_MPH, vs[j] / KPH_PER_MPH
        g = rate * KPH_PER_MPH / 3.6 / G
        pts.append(_point("hard_brake", ts[i], ts[j], f"Hard braking {a:.0f}→{b:.0f} mph, {g:.2f} g",
                          from_mph=_r(a), to_mph=_r(b), peak_g=_r(g, 2), source="speed"))
    return pts


def _smooth(ts, vs, window=G_WINDOW_S):
    """Each reading averaged with the others within window/2 of it."""
    pre = [0.0]
    for v in vs:
        pre.append(pre[-1] + v)
    out = []
    for t in ts:
        a, b = bisect.bisect_left(ts, t - window / 2), bisect.bisect_right(ts, t + window / 2)
        out.append((pre[b] - pre[a]) / (b - a))
    return out


def _speed_at(ts, vs, t):
    """The car's speed (mph) at time t, or None."""
    if not ts:
        return None
    k = min(bisect.bisect_left(ts, t), len(ts) - 1)
    return vs[k] / KPH_PER_MPH


IMU_COLS = ("accel_fwd_g", "accel_side_g", "accel_up_g")


def _imu_checked(d, ts, vs):
    """{column: (times, values)}: the motion sensor's readings from when it agreed with the car.

    Its forward g (over half a second) should match the car's own acceleration from its speed
    readings (over a second) within IMU_AGREE_G. Where fewer than IMU_AGREE_SHARE of its readings
    within IMU_CHECK_S do, it was knocked or swinging on its mount, or had shifted and not yet
    re-learned which way is forward (Dec 16: 0.26 g of braking too much for ten minutes), and none of
    its readings count then: not braking, launch, cornering or bumps. Without the car's speed,
    nothing can be checked, so nothing counts."""
    fts, fg = (list(x) for x in d.samples["accel_fwd_g"])
    empty = {c: ([], []) for c in IMU_COLS}
    if not fts or not ts:
        return empty
    half = SPEED_G_S / 2
    agree = []
    for t, g in zip(fts, _smooth(fts, fg)):
        car = (_speed_interp(ts, vs, t + half) - _speed_interp(ts, vs, t - half)) / 3.6 / SPEED_G_S / G
        agree.append(abs(g - car) <= IMU_AGREE_G)
    pre = [0]
    for a in agree:
        pre.append(pre[-1] + a)
    ok = []
    for t in fts:
        a, b = bisect.bisect_left(fts, t - IMU_CHECK_S), bisect.bisect_right(fts, t + IMU_CHECK_S)
        ok.append((pre[b] - pre[a]) / (b - a) >= IMU_AGREE_SHARE)

    def trusted(t):
        k = bisect.bisect_left(fts, t)
        near = [j for j in (k - 1, k) if 0 <= j < len(fts) and abs(fts[j] - t) <= IMU_NEAR_S]
        return bool(near) and ok[min(near, key=lambda j: abs(fts[j] - t))]

    out = {}
    for c in IMU_COLS:
        pairs = [(t, v) for t, v in zip(*d.samples[c]) if trusted(t)]
        out[c] = ([t for t, _ in pairs], [v for _, v in pairs])
    return out


def _braking(imu, ts, vs, brakes):
    """Hard-braking points and their count. Where the motion sensor was recording (and agreed with
    the car), braking of 0.36 g or more (over half a second) by it; elsewhere, by the speed readings."""
    its, ig = imu["accel_fwd_g"]
    if not its:
        return _brake_points(ts, vs, brakes), len(brakes)
    sm = _smooth(its, ig)
    events = []                                              # [t0, t1, peak g]
    for t, g in zip(its, sm):
        if g > -IMU_HARD_G:
            continue
        if events and t - events[-1][1] <= 0.5:
            events[-1][1], events[-1][2] = t, max(events[-1][2], -g)
        else:
            events.append([t, t, -g])

    def covered(t0, t1):                                     # the sensor was recording then
        return bisect.bisect_left(its, t0) < bisect.bisect_right(its, t1)

    kept = [b for b in brakes if not covered(ts[b[0]], ts[b[1]])]
    pts = _brake_points(ts, vs, kept)
    for t0, t1, g in events:
        a, b = _speed_at(ts, vs, t0), _speed_at(ts, vs, t1)
        speeds = f" {a:.0f}→{b:.0f} mph," if a is not None and b is not None else ""
        pts.append(_point("hard_brake", t0, t1, f"Hard braking{speeds} {g:.2f} g",
                          from_mph=_r(a), to_mph=_r(b), peak_g=_r(g, 2), source="imu"))
    return pts, len(kept) + len(events)


def _g_peaks(imu, ts, vs):
    """The drive's hardest braking, acceleration and cornering (each averaged over half a second),
    and its biggest bump (one row), from the motion sensor's trusted readings (_imu_checked)."""
    pts = []

    def add(what, t, g, text):
        mph = _speed_at(ts, vs, t)
        at = f" at {mph:.0f} mph" if mph is not None else ""
        pts.append(_point("g_peak", t, t, f"{text} {abs(g):.2f} g{at}", what=what, g=_r(abs(g), 2), mph=_r(mph)))

    fts, fg = imu["accel_fwd_g"]
    if fts:
        sm = _smooth(fts, fg)
        k = min(range(len(sm)), key=sm.__getitem__)
        if -sm[k] >= G_MIN:
            add("braking", fts[k], sm[k], "Hardest braking")
        k = max(range(len(sm)), key=sm.__getitem__)
        if sm[k] >= G_MIN:
            add("launch", fts[k], sm[k], "Hardest acceleration")
    sts, sg = imu["accel_side_g"]
    if sts:
        sm = _smooth(sts, sg)
        k = max(range(len(sm)), key=lambda k: abs(sm[k]))
        if abs(sm[k]) >= G_MIN:
            side = "left" if sm[k] > 0 else "right"
            add("cornering", sts[k], sm[k], f"Hardest cornering, turning {side},")
    uts, ug = imu["accel_up_g"]
    if uts:
        k = max(range(len(ug)), key=lambda k: abs(ug[k]))
        if abs(ug[k]) >= G_MIN:
            add("bump", uts[k], ug[k], "Biggest bump")
    return pts


# ---------- warm-up, battery ----------

def _first_running(rows):
    rpm = rows.col("rpm")
    return next((k for k in range(rows.n) if rpm[k] > RUNNING_RPM), None)


def _warmup(rows, start):
    if start is None or not rows.has("coolant_c"):
        return None
    t, rpm, cool, spd = rows.t, rows.col("rpm"), rows.col("coolant_c"), rows.col("speed_kph")
    first = next((k for k in range(start, rows.n) if cool[k] == cool[k] and t[k] - t[start] <= 30), None)
    if first is None or cool[first] > COLD_START_C:
        return None
    end = next((k for k in range(start, rows.n) if cool[k] >= WARM_C), None)
    stop = end if end is not None else rows.n - 1
    idle = fast = km = 0.0
    for k in range(start + 1, stop + 1):
        dt = rows.dt(k)
        if spd[k] == 0 and rpm[k] > RUNNING_RPM:
            idle += dt
            if rpm[k] >= 1000:
                fast += dt
        if spd[k] == spd[k]:
            km += spd[k] * dt / 3600
    minutes = (t[stop] - t[start]) / 60
    amb = [x for x in rows.col("ambient_c")[start:stop + 1] if x == x]
    v = dict(reached=end is not None, minutes=_r(minutes, 2), idle_min=_r(idle / 60, 2), fast_idle_s=_r(fast),
             start_c=_r(cool[first]), end_c=_r(cool[stop]), ambient_c=_r(statistics.median(amb)) if amb else None,
             km=_r(km, 2))
    if end is not None:
        text = f"Warm-up: {minutes:.1f} min to 80 °C, {idle / 60:.1f} min of it idling"
    else:
        text = f"Didn't reach 80 °C in {minutes:.1f} min ({cool[stop]:.0f} °C at the end)"
    return _point("warmup", t[start], t[stop], text, **v)


def _battery(rows, start):
    """Volts with the ignition on before the crank, and the lowest while cranking. Only when logging
    began before the engine turned (rows with rpm 0 and a voltage reading)."""
    if start is None or not rows.has("volts"):
        return None
    rpm, volts, t = rows.col("rpm"), rows.col("volts"), rows.t
    turning = next((k for k in range(start + 1) if rpm[k] > 0), start)
    window = max(0, turning - 2)
    rest = [volts[k] for k in range(window) if rpm[k] == 0 and volts[k] == volts[k]]
    if len(rest) < 2:
        return None
    end = bisect.bisect_right(t, t[start] + 3.0)
    crank = min((volts[k] for k in range(window, end) if volts[k] == volts[k]), default=math.nan)
    rest_v = statistics.median(rest)
    level = "warn" if crank < CRANK_WARN_V else "info"
    return _point("battery", t[window], t[start], f"Battery at start: {rest_v:.1f} V, {crank:.1f} V while cranking",
                  level, rest_v=_r(rest_v, 2), crank_v=_r(crank, 2))


# ---------- pulls ----------

def _pulls(rows, events):
    pts = []
    rpm, spd, psi = rows.col("rpm"), rows.col("speed_kph"), rows.col("boost_psi")
    tim, lam, iat = rows.col("timing_deg"), rows.col("lambda"), rows.col("iat_c")
    for e in events:
        if e["kind"] != "pull":
            continue
        a, b = rows.span(e["t0"], e["t1"])
        if b <= a:
            continue
        ks = range(a, b)
        kmax = max(ks, key=lambda k: rpm[k] if rpm[k] == rpm[k] else -1)
        boost = [(psi[k], k) for k in ks if psi[k] == psi[k]]
        peak, kpeak = max(boost) if boost else (math.nan, a)
        spool = None
        if peak >= 8:
            spool = next(rows.t[k] - rows.t[a] for k in ks if psi[k] >= 0.9 * peak)
        no_shift = [k for k in ks if not rows.flags[k] & cs.SHIFT]
        gears = []
        for k in ks:
            g = _gear(rpm[k], spd[k])
            if g and (not gears or gears[-1] != g):
                gears.append(g)
        redline = rpm[kmax] >= REDLINE_RPM
        speeds = [spd[k] for k in ks if spd[k] == spd[k]]
        s0, s1 = (spd[a] / KPH_PER_MPH, max(speeds) / KPH_PER_MPH) if speeds and spd[a] == spd[a] else (None, None)
        gear_text = f" in {'→'.join(ORDINAL[g] for g in gears)}" if gears else ""
        parts = [f"{rpm[a]:,.0f}→{rpm[kmax]:,.0f} rpm"] + ([f"{s0:.0f}→{s1:.0f} mph"] if s0 is not None else []) \
            + ([f"{peak:.1f} psi"] if peak == peak else [])
        text = f"{'Redline pull' if redline else 'Full-throttle pull'}{gear_text}: {', '.join(parts)}"
        pts.append(_point(
            "pull", e["t0"], e["t1"], text, gears=gears, rpm_start=_r(rpm[a], 0), rpm_max=_r(rpm[kmax], 0),
            mph_start=_r(s0), mph_end=_r(s1), peak_psi=_r(peak), peak_rpm=_r(rpm[kpeak], 0),
            spool_s=_r(spool, 2), min_timing=_r(min((tim[k] for k in no_shift if tim[k] == tim[k]), default=None)),
            min_lambda=_r(min((lam[k] for k in no_shift if lam[k] == lam[k]), default=None), 3),
            max_iat_c=_r(max((iat[k] for k in ks if iat[k] == iat[k]), default=None)), redline=redline))
    return pts


# ---------- facts, warnings, the drive's .json ----------

def _facts(rows, ts, vs):
    pts = []
    if vs and max(vs) > 0:
        i = max(range(len(vs)), key=lambda k: vs[k])
        pts.append(_point("top_speed", ts[i], ts[i], f"Top speed {vs[i] / KPH_PER_MPH:.0f} mph",
                          mph=_r(vs[i] / KPH_PER_MPH), kph=_r(vs[i])))
    psi, rpm = rows.col("boost_psi"), rows.col("rpm")
    ks = [k for k in range(rows.n) if psi[k] == psi[k]]
    if ks:
        k = max(ks, key=lambda k: psi[k])
        if psi[k] >= 3:
            pts.append(_point("peak_boost", rows.t[k], rows.t[k], f"Peak boost {psi[k]:.1f} psi at {rpm[k]:,.0f} rpm",
                              psi=_r(psi[k]), rpm=_r(rpm[k], 0)))
    return pts


def _warnings(events):
    return [_point(e["kind"], e["t0"], e["t1"], f"{LABELS[e['kind']]}: {e['text']}", e["level"])
            for e in events if e["kind"] in WARNINGS]


def _from_meta(meta):
    pts = []
    car = meta.get("car") if isinstance(meta.get("car"), dict) else {}
    codes = lambda key: [c for c in car.get(key) or [] if isinstance(c, str)] if isinstance(car.get(key), list) else []
    stored, pending = codes("codes"), codes("pending")
    mil = car.get("mil") is True
    if stored or pending:
        listed = ", ".join([f"{c} stored" for c in stored] + [f"{c} pending" for c in pending])
        pts.append(_point("codes", None, None, f"{'Check-engine light on' if mil else 'Trouble codes'}: {listed}",
                          "crit" if mil else "warn", stored=stored[:16], pending=pending[:16], mil=mil))
    mis = car.get("misfires") if isinstance(car.get("misfires"), dict) else {}
    counts = mis.get("this_cycle") if isinstance(mis.get("this_cycle"), list) else []
    hits = [(i + 1, c) for i, c in enumerate(counts) if isinstance(c, int) and not isinstance(c, bool) and c > 0]
    if hits:
        pts.append(_point("misfires", None, None, "Misfires this drive: " + ", ".join(f"cyl {i} ×{c}" for i, c in hits),
                          "warn", this_cycle=[c if isinstance(c, int) else None for c in counts[:8]]))
    pi = meta.get("pi") if isinstance(meta.get("pi"), dict) else {}
    if "under-voltage" in (pi.get("power_flags") or []):
        first = pi.get("under_voltage_first_s")
        first = first if isinstance(first, (int, float)) and not isinstance(first, bool) else None
        pts.append(_point("power", first, first, "The Pi saw under-voltage" + (f" (first at {first:.0f} s)" if first
                                                                                 is not None else ""), "warn"))
    return pts


# ---------- the trip ----------

def _trip(rows, ts, vs, start, n_brakes, n_accels):
    t, rpm, spd = rows.t, rows.col("rpm"), rows.col("speed_kph")
    running = moving = idle = hard = 0.0
    for k in range(1, rows.n):
        dt = rows.dt(k)
        if rpm[k] > RUNNING_RPM:
            running += dt
            if spd[k] == 0:
                idle += dt
        if spd[k] > 0:
            moving += dt
        if rows.flags[k] & cs.HARD:
            hard += dt
    km, stops, moved = 0.0, 0, False
    for i in range(1, len(ts)):
        if ts[i] - ts[i - 1] <= 5:
            km += (vs[i] + vs[i - 1]) / 2 * (ts[i] - ts[i - 1]) / 3600
        if vs[i] >= 5:
            moved = True
        elif vs[i] == 0 and moved:
            stops, moved = stops + 1, False
    amb = [x for x in rows.col("ambient_c") if x == x]
    ambient = statistics.median(amb) if amb else None
    iat, psi = rows.col("iat_c"), rows.col("boost_psi")
    rise = [iat[k] - ambient for k in range(rows.n) if ambient is not None and psi[k] > 5 and iat[k] == iat[k]]
    cool = rows.col("coolant_c")
    start_c = next((cool[k] for k in range(start or 0, rows.n) if cool[k] == cool[k]), None) if start is not None else None
    return {
        "duration_s": _r(t[rows.n - 1] if rows.n else 0.0), "running_s": _r(running), "moving_s": _r(moving),
        "idle_s": _r(idle), "efficiency_pct": _r(100 * moving / (moving + idle)) if moving + idle > 0 else None,
        "distance_km": _r(km, 2), "stops": stops,
        "avg_moving_kph": _r(km / (moving / 3600)) if moving > 0 else None,
        "top_speed_kph": _r(max(vs)) if vs else None,
        "max_rpm": _r(max((x for x in rpm if x == x), default=None), 0),
        "full_throttle_s": _r(hard), "rapid_accels": n_accels, "hard_brakes": n_brakes,
        "fuel_l": _fuel(rows), "start_coolant_c": _r(start_c), "ambient_c": _r(ambient),
        "iat_rise_c": _r(max(rise)) if rise else None,
    }


def _sensor_trip(d):
    """Altitude, climb, the speedometer's error and the GPS's reception (None without a GPS)."""
    out = dict.fromkeys(SENSOR_TRIP)
    if "gps_speed_kph" in (d.cols or []) and d.n:
        out["gps_fix_pct"] = _r(100 * d.gps_rows / d.n)
    alts = list(d.samples["gps_alt_m"][1])
    if alts:
        climb, ref = 0.0, alts[0]
        for a in alts:
            if a - ref >= CLIMB_STEP_M:
                climb, ref = climb + a - ref, a
            elif ref - a >= CLIMB_STEP_M:
                ref = a
        out.update(climb_m=_r(climb, 0), alt_min_m=_r(min(alts)), alt_max_m=_r(max(alts)))
    gts, gvs = d.samples["gps_speed_kph"]
    obd = dict(zip(d.speed_samples[0], d.speed_samples[1]))
    errors = [(obd[gts[i]] - gvs[i]) / gvs[i] * 100 for i in range(1, len(gts))
              if gvs[i] >= SPEEDO_MIN_KPH and abs(gvs[i] - gvs[i - 1]) <= 0.5 and gts[i] in obd]
    if len(errors) >= SPEEDO_MIN_PAIRS:
        out["speedo_error_pct"] = _r(statistics.median(errors))
    return out


def _fuel(rows):
    """Litres, estimated from absolute load and commanded lambda (no fuel during a fuel cut)."""
    if not rows.has("abs_load_pct"):
        return None
    load, rpm, cmd, lam = rows.col("abs_load_pct"), rows.col("rpm"), rows.col("lambda_cmd"), rows.col("lambda")
    grams = 0.0
    for k in range(1, rows.n):
        if not (rpm[k] > RUNNING_RPM and load[k] == load[k]) or lam[k] >= FUEL_CUT_LAMBDA:
            continue
        air = load[k] / 100 * AIR_G_PER_L * DISPLACEMENT_L * rpm[k] / 120
        lam_cmd = min(max(cmd[k], 0.7), 1.2) if cmd[k] == cmd[k] else 1.0
        grams += air / (STOICH * lam_cmd) * rows.dt(k)
    return _r(grams / FUEL_G_PER_L, 3)


# ---------- one drive ----------

def analyze_drive(d, meta=None, drive_id=None):
    """A finished carpi_stats.Drive -> the points-of-interest document."""
    meta = meta if isinstance(meta, dict) else {}
    if d.n == 0:
        raise ValueError("no rows")
    rows = _Rows(d)
    ts, vs = list(d.speed_samples[0]), list(d.speed_samples[1])
    gts, gvs = (list(x) for x in d.samples["gps_speed_kph"])
    events = d.events()
    start = _first_running(rows)
    brakes, accels = _jerks(ts, vs)
    imu = _imu_checked(d, ts, vs)
    brake_points, n_brakes = _braking(imu, ts, vs, brakes)
    points = [p for p in (_warmup(rows, start), _battery(rows, start)) if p]
    points += _runs(rows, ts, vs, gts, gvs) + _pulls(rows, events) + brake_points + _g_peaks(imu, ts, vs)
    points += _facts(rows, ts, vs) + _warnings(events) + _from_meta(meta)
    points.sort(key=lambda p: (p["t0"] is None, p["t0"] or 0.0, KINDS.index(p["kind"])))
    trip = _trip(rows, ts, vs, start, n_brakes, len(accels))
    trip.update(_sensor_trip(d))
    return {"version": VERSION, "drive": drive_id, "trip": trip, "points": points[:MAX_POINTS]}


def analyze_text(text, meta=None, drive_id=None):
    d = cs.Drive()
    d.feed(text)
    d.finish()
    return analyze_drive(d, meta, drive_id)


def analyze(path, meta=None, drive_id=None):
    d = cs.Drive()
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            d.feed(chunk.decode("utf-8", errors="replace"))
    d.finish()
    return analyze_drive(d, meta, drive_id)


# ---------- files ----------

def drive_key(drive_id):
    """(day, HHMMSS, suffix), oldest first when sorted; None if it isn't a drive id."""
    if not isinstance(drive_id, str):
        return None
    m = DRIVE_ID.fullmatch(drive_id)
    if m:
        return (m[1], m[2], int(m[3] or 0))
    m = LEGACY_ID.fullmatch(drive_id)
    return (m[1], m[2], 0) if m else None


def _check_id(drive_id):
    if drive_key(drive_id) is None:
        raise ValueError(f"not a drive id: {drive_id!r}")
    return drive_id


def poi_path(logs, drive_id):
    return Path(logs) / FOLDER / f"{_check_id(drive_id)}.json"


def drive_ids(logs):
    """Every drive in logs, newest first."""
    logs, ids = Path(logs), []
    for pattern in ("*/drive-*.csv", "drive-*.csv"):
        for p in logs.glob(pattern):
            drive_id = p.relative_to(logs).with_suffix("").as_posix()
            if drive_key(drive_id):
                ids.append(drive_id)
    return sorted(ids, key=drive_key, reverse=True)


def read(logs, drive_id):
    """A drive's points-of-interest document, or None if there's none (or it's unreadable)."""
    try:
        doc = json.loads(poi_path(logs, drive_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def _mtime(p):
    try:
        return p.stat().st_mtime
    except OSError:
        return None


def up_to_date(logs, drive_id):
    out = _mtime(poi_path(logs, drive_id))
    if out is None:
        return False
    base = Path(logs) / drive_id
    newest = max(m for m in (_mtime(base.with_suffix(".csv")), _mtime(base.with_suffix(".json")), 0.0) if m is not None)
    doc = read(logs, drive_id)
    return doc is not None and doc.get("version") == VERSION and out >= newest


def pending(logs, skip=None, settle_s=SETTLE_S, now=time.time):
    """Drives without an up-to-date file, newest first; leaves out `skip` (the drive being recorded)
    and any CSV changed in the last settle_s seconds."""
    out = []
    for drive_id in drive_ids(logs):
        if drive_id == skip:
            continue
        changed = _mtime(Path(logs) / f"{drive_id}.csv")
        if changed is None or now() - changed < settle_s:
            continue
        if not up_to_date(logs, drive_id):
            out.append(drive_id)
    return out


def write(logs, drive_id):
    """Analyze one drive and write its file (atomically: a .tmp, then a rename). Returns the document."""
    path = poi_path(logs, drive_id)
    base = Path(logs) / drive_id
    try:
        meta = json.loads(base.with_suffix(".json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        meta = {}
    try:
        doc = analyze(base.with_suffix(".csv"), meta, drive_id)
    except (OSError, ValueError, ArithmeticError) as e:
        doc = {"version": VERSION, "drive": drive_id, "error": f"{type(e).__name__}: {e}"[:200]}
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")            # *.tmp: ignored by the logs' .gitignore
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    return doc


# ---------- the phone's reply ----------

def _priority(p):
    """Warnings first, then the highlights, then the rest; each by time."""
    rank = {"crit": 0, "warn": 1}.get(p["level"])
    if rank is None:
        order = ("pull", "accel", "distance", "warmup", "battery", "top_speed", "peak_boost", "hard_brake")
        rank = 2 + (order.index(p["kind"]) if p["kind"] in order else len(order))
        if p["kind"] == "pull" and p.get("v", {}).get("redline"):
            rank = 1.5
    return (rank, p["t0"] if p["t0"] is not None else -1.0)


def compact(doc, drive_id, limit=REPLY_BYTES):
    """The phone's reply for a drive: the trip and as many points as fit in `limit` bytes."""
    if doc.get("error"):
        return {"id": drive_id, "state": "error", "error": str(doc["error"])[:200]}
    points = []
    for p in sorted(doc.get("points") or [], key=_priority):
        q = {k: p[k] for k in ("kind", "level", "t0", "t1", "text")}
        if p["kind"] in PHONE_V:
            q["v"] = p.get("v", {})
        points.append(q)
    out = {"id": drive_id, "state": "ready", "trip": doc.get("trip") or {}, "points": points,
           "points_total": len(points)}
    size = lambda: len(json.dumps(out, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    while out["points"] and size() > limit:
        out["points"].pop()
    return out


# ---------- command line ----------

def main(argv=None):
    ap = argparse.ArgumentParser(description="Write the points of interest of finished drives (logs/poi/).")
    ap.add_argument("--logs", type=Path, default=LOGS, help="the drives folder (default ~/carpi/logs)")
    ap.add_argument("--force", action="store_true", help="redo drives that already have a file")
    ap.add_argument("drives", nargs="*", help="drive ids (default: every drive that needs one)")
    args = ap.parse_args(argv)
    if args.drives:
        ids = [_check_id(i) for i in args.drives]
    else:
        ids = drive_ids(args.logs) if args.force else pending(args.logs, settle_s=0)
    for drive_id in ids:
        doc = write(args.logs, drive_id)
        print(f"{drive_id}: {doc['error'] if 'error' in doc else str(len(doc['points'])) + ' points'}", flush=True)
    print(f"{len(ids)} drive(s) written to {Path(args.logs) / FOLDER}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
