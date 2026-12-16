"""carpi_app/dyno.py: gears from rpm per km/h, pulls in one gear, and a power/torque curve per pull."""
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from carpi_app import dyno

REPO = Path(__file__).resolve().parents[2]


# ---------- gears ----------

@pytest.mark.parametrize("rpm, kph, gear", [
    (1900, 100, 6), (2410, 100, 5), (3170, 100, 4), (4610, 100, 3), (3675, 50, 2), (2200, 20, 1),
    (2000, 100, np.nan),       # between 5th and 6th: mid-shift or slipping, no gear
    (800, 0, np.nan),          # stopped
    (2500, 3, np.nan),         # creeping: speed too coarse to tell
])
def test_gears_come_from_the_measured_ratios(rpm, kph, gear):
    g = dyno.gear_series(pd.DataFrame({"rpm": [rpm], "speed_kph": [kph]}))
    assert (np.isnan(gear) and np.isnan(g[0])) or g[0] == gear


# ---------- a simulated pull with a known engine ----------

def simulate(gear=3, engine_hp=200.0, rpm0=2500, rpm1=6300, dt=0.13, baro=99.0, air_c=25.0, noise=0.0,
             lead_s=2.0, seed=1, grade=0.0, accel=False):
    """A constant-power pull: wheel power = engine power x drivetrain efficiency, minus nothing else;
    integrate m*k*dv/dt = P/v - drag - rolling - climbing. Rows look like the logger's (rpm, whole
    km/h); with accel, also the motion sensor's forward g: (dv/dt + g sin(slope)) / g over each row."""
    ratio = dyno.GEARS[gear]
    m = dyno.MASS_KG
    rho = baro * 1000 / (287.05 * (air_c + 273.15))
    p_wheel = engine_hp * 745.7 * dyno.DRIVETRAIN / dyno.sae_factor(baro, air_c)
    sin = np.sin(np.arctan(grade))
    v = rpm0 / ratio / 3.6
    t, rows, a_row = 0.0, [], 0.0
    for _ in range(int(lead_s / dt)):                         # steady cruise before the pedal goes down
        rows.append((t, v, 20.0, 15.0, sin))
        t += dt
    while v * 3.6 * ratio < rpm1:
        rows.append((t, v, 60.0, 90.0, a_row / dyno.G + sin))
        v0 = v
        for _ in range(20):                                   # fine integration steps
            f = p_wheel / v - 0.5 * rho * dyno.CDA * v * v - dyno.CRR * m * dyno.G - m * dyno.G * sin
            v += f / (m * dyno.rotating(gear)) * dt / 20
        a_row = (v - v0) / dt                                 # the sensor's average over the next row
        t += dt
    rows.append((t, v, 10.0, 5.0, a_row / dyno.G + sin))      # lift
    rng = np.random.default_rng(seed)
    df = pd.DataFrame(rows, columns=["elapsed_s", "v", "pedal_pct", "throttle_pct", "accel_fwd_g"])
    if not accel:
        df = df.drop(columns="accel_fwd_g")
    df["rpm"] = df["v"] * 3.6 * ratio + rng.normal(0, noise, len(df))
    df["speed_kph"] = (df["v"] * 3.6).round()
    df["baro_kpa"], df["ambient_c"] = baro, air_c
    return df.drop(columns="v")


def test_a_simulated_pull_gives_back_its_engine_power():
    df = simulate()
    pulls = dyno.pulls(df)
    assert len(pulls) == 1
    p = pulls[0]
    assert p["gear"] == 3 and p["rpm"][0] <= 2600 and p["rpm"][-1] >= 6200
    assert np.allclose(p["hp"], 200, rtol=0.02)
    for hp, tq, rpm in zip(p["hp"], p["tq"], p["rpm"]):
        assert tq == pytest.approx(hp * 5252 / rpm, rel=0.01)
    assert p["peak_hp"][0] == pytest.approx(200, rel=0.02)


def test_noisy_rpm_still_lands_close():
    p = dyno.pulls(simulate(noise=15.0))[0]
    assert np.median(np.abs(np.array(p["hp"]) / 200 - 1)) < 0.05


def test_spinning_parts_weigh_most_in_low_gears():
    assert dyno.rotating(6) == pytest.approx(1.05, abs=0.01)
    assert dyno.rotating(2) == pytest.approx(1.23, abs=0.01)
    assert dyno.rotating(2) > dyno.rotating(3) > dyno.rotating(4) > dyno.rotating(5) > dyno.rotating(6)


def test_the_weather_correction_is_one_at_standard_conditions():
    assert dyno.sae_factor(99.0, 25.0) == pytest.approx(1.0)
    assert dyno.sae_factor(90.0, 25.0) > 1.0          # thin air: the engine would make more at standard
    assert dyno.sae_factor(99.0, 40.0) > 1.0          # hot air too
    p_hot = dyno.pulls(simulate(baro=95.0, air_c=35.0))[0]
    assert np.allclose(p_hot["hp"], 200, rtol=0.02)   # corrected back to the same engine


def test_short_or_part_throttle_runs_are_not_pulls():
    assert dyno.pulls(simulate(rpm0=3000, rpm1=3800)) == []          # under 1,500 rpm climbed
    part = simulate()
    part["pedal_pct"] = 30.0
    assert dyno.pulls(part) == []


def test_a_shift_splits_the_pull_by_gear():
    second = simulate(gear=2, rpm0=3000, rpm1=6200, lead_s=1.0)
    third = simulate(gear=3, rpm0=4100, rpm1=6200, lead_s=0.0)
    third["elapsed_s"] += second["elapsed_s"].iloc[-2] + 0.13
    df = pd.concat([second.iloc[:-1], third], ignore_index=True)
    assert [p["gear"] for p in dyno.pulls(df)] == [2, 3]


def test_curves_are_plain_json_and_name_their_assumptions():
    import json
    p = dyno.pulls(simulate())[0]
    json.dumps(p, allow_nan=False)
    assert set(p) >= {"gear", "t0", "t1", "rpm", "whp", "hp", "tq", "peak_hp", "peak_tq", "air_c", "baro_kpa", "sae"}
    assert "3,650 lb" in dyno.ASSUMPTIONS and "SAE J1349" in dyno.ASSUMPTIONS


def _real(name):
    import sys
    sys.path.insert(0, str(REPO / "analysis"))
    import carpi_analysis as ca
    return ca.load_drive(REPO / "data" / name)


def test_the_second_pull_looks_like_this_engine():
    """The real Nov 2 pull, 2nd gear from 1,900 to 3,800 rpm: a stock 2.0T is rated 258 lb-ft from
    1,600 to 4,400 rpm. The estimate should land within its stated +-10%."""
    pulls = dyno.pulls(_real("2026-11-02/drive-105203.csv"))
    assert [p["gear"] for p in pulls] == [2]
    p = pulls[0]
    assert p["rpm"][0] <= 2000 and p["rpm"][-1] >= 3600
    assert 258 * 0.9 < p["peak_tq"][0] < 258 * 1.1
    assert min(p["tq"]) > 0


def test_everyday_hard_acceleration_in_d_is_too_short_for_a_curve():
    """Sept 26: hard, but the gearbox upshifts around 3,000 rpm, so no gear spans 1,500 rpm."""
    assert dyno.pulls(_real("2026-09-26/drive-231349.csv")) == []


def test_the_pis_gear_table_is_the_dynos():
    """carpi_poi.py (standard library, on the Pi) names gears in its pull points with the same table."""
    import carpi_poi
    assert carpi_poi.GEARS == dyno.GEARS and carpi_poi.GEAR_TOL == dyno.GEAR_TOL



# ---------- with the motion sensor ----------

def test_without_the_motion_sensor_the_speed_method_stands():
    [p] = dyno.pulls(simulate())
    assert p["method"] == "speed" and "check" not in p


def test_on_the_flat_both_methods_agree():
    [p] = dyno.pulls(simulate(accel=True))
    assert p["method"] == "accel" and p["peak_hp"][0] == pytest.approx(200, rel=0.02)
    assert abs(p["check"]["diff_pct"]) < 2


def test_up_a_5_percent_slope_the_accelerometer_keeps_the_curve_right():
    [p] = dyno.pulls(simulate(grade=0.05, accel=True))
    assert p["method"] == "accel" and p["peak_hp"][0] == pytest.approx(200, rel=0.02)
    assert p["check"]["speed_peak_hp"] < 185 and p["check"]["diff_pct"] < -8    # the hill ate it
    [old] = dyno.pulls(simulate(grade=0.05))
    assert old["method"] == "speed" and old["peak_hp"][0] < 185


def test_a_sensor_that_dropped_out_mid_pull_isnt_used():
    df = simulate(accel=True)
    df.loc[df.index[len(df) // 3: len(df) // 2], "accel_fwd_g"] = np.nan
    [p] = dyno.pulls(df)
    assert p["method"] == "speed"
