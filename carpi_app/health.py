"""
health.py - one health number per drive, and whether the latest drives have drifted from normal.

Shared by the analyzer's Health tab (views/health.py, via the drive summaries in data.py) and the public
viewer's "Health over time" section (analysis/carpi_analysis.fleet). numpy and pandas only, so the viewer
build can import it without Dash.

"Normal" is this car's own history, not a spec sheet: the median of every drive except the latest few,
with a robust spread. The wording stays neutral ("lower than normal"), because some changes are the
point: after the PCV repair, idle fuel trim should drop.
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
    logger's columns, forward-filled. meta: the drive's .json, for the misfire counts."""
    dt = df["elapsed_s"].diff().fillna(0).clip(lower=0, upper=1.0)
    rpm, coolant = _col(df, "rpm"), _col(df, "coolant_c")
    running = rpm > RUNNING_RPM
    steady = running & (coolant >= WARM_C) & _col(df, "lambda_cmd").between(0.98, 1.02)
    idle = steady & (rpm < 1000)        # the public viewer's idle band (carpi_analysis.trim_bands)
    return {
        "warmup_min": _warmup_min(df, running, coolant),
        "charge_v": _median_if(_col(df, "volts"), running, dt, 60),
        "idle_trim": _median_if(_col(df, "stft_pct") + _col(df, "ltft_pct"), idle, dt, 30),
        "rear_o2_trim": _median_if(_col(df, "lt_o2s2_trim_pct"), steady, dt, 60),
        "misfires": _misfires(meta),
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


def drift(values, key):
    """The latest RECENT drives against the ones before them (date order).

    normal: the earlier drives' median; band: where most single drives fall (median +- BAND robust
    spreads, never below 0 for values that never are); recent: the latest drives' median; flag:
    "higher" / "lower" when recent is more than LIMIT standard errors from normal (the standard error
    of a median of n is about 1.25 spread / sqrt(n)), else "steady". All None with too few drives."""
    vals = [float(v) for v in values if v is not None and np.isfinite(v)]
    if len(vals) < MIN_NORMAL + RECENT:
        return {"normal": None, "band": None, "recent": None, "flag": None}
    before, latest = np.array(vals[:-RECENT]), np.array(vals[-RECENT:])
    center = float(np.median(before))
    spread = max(1.4826 * float(np.median(np.abs(before - center))), METRICS[key][3])
    now = float(np.median(latest))
    limit = LIMIT * 1.2533 * spread / np.sqrt(RECENT)
    flag = "higher" if now > center + limit else "lower" if now < center - limit else "steady"
    lo = center - BAND * spread
    if before.min() >= 0:
        lo = max(lo, 0.0)
    return {"normal": _num(center), "band": [_num(lo), _num(center + BAND * spread)], "recent": _num(now),
            "flag": flag}


def verdict(key, d):
    """One plain line for a metric's drift(): "steady at 14.2 V (normal 14.3 V)"."""
    if d.get("flag") is None:
        return "not enough drives yet"
    _, unit, digits, _ = METRICS[key]
    u = f" {unit}" if unit else ""
    f = lambda x: f"{x:.{digits}f}{u}"
    if d["flag"] == "steady":
        return f"steady at {f(d['recent'])} (normal {f(d['normal'])})"
    return f"{d['flag']} than normal: {f(d['recent'])} (normal {f(d['normal'])})"
