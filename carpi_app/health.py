"""
health.py - one health number per drive, and whether the latest drives have drifted from normal.

Shared by the analyzer's Health tab (views/health.py, via the drive summaries in data.py) and the public
viewer's "Health over time" section (analysis/carpi_analysis.fleet). numpy and pandas only, so the viewer
build can import it without Dash.

"Normal" is this car's own history, not a spec sheet: the median of every drive except the latest few,
with a robust spread. The wording stays neutral ("lower than normal"), because some changes are the
point: after the PCV repair, idle fuel trim should drop. Warm-up time, charging voltage and idle trim
also move with the weather, so for them normal is only earlier drives at a similar outside temperature.
"""
import numpy as np
import pandas as pd

RUNNING_RPM = 400
WARM_C = 80             # "warm": the fuel-trim analysis and the warm-up time use the same line
COLD_START_C = 40       # a warm-up time only counts from a cold engine
RECENT = 5              # the latest drives compared with normal
MIN_NORMAL = 10         # drives needed to know what normal is
BAND = 2.0              # the chart's band: normal median +- 2 spreads, where most single drives fall
LIMIT = 3.0             # standard errors between the latest drives' median and normal that count as a change
TEMP_METRICS = ("warmup_min", "charge_v", "idle_trim")   # these move with the weather (Dec 2026, 86 drives)...
NEAR_C = 5.0            # ...so they're judged against earlier drives within 5 °C of the latest ones

# key: (label, unit, decimals, smallest spread: wobbles below this never flag)
METRICS = {
    "warmup_min": ("Warm-up time (cold start)", "min", 1, 1.0),
    "charge_v": ("Charging voltage", "V", 1, 0.1),
    "idle_trim": ("Idle fuel trim", "%", 1, 0.5),
    "rear_o2_trim": ("Rear O2 trim (catalyst)", "%", 1, 0.5),
    "misfires": ("Misfires per drive", "", 0, 1.0),
}


def _col(df, name):
    return pd.to_numeric(df[name], errors="coerce") if name in df else pd.Series(np.nan, index=df.index)


def _num(x, digits=2):
    x = float(x)
    return round(x, digits) if np.isfinite(x) else None


def _median_if(values, mask, dt, need_s):
    """Median of values where mask holds, if that covers at least need_s seconds; else None."""
    m = mask & values.notna()
    if dt[m].sum() < need_s:
        return None
    return _num(values[m].median())


def drive_metrics(df, meta=None):
    """One number per metric for a drive (None where the drive can't tell), from a frame with the
    logger's columns, forward-filled, plus its outside temperature (ambient_c, °C: context for drift(),
    not a metric). meta: the drive's .json, for the misfire counts."""
    dt = df["elapsed_s"].diff().fillna(0).clip(lower=0, upper=1.0)
    rpm, coolant = _col(df, "rpm"), _col(df, "coolant_c")
    ambient = _col(df, "ambient_c").dropna()
    running = rpm > RUNNING_RPM
    steady = running & (coolant >= WARM_C) & _col(df, "lambda_cmd").between(0.98, 1.02)
    idle = steady & (rpm < 1000)        # the public viewer's idle band (carpi_analysis.trim_bands)
    return {
        "warmup_min": _warmup_min(df, running, coolant),
        "charge_v": _median_if(_col(df, "volts"), running, dt, 60),
        "idle_trim": _median_if(_col(df, "stft_pct") + _col(df, "ltft_pct"), idle, dt, 30),
        "rear_o2_trim": _median_if(_col(df, "lt_o2s2_trim_pct"), steady, dt, 60),
        "misfires": _misfires(meta),
        "ambient_c": _num(ambient.median(), 1) if len(ambient) else None,
    }


def _warmup_min(df, running, coolant):
    if not running.any():
        return None
    start = running.idxmax()
    after = coolant.loc[start:].dropna()
    if after.empty or after.iloc[0] > COLD_START_C:
        return None
    warm = after[after >= WARM_C]
    if warm.empty:
        return None
    t = df["elapsed_s"]
    return _num((t[warm.index[0]] - t[start]) / 60)


def _misfires(meta):
    car = meta.get("car") if isinstance(meta, dict) else None
    misfires = car.get("misfires") if isinstance(car, dict) else None
    counts = misfires.get("this_cycle") if isinstance(misfires, dict) else None
    if not isinstance(counts, list):
        return None
    return int(sum(c for c in counts if isinstance(c, (int, float)) and not isinstance(c, bool)))


def drift(values, key, temps=None):
    """The latest RECENT drives against the ones before them (date order).

    normal: the earlier drives' median; band: where most single drives fall (median +- BAND robust
    spreads, never below 0 for values that never are); recent: the latest drives' median; flag:
    "higher" / "lower" when recent is more than LIMIT standard errors from normal (the standard error
    of a median of n is about 1.25 spread / sqrt(n)), else "steady". All None with too few drives.

    temps: each drive's outside temperature (°C, None if unknown). For the TEMP_METRICS, normal is then
    only the earlier drives within NEAR_C of the latest drives' median temperature (temp_c; drives
    without one are left out), and with fewer than MIN_NORMAL of those there's no flag yet. Winter's
    lower idle trim isn't a repair, nor its longer warm-up a fault. n_normal: how many drives normal
    comes from."""
    temps = temps if temps is not None else [None] * len(values)
    pairs = [(float(v), float(t) if t is not None and np.isfinite(t) else None)
             for v, t in zip(values, temps) if v is not None and np.isfinite(v)]
    none = {"normal": None, "band": None, "recent": None, "flag": None, "temp_c": None, "n_normal": None}
    if len(pairs) < MIN_NORMAL + RECENT:
        return none
    before, latest = pairs[:-RECENT], pairs[-RECENT:]
    now = float(np.median([v for v, _ in latest]))
    known = [t for _, t in latest if t is not None]
    temp = float(np.median(known)) if key in TEMP_METRICS and known else None
    if temp is not None:
        before = [(v, t) for v, t in before if t is not None and abs(t - temp) <= NEAR_C]
        if len(before) < MIN_NORMAL:
            return {**none, "recent": _num(now), "temp_c": _num(temp, 1), "n_normal": len(before)}
    b = np.array([v for v, _ in before])
    center = float(np.median(b))
    spread = max(1.4826 * float(np.median(np.abs(b - center))), METRICS[key][3])
    limit = LIMIT * 1.2533 * spread / np.sqrt(RECENT)
    flag = "higher" if now > center + limit else "lower" if now < center - limit else "steady"
    lo = center - BAND * spread
    if b.min() >= 0:
        lo = max(lo, 0.0)
    return {"normal": _num(center), "band": [_num(lo), _num(center + BAND * spread)], "recent": _num(now),
            "flag": flag, "temp_c": _num(temp, 1) if temp is not None else None, "n_normal": len(b)}


def temp_text(t):
    """-2.6 -> "-3 °C" (never "-0 °C"); None -> "no temperature"."""
    return "no temperature" if t is None else f"{round(t)} °C"


def verdict(key, d):
    """One plain line for a metric's drift(): "steady at 14.2 V (normal 14.3 V)", naming the temperature
    for the TEMP_METRICS: "steady at 14.6 V (normal 14.5 V at around -3 °C, 12 drives)"."""
    temp = d.get("temp_c")
    if d.get("flag") is None:
        if temp is not None:
            return f"not enough drives near {temp_text(temp)} yet: {d['n_normal']} of {MIN_NORMAL}"
        return "not enough drives yet"
    _, unit, digits, _ = METRICS[key]
    u = f" {unit}" if unit else ""
    f = lambda x: f"{x:.{digits}f}{u}"
    at = f" at around {temp_text(temp)}, {d['n_normal']} drives" if temp is not None else ""
    if d["flag"] == "steady":
        return f"steady at {f(d['recent'])} (normal {f(d['normal'])}{at})"
    return f"{d['flag']} than normal: {f(d['recent'])} (normal {f(d['normal'])}{at})"
