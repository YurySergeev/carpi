#!/usr/bin/env python3
"""
carpi_analysis.py - summarize CarPi drive CSVs: one drive, or every drive at once (fleet).

Used by build_site.py for the drive viewer, and on its own as a quick report:
    python analysis/carpi_analysis.py data/drive-2026-09-25_203526.csv

The wall-clock `time` column is never used: it can be wrong until NTP syncs, and
the published site shouldn't reveal when the car was driven. Everything runs on
`elapsed_s`.
"""
import datetime
import io
import json
import math
import re
import sys
from pathlib import Path

import pandas as pd

ROOT = str(Path(__file__).resolve().parents[1])
if ROOT not in sys.path:          # the repo root: the health math is shared with the analyzer app
    sys.path.append(ROOT)
from carpi_app import dyno, health    # noqa: E402  (numpy + pandas only)

REQUIRED = ["elapsed_s", "rpm", "speed_kph", "stft_pct", "ltft_pct", "coolant_c",
            "lambda_cmd", "boost_act_kpa", "baro_kpa"]
KPH_TO_MPH = 0.621371
KPA_PER_PSI = 6.895
RUNNING_RPM = 400
COLD_RUN_MIN = 10       # minutes: a shorter run may end before the engine warms up
BANDS = [("Idle, under 1,000", 0, 1000), ("1,000–1,800", 1000, 1800),
         ("1,800–2,500", 1800, 2500), ("2,500 and up", 2500, math.inf)]
# The viewer's "Health over time" charts. Idle trim isn't here: the finding already charts it.
HEALTH_CHARTS = ["warmup_min", "charge_v", "rear_o2_trim", "misfires"]
MIN_MISFIRE_DRIVES = 5      # misfire counts exist from Dec 2026 on; chart them once a few drives have them
# trace column -> decimals
TRACE_SIGNALS = {
    "speed_mph": 1, "rpm": 0, "boost_psi": 2, "trim_pct": 1, "load_pct": 1,
    "timing_deg": 1, "lambda": 3, "coolant_c": 0, "rail_bar": 1, "pedal_pct": 1,
}


class DriveError(ValueError):
    """The CSV can't be analyzed (missing file, columns or rows)."""


# ---------- loading and masks ----------

def load_drive(path):
    path = Path(path)
    if not path.exists():
        raise DriveError(f"{path}: file not found")
    # A power cut can leave NUL padding and a half-written last line; a cut-off
    # number ("1295.3" -> "12") would parse as a wrong value, so drop that line.
    raw = path.read_bytes().rstrip(b"\0")
    if not raw.endswith(b"\n"):
        raw = raw[: raw.rfind(b"\n") + 1]
    if not raw.strip():
        raise DriveError(f"{path.name}: no data")
    df = pd.read_csv(io.BytesIO(raw))
    missing = [c for c in REQUIRED if c not in df.columns]
    if missing:
        raise DriveError(f"{path.name}: missing column(s) {', '.join(missing)}")
    for col in df.columns.drop("time", errors="ignore"):   # a garbled value -> NaN, not a text column
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df[df["elapsed_s"].notna()]
    if df.empty:
        raise DriveError(f"{path.name}: no rows")
    return df.ffill().reset_index(drop=True)  # slow PIDs are blank between samples


def _dt(df):
    return df["elapsed_s"].diff().fillna(0)


def _running(df):
    return df["rpm"] > RUNNING_RPM


def _steady(df):
    """Warm engine in closed loop: the conditions fuel trims are meaningful in."""
    return _running(df) & (df["coolant_c"] >= 80) & df["lambda_cmd"].between(0.98, 1.02)


def _warm_idle(df):
    return _steady(df) & (df["rpm"] < 1000) & (df["speed_kph"] == 0)


def _boost_psi(df):
    return (df["boost_act_kpa"] - df["baro_kpa"]) / KPA_PER_PSI


def _num(x):
    """NaN/None -> None, numpy scalars -> plain float, so results are JSON-safe."""
    if x is None:
        return None
    x = float(x)
    return x if math.isfinite(x) else None


def _median(df, col, mask):
    if col not in df.columns or not mask.any():
        return None
    return _num(df.loc[mask, col].median())


# ---------- analysis ----------

def trim_bands(df, steady=True):
    """Fuel trim by rpm band. Total is the median of per-row STFT + LTFT."""
    base = _steady(df) if steady else _running(df)
    dt = _dt(df)
    total = df["stft_pct"] + df["ltft_pct"]
    out = []
    for label, lo, hi in BANDS:
        m = base & (df["rpm"] >= lo) & (df["rpm"] < hi)
        out.append({
            "label": label,
            "seconds": round(float(dt[m].sum()), 1),
            "stft_pct": _median(df, "stft_pct", m),
            "ltft_pct": _median(df, "ltft_pct", m),
            "total_pct": _num(total[m].median()) if m.any() else None,
        })
    return out


def summarize(df, steady_bands=None):
    """Headline numbers. Pass trim_bands(df, steady=True) if already computed."""
    if steady_bands is None:
        steady_bands = trim_bands(df, steady=True)
    dt = _dt(df)
    speed = df["speed_kph"]
    moving = speed > 0
    boost = _boost_psi(df)
    peak = boost.idxmax() if boost.notna().any() else None
    running = _running(df)
    return {
        "samples": int(len(df)),
        "duration_s": round(float(df["elapsed_s"].iloc[-1]), 1),
        "engine_start_s": _num(df.loc[running, "elapsed_s"].iloc[0]) if running.any() else None,
        "distance_mi": round(float((speed * dt).sum() / 3600 * KPH_TO_MPH), 2),
        "max_speed_mph": round(float(speed.max() * KPH_TO_MPH), 1),
        "avg_moving_mph": round(float(speed[moving].mean() * KPH_TO_MPH), 1) if moving.any() else None,
        "peak_boost_psi": round(float(boost[peak]), 2) if peak is not None else None,
        "peak_boost_rpm": _num(df.at[peak, "rpm"]) if peak is not None else None,
        "peak_boost_pedal_pct": _num(df.at[peak, "pedal_pct"]) if peak is not None and "pedal_pct" in df else None,
        "idle_rpm": _median(df, "rpm", _warm_idle(df)),
        "max_rpm": _num(df["rpm"].max()),
        "idle_trim_pct": steady_bands[0]["total_pct"],
    }


def _check(name, reference, measured, ok):
    return {"name": name, "reference": reference, "measured": measured, "pass": ok}


def sensor_checks(df):
    """Each decoded signal against a physical or expected reference.
    "pass" is None when the drive lacks the data to run the check."""
    idle, steady, running = _warm_idle(df), _steady(df), _running(df)
    cruise = steady & (df["rpm"] > 1500) & (df["speed_kph"] > 40)
    checks = []

    boost, baro = _median(df, "boost_act_kpa", idle), _median(df, "baro_kpa", idle)
    checks.append(_check(
        "Boost decoding", "At idle, boost pressure equals barometric pressure",
        f"{boost:.1f} kPa vs {baro:.0f} kPa" if None not in (boost, baro) else "no warm idle",
        abs(boost - baro) <= 2 if None not in (boost, baro) else None))

    lam, cmd = _median(df, "lambda", cruise), _median(df, "lambda_cmd", cruise)
    checks.append(_check(
        "Air-fuel control", "Actual λ tracks commanded λ at cruise",
        f"{lam:.3f} vs {cmd:.3f}" if None not in (lam, cmd) else "no cruise data",
        abs(lam - cmd) <= 0.02 if None not in (lam, cmd) else None))

    rail_idle = _median(df, "rail_kpa", idle)
    rail_max = _num(df["rail_kpa"].max()) if "rail_kpa" in df else None
    ok = None if None in (rail_idle, rail_max) else (30 <= rail_idle / 100 <= 100 and rail_max / 100 <= 220)
    checks.append(_check(
        "Fuel rail pressure", "Direct injection: tens of bar at idle, about 200 bar max",
        f"{rail_idle / 100:.0f} bar idle, {rail_max / 100:.0f} bar max" if ok is not None else "no data", ok))

    rpm = _median(df, "rpm", idle)
    checks.append(_check(
        "RPM decoding", "Warm idle around 800 rpm",
        f"{rpm:.0f} rpm" if rpm is not None else "no warm idle",
        650 <= rpm <= 950 if rpm is not None else None))

    volts = df.loc[running, "volts"].dropna() if "volts" in df else pd.Series(dtype=float)
    if volts.empty:
        measured, ok = "no data", None
    else:
        v_med, v_peak = float(volts.median()), float(volts.max())
        measured, ok = f"{v_med:.1f} V median, {v_peak:.1f} V peak", v_peak >= 13.5 and v_med >= 12.2
    checks.append(_check(
        "Charging", "Alternator charges (peak ≥ 13.5 V); smart charging can rest near 12.5–13 V",
        measured, ok))

    coolant = _num(df["coolant_c"].max())
    ran_min = float(_dt(df)[running].sum()) / 60
    if coolant is None:
        measured, ok = "no data", None
    elif coolant < 85 and ran_min < COLD_RUN_MIN:
        measured, ok = f"never warmed up ({coolant:.0f} °C peak)", None   # too short to judge
    else:
        measured, ok = f"{coolant:.0f} °C peak", 85 <= coolant <= 110
    checks.append(_check("Coolant", "Thermostat holds about 95–105 °C at light load", measured, ok))

    o2, o2trim = _median(df, "o2s2_v", steady), _median(df, "lt_o2s2_trim_pct", steady)
    ok = None if None in (o2, o2trim) else (0.6 <= o2 <= 0.9 and abs(o2trim) <= 3)
    checks.append(_check(
        "Catalyst", "Steady downstream O2 voltage, trim near zero",
        f"{o2:.2f} V, {o2trim:+.1f}% trim" if ok is not None else "no data", ok))
    return checks


# ---------- every drive at once (the viewer's story) ----------

# Drive groups by the tag set on the phone page: a listed tag goes to that group, any other tag
# (baseline, none) to the first. A point's group in fleet() is its index in this list.
GROUPS = [("Before PCV repair", ()), ("After PCV repair", ("post-pcv",))]
MIN_ROWS = 10       # shorter logs are a key-on without a drive; publish.py leaves them out too
DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
NAME_DATE = re.compile(r"drive-(\d{4}-\d{2}-\d{2})_")    # drive-2026-09-25_203526.csv (older logger)


def _iso_date(text):
    """'2026-11-04' -> '2026-11-04'; not a real date -> None."""
    if not DAY.fullmatch(text):
        return None
    try:
        return datetime.date.fromisoformat(text).isoformat()
    except ValueError:   # 2026-13-45
        return None


def drive_meta(csv):
    """The drive's .json sidecar as a dict; {} when it's missing, empty or not a JSON object."""
    try:
        meta = json.loads(Path(csv).with_suffix(".json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return meta if isinstance(meta, dict) else {}


def drive_date(csv, meta):
    """The day a drive was logged, never the time: the corrected start, else the start, else the
    file name (2026-11-04/drive-210710.csv or drive-2026-09-25_203526.csv). None if none has a date."""
    for key in ("start_corrected", "start"):
        if isinstance(meta.get(key), str) and (day := _iso_date(meta[key][:10])):
            return day
    csv = Path(csv)
    if m := NAME_DATE.match(csv.name):
        return _iso_date(m.group(1))
    return _iso_date(csv.parent.name)


def group_index(tag):
    for i, (_, tags) in enumerate(GROUPS):
        if tag in tags:
            return i
    return 0


def fleet(paths):
    """The viewer's story from every drive: totals, fuel trim by rpm band pooled per group (each
    drive's band weighted by its time in the band), one idle-trim point per drive, and every sensor
    check tallied, and drives and miles per day. A drive that can't be analyzed (missing columns, under
    MIN_ROWS rows, no date) is skipped and counted. Dates only, never a time of day."""
    totals = {"drives": 0, "skipped": 0, "miles": 0.0, "hours": 0.0, "samples": 0, "latest": None}
    counts = [{"drives": 0, "miles": 0.0} for _ in GROUPS]
    pooled = [[[0.0, 0.0] for _ in BANDS] for _ in GROUPS]    # per group, per band: [sum trim x s, sum s]
    points, checks, healths = [], {}, []
    per_day = {}                                              # day -> [drives, miles]
    for path in sorted(Path(p) for p in paths):
        meta = drive_meta(path)
        day = drive_date(path, meta)
        try:
            if day is None:
                raise DriveError(f"{path.name}: no date")
            df = load_drive(path)
            if len(df) < MIN_ROWS:
                raise DriveError(f"{path.name}: under {MIN_ROWS} rows")
        except DriveError:
            totals["skipped"] += 1
            continue
        bands = trim_bands(df, steady=True)
        s = summarize(df, bands)
        g = group_index(meta.get("tag"))
        totals["drives"] += 1
        totals["miles"] += s["distance_mi"]
        totals["hours"] += s["duration_s"] / 3600
        totals["samples"] += s["samples"]
        totals["latest"] = max(totals["latest"] or day, day)
        today = per_day.setdefault(day, [0, 0.0])
        today[0] += 1
        today[1] += s["distance_mi"]
        counts[g]["drives"] += 1
        counts[g]["miles"] += s["distance_mi"]
        for acc, b in zip(pooled[g], bands):
            if b["total_pct"] is not None:
                acc[0] += b["total_pct"] * b["seconds"]
                acc[1] += b["seconds"]
        if s["idle_trim_pct"] is not None:
            points.append([day, round(s["idle_trim_pct"], 2), g, round(s["duration_s"] / 60)])
        healths.append((day, g, health.drive_metrics(df, meta)))
        for c in sensor_checks(df):
            t = checks.setdefault(c["name"], {"name": c["name"], "reference": c["reference"],
                                              "passed": 0, "failed": 0, "not_run": 0})
            t[{True: "passed", False: "failed", None: "not_run"}[c["pass"]]] += 1
    totals["miles"] = round(totals["miles"], 1)
    totals["hours"] = round(totals["hours"], 1)
    groups = [{
        "label": label, "drives": n["drives"], "miles": round(n["miles"], 1),
        "bands": [{"label": band[0], "seconds": round(sec, 1),
                   "total_pct": round(trim / sec, 2) if sec > 0 else None}
                  for band, (trim, sec) in zip(BANDS, acc)],
    } for (label, _), n, acc in zip(GROUPS, counts, pooled)]
    points.sort(key=lambda p: p[0])
    return {"totals": totals, "groups": groups, "points": points, "checks": list(checks.values()),
            "health": health_story(healths),
            "days": [[d, n, round(mi, 1)] for d, (n, mi) in sorted(per_day.items())]}


def health_story(healths):
    """[(day, group, health.drive_metrics)] -> one chart per metric that has drives: its points by date
    ([day, value, group, outside °C or None]), the car's normal band and the verdict on the latest drives
    (for the weather-dependent metrics, against earlier drives at a similar temperature). Dates only."""
    healths = sorted(healths, key=lambda h: h[0])           # stable: same-day drives keep their file order
    out = []
    for key in HEALTH_CHARTS:
        pts = [[day, m[key], g, m.get("ambient_c")] for day, g, m in healths if m[key] is not None]
        if not pts or (key == "misfires" and len(pts) < MIN_MISFIRE_DRIVES):
            continue
        label, unit, digits, _ = health.METRICS[key]
        d = health.drift([p[1] for p in pts], key, [p[3] for p in pts])
        out.append({"key": key, "label": label, "unit": unit, "digits": digits, "points": pts, **d,
                    "verdict": health.verdict(key, d)})
    return out


def trace(df):
    """One-second medians of the signals the viewer plots, as JSON-safe columns."""
    src = pd.DataFrame({"t": df["elapsed_s"].astype(int)})
    src["speed_mph"] = df["speed_kph"] * KPH_TO_MPH
    src["rpm"] = df["rpm"]
    src["boost_psi"] = _boost_psi(df).clip(lower=0)
    src["trim_pct"] = (df["stft_pct"] + df["ltft_pct"]).where(_running(df))
    src["rail_bar"] = df["rail_kpa"] / 100 if "rail_kpa" in df else float("nan")
    for col in ("load_pct", "timing_deg", "lambda", "coolant_c", "pedal_pct"):
        src[col] = df[col] if col in df else float("nan")
    binned = src.groupby("t").median()
    out = {"t": [int(t) for t in binned.index]}
    for col, decimals in TRACE_SIGNALS.items():
        out[col] = [None if (v := _num(x)) is None else round(v, decimals) for x in binned[col]]
    return out


def analyze(path):
    df = load_drive(path)
    steady = trim_bands(df, steady=True)
    return {
        "summary": summarize(df, steady_bands=steady),
        "checks": sensor_checks(df),
        "bands": {"steady": steady, "all": trim_bands(df, steady=False)},
        "trace": trace(df),
        "dyno": dyno.pulls(df),
    }


# ---------- CLI ----------

def _fmt(v, spec):
    return "–" if v is None else format(v, spec)


def main(argv):
    if len(argv) != 2:
        sys.exit("usage: carpi_analysis.py <drive.csv>")
    sys.stdout.reconfigure(encoding="utf-8")   # λ and °C on a Windows console
    try:
        result = analyze(argv[1])
    except DriveError as e:
        sys.exit(str(e))
    s = result["summary"]
    print(f"{Path(argv[1]).name}: {s['duration_s'] / 60:.1f} min, {s['samples']:,} rows, "
          f"{s['distance_mi']:.1f} mi, {s['max_speed_mph']:.0f} mph max")
    print(f"peak boost {_fmt(s['peak_boost_psi'], '.1f')} psi at {_fmt(s['peak_boost_rpm'], '.0f')} rpm, "
          f"warm idle {_fmt(s['idle_rpm'], '.0f')} rpm\n")
    print(f"{'Fuel trim (steady state)':<26}{'time':>7}{'short':>8}{'long':>8}{'total':>8}")
    for b in result["bands"]["steady"]:
        print(f"{b['label']:<26}{b['seconds']:>6.0f}s{_fmt(b['stft_pct'], '+8.1f')}"
              f"{_fmt(b['ltft_pct'], '+8.1f')}{_fmt(b['total_pct'], '+8.1f')}")
    print()
    for c in result["checks"]:
        mark = {True: "pass", False: "FAIL", None: "skip"}[c["pass"]]
        print(f"[{mark}] {c['name']:<20} {c['measured']:<26} ({c['reference']})")


if __name__ == "__main__":
    main(sys.argv)
