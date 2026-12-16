"""
dyno.py - the gear for every moment, and a "virtual dyno" curve for each full-throttle pull.

Shared by the analyzer (the `gear` channel, the Dyno tab) and the public viewer's build (a drive's pulls
in its <id>.json). numpy and pandas only.

How a curve is made: in one gear, engine speed fixes road speed (v = rpm / ratio), and rpm is far finer
than the whole-km/h speed reading. The power reaching the road is what it takes to speed the car up
plus what air and tyres take away:

    P_wheel = m*k * v * dv/dt  +  (1/2 rho CdA v^2  +  Crr m g) * v      (k: spinning parts, by gear)

v*dv/dt is half the time-derivative of v^2, so v^2 is smoothed with a local quadratic fit (about
+-0.6 s around each moment) and differentiated. A constant-power pull is close to a straight line in
v^2, and a local fit follows the turbo spooling up without ringing at the ends of the pull.
Engine power = wheel power / drivetrain efficiency, corrected to standard air (SAE J1349), and
torque (lb-ft) = hp * 5252 / rpm.

With the motion sensor fitted and aligned through the pull ("method": "accel"), its forward reading f
(in g) replaces the m*dv/dt term. An accelerometer feels the road's slope as well as the speeding up
(f = dv/dt / g + sin(slope)), so a pull up or down a hill no longer reads high or low:

    P_wheel = (m*g*f + m*(k-1)*dv/dt) * v  +  (1/2 rho CdA v^2  +  Crr m g) * v

The speed-only curve is still worked out as a check ("check": its peak and the difference). The car
squatting under power tilts the sensor back a little and can add a few percent.
"""
import math

import numpy as np
import pandas as pd

from .events import HARD_PEDAL, HARD_THROTTLE     # the analyzer's "Hard acceleration" rule

# rpm per km/h in each gear, measured Dec 16, 2026 from 560k samples over 85 drives (6-speed DSG)
GEARS = {6: 19.0, 5: 24.1, 4: 31.7, 3: 46.1, 2: 73.5}
GEAR_TOL = 0.05         # a ratio within 5% of a gear's is that gear
FIRST_ABOVE = 100.0     # rpm per km/h above this: 1st (it rarely reaches the speeds the table came from)
MIN_KPH = 5             # slower than this the whole-km/h reading is too coarse to tell gears apart

# the test car and its assumptions (shown with every curve)
MASS_KG = 3650 * 0.45359237     # 2017 A3 sedan 2.0T quattro, about 3,450 lb, plus a driver
WHEEL_M = 1.99                   # tyre circumference, m (225/45 R17 and 225/40 R18 are both about this)
CDA = 0.65                       # drag coefficient x frontal area, m^2
CRR = 0.012                      # rolling resistance
DRIVETRAIN = 0.85                # 15% lost between the crank and the road
G = 9.80665
ASSUMPTIONS = ("Estimated from how fast the car sped up, assuming 3,650 lb with a driver (plus 5% in 6th gear "
               "to 23% in 2nd for spinning parts), drag area 0.65 m², rolling resistance 0.012 and 15% "
               "drivetrain loss, corrected to "
               "SAE J1349 standard air (25 °C, 99 kPa). Pulls in the same gear compare to within a few "
               "percent; the absolute numbers are good to about ±10%.")

MIN_PULL_S = 2.0        # a pull: full throttle in one gear for at least 2 s ...
MIN_PULL_RPM = 1500     # ... climbing at least 1,500 rpm
SLIP = 0.03             # a pull's ends are trimmed while rpm and road speed disagree by more (clutch engaging)
GAP_ROWS = 3            # a pull survives this many rows without a clear gear (a speed reading lagging)
STEP_RPM = 100
SMOOTH_S = 0.6          # half-width of the local fit, seconds
ACCEL_COVER = 0.9       # the motion sensor must have read at least this share of the pull's rows


def _col(df, name, default=np.nan):
    return pd.to_numeric(df[name], errors="coerce") if name in df else pd.Series(default, index=df.index)


def gear_series(df):
    """The gear at each row (1-6), NaN while stopped, creeping, shifting or slipping."""
    rpm, kph = _col(df, "rpm"), _col(df, "speed_kph")
    ratio = (rpm / kph).where((kph >= MIN_KPH) & (rpm > 400))
    gear = pd.Series(np.nan, index=df.index)
    for g, r in GEARS.items():
        gear[(ratio / r - 1).abs() <= GEAR_TOL] = g
    gear[ratio > FIRST_ABOVE] = 1
    return gear


def rotating(gear):
    """Effective-mass factor for the parts that spin up with the car: wheels, driveline and the engine,
    which turns ~9x faster than the wheels in 2nd. Wong's rule of thumb for cars: 1.04 + 0.0025 N^2,
    N the overall ratio engine:wheel (from the measured rpm per km/h)."""
    n = GEARS[gear] * 60 * WHEEL_M / 1000
    return 1.04 + 0.0025 * n * n


def sae_factor(baro_kpa, air_c):
    """SAE J1349 correction to 25 °C and 99 kPa (humidity unknown, so the full barometer reading)."""
    return 1.18 * (99.0 / baro_kpa) * math.sqrt((air_c + 273.0) / 298.0) - 0.18


def segments(df):
    """(first row, last row, gear) for each full-throttle stretch in one gear that counts as a pull."""
    hard = (_col(df, "pedal_pct") >= HARD_PEDAL) & (_col(df, "throttle_pct") >= HARD_THROTTLE) & (_col(df, "rpm") > 1500)
    gear = gear_series(df).where(hard)
    # a short gap with the same gear on both sides (a lagging speed reading) doesn't end a pull; a gap
    # between two different gears is a shift, and stays a gap
    before, after = gear.ffill(limit=GAP_ROWS), gear.bfill(limit=GAP_ROWS)
    gear = gear.fillna(before.where(before == after)).where(hard)
    t, rpm = _col(df, "elapsed_s").to_numpy(), _col(df, "rpm").to_numpy()
    ratio = (_col(df, "rpm") / _col(df, "speed_kph")).to_numpy()
    g = gear.to_numpy()
    out, i, n = [], 0, len(df)
    while i < n:
        if np.isnan(g[i]) or g[i] == 1:
            i += 1
            continue
        j = i
        while j + 1 < n and g[j + 1] == g[i]:
            j += 1
        a, b = _rising(rpm, i, j)
        off = lambda k: not abs(ratio[k] / GEARS[int(g[i])] - 1) <= SLIP      # NaN counts as off
        while a < b and off(a):
            a += 1
        while b > a and off(b):
            b -= 1
        if b > a and t[b] - t[a] >= MIN_PULL_S and rpm[b] - rpm[a] >= MIN_PULL_RPM:
            out.append((a, b, int(g[i])))
        i = j + 1
    return out


def _rising(rpm, i, j):
    """Rows i..j trimmed to where rpm climbs: from its lowest point to its highest after that."""
    span = np.nan_to_num(rpm[i:j + 1], nan=-np.inf)
    lo = int(np.argmax(-np.where(np.isfinite(span), span, np.inf)))       # lowest
    hi = lo + int(np.argmax(span[lo:]))                                     # highest after it
    return i + lo, i + hi


def _local_quadratic(t, y, at, half):
    """Value and slope of y(t) at each time in `at`, from a tricube-weighted quadratic fit of the
    points within `half` seconds (widened where the rows are sparse)."""
    d = t[None, :] - at[:, None]
    h = np.maximum(half, np.sort(np.abs(d), axis=1)[:, min(6, d.shape[1] - 1)] * 1.01)
    w = np.clip(1 - (np.abs(d) / h[:, None]) ** 3, 0, None) ** 3
    s = [np.sum(w * d ** k, axis=1) for k in range(5)]
    r = [np.sum(w * d ** k * y[None, :], axis=1) for k in range(3)]
    a = np.stack([np.stack([s[0], s[1], s[2]], -1), np.stack([s[1], s[2], s[3]], -1),
                  np.stack([s[2], s[3], s[4]], -1)], -2)
    coef = np.linalg.solve(a, np.stack(r, -1)[..., None])[..., 0]
    return coef[:, 0], coef[:, 1]


def _local_mean(t, y, at, half):
    """A tricube-weighted mean of y within `half` seconds of each time in `at`: smooths a reading
    that's already measured (the motion sensor's) without the overshoot a fit has at a sudden step."""
    d = np.abs(t[None, :] - at[:, None])
    h = np.maximum(half, np.sort(d, axis=1)[:, min(2, d.shape[1] - 1)] * 1.01)
    w = np.clip(1 - (d / h[:, None]) ** 3, 0, None) ** 3
    return np.sum(w * y[None, :], axis=1) / np.sum(w, axis=1)


def _median_or(series, default):
    v = series.median()
    return float(v) if pd.notna(v) else default


def curve(df, i, j, gear):
    """The power and torque curve for rows i..j (one gear), every 100 rpm. None if it can't be fitted."""
    seg = df.iloc[i:j + 1]
    t = _col(seg, "elapsed_s").to_numpy(dtype=float)
    rpm = _col(seg, "rpm").to_numpy(dtype=float)
    ok = np.isfinite(t) & np.isfinite(rpm)
    t, rpm = t[ok], rpm[ok]
    if len(t) < 8:
        return None
    ratio = GEARS[gear]
    v = rpm / ratio / 3.6
    tt = np.linspace(t[0], t[-1], 200)
    try:
        v2, dv2 = _local_quadratic(t, v * v, tt, SMOOTH_S)    # v^2 and d(v^2)/dt
    except np.linalg.LinAlgError:
        return None
    if (v2 <= 0).any():
        return None
    vv = np.sqrt(v2)
    rpm_fit = vv * 3.6 * ratio

    baro = _median_or(_col(seg, "baro_kpa"), 99.0)
    air = _median_or(_col(seg, "ambient_c"), np.nan)
    if not np.isfinite(air):
        air = _median_or(_col(seg, "iat_c"), 25.0)
    rho = baro * 1000 / (287.05 * (air + 273.15))
    losses = (0.5 * rho * CDA * v2 + CRR * MASS_KG * G) * vv
    p_speed = 0.5 * MASS_KG * rotating(gear) * dv2 + losses
    p_accel = None
    f = _col(seg, "accel_fwd_g").to_numpy(dtype=float)[ok]
    fin = np.isfinite(f)
    if fin.mean() >= ACCEL_COVER and fin.sum() >= 8:
        # each row's reading is the average since the row before: it belongs half a row earlier
        tf = t[fin] - float(np.median(np.diff(t))) / 2
        f_fit = _local_mean(tf, f[fin], tt, SMOOTH_S / 2)
        a = dv2 / (2 * vv)
        p_accel = MASS_KG * (G * f_fit + (rotating(gear) - 1) * a) * vv + losses
    cf = sae_factor(baro, air)

    rising = np.concatenate([[True], np.diff(rpm_fit) > 0])  # interpolation needs rpm going up
    if rising.sum() < 10:
        return None
    x = rpm_fit[rising]
    grid = np.arange(math.ceil(x.min() / STEP_RPM) * STEP_RPM, x.max() + 1e-6, STEP_RPM)
    if len(grid) < 5:
        return None

    def on_grid(p_wheel):
        whp = p_wheel[rising] / 745.7
        return np.interp(grid, x, whp), np.interp(grid, x, whp / DRIVETRAIN * cf)

    w, e = on_grid(p_accel if p_accel is not None else p_speed)
    tq = e * 5252 / grid
    k_hp, k_tq = int(np.argmax(e)), int(np.argmax(tq))
    r1 = lambda a: [round(float(v), 1) for v in a]
    out = {"gear": gear, "t0": round(float(t[0]), 1), "t1": round(float(t[-1]), 1),
           "rpm": [int(r) for r in grid], "whp": r1(w), "hp": r1(e), "tq": r1(tq),
           "peak_hp": [round(float(e[k_hp]), 1), int(grid[k_hp])],
           "peak_tq": [round(float(tq[k_tq]), 1), int(grid[k_tq])],
           "air_c": round(air, 1), "baro_kpa": round(baro, 1), "sae": round(cf, 3),
           "method": "accel" if p_accel is not None else "speed"}
    if p_accel is not None:
        speed_peak = float(on_grid(p_speed)[1].max())
        out["check"] = {"speed_peak_hp": round(speed_peak, 1),
                        "diff_pct": round((speed_peak - float(e[k_hp])) / float(e[k_hp]) * 100, 1)}
    return out


def pulls(df):
    """Every qualifying pull in a drive (rows in time order, forward-filled), as curve dicts."""
    df = df.reset_index(drop=True)
    return [c for i, j, g in segments(df) if (c := curve(df, i, j, g)) is not None]
