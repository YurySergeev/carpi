"""carpi_app/health.py: one health number per drive, and drift from the car's own normal."""
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from carpi_app import health

REPO = Path(__file__).resolve().parents[2]


def drive(n=900, step=1.0, rpm=800.0, speed=0.0, coolant=90.0, lam_cmd=1.0, stft=1.0, ltft=2.0, volts=14.2, **cols):
    df = pd.DataFrame({"elapsed_s": np.arange(n) * step, "rpm": rpm, "speed_kph": speed, "coolant_c": coolant,
                       "lambda_cmd": lam_cmd, "stft_pct": stft, "ltft_pct": ltft, "volts": volts})
    for k, v in cols.items():
        df[k] = v
    return df


# ---------- per-drive metrics ----------

def test_cold_start_warm_up_time():
    df = drive(coolant=np.linspace(20, 95, 900))                     # 80 °C at t = 720 s
    df.loc[:9, "rpm"] = 0                                             # engine starts at t = 10 s
    assert health.drive_metrics(df)["warmup_min"] == pytest.approx((720 - 10) / 60, abs=0.05)


@pytest.mark.parametrize("coolant", [np.linspace(70, 95, 900), np.linspace(20, 70, 900)])
def test_no_warm_up_time_for_a_warm_start_or_one_that_never_warms(coolant):
    assert health.drive_metrics(drive(coolant=coolant))["warmup_min"] is None


def test_charging_needs_a_minute_of_running():
    assert health.drive_metrics(drive(n=100))["charge_v"] == pytest.approx(14.2)
    assert health.drive_metrics(drive(n=30))["charge_v"] is None
    assert health.drive_metrics(drive(n=100, rpm=0))["charge_v"] is None


def test_idle_trim_needs_half_a_minute_of_warm_closed_loop_idle():
    assert health.drive_metrics(drive(n=60))["idle_trim"] == pytest.approx(3.0)
    assert health.drive_metrics(drive(n=20))["idle_trim"] is None
    assert health.drive_metrics(drive(n=60, coolant=60))["idle_trim"] is None
    assert health.drive_metrics(drive(n=60, rpm=1500))["idle_trim"] is None


def test_idle_trim_is_the_public_viewers_definition():
    sys.path.insert(0, str(REPO / "analysis"))
    import carpi_analysis as ca
    df = ca.load_drive(REPO / "data" / "drive-2026-09-25_203526.csv")
    assert health.drive_metrics(df)["idle_trim"] == pytest.approx(ca.summarize(df)["idle_trim_pct"], abs=0.005)


def test_rear_o2_trim_while_warm_and_closed_loop():
    df = drive(n=100, lt_o2s2_trim_pct=1.5)
    assert health.drive_metrics(df)["rear_o2_trim"] == pytest.approx(1.5)
    assert health.drive_metrics(drive(n=100))["rear_o2_trim"] is None          # not logged


def test_misfires_come_from_the_drives_car_record():
    meta = {"car": {"misfires": {"this_cycle": [0, 0, 3, None], "avg_10": [0, 0, 1, 0]}}}
    assert health.drive_metrics(drive(n=10), meta)["misfires"] == 3
    assert health.drive_metrics(drive(n=10), {"car": {"misfires": None}})["misfires"] is None
    assert health.drive_metrics(drive(n=10), {"car": "broken"})["misfires"] is None


def test_metrics_are_plain_json_numbers():
    m = health.drive_metrics(drive(coolant=np.linspace(20, 95, 900), lt_o2s2_trim_pct=0.8))
    assert set(m) == set(health.METRICS)
    assert all(v is None or type(v) in (int, float) for v in m.values())


# ---------- drift ----------

def test_steady_values_are_steady():
    d = health.drift([14.2, 14.25, 14.15, 14.2, 14.3] * 3, "charge_v")
    assert d["flag"] == "steady" and d["normal"] == 14.2 and d["band"][0] < 14.2 < d["band"][1]


def test_the_latest_five_are_judged_by_their_median_not_by_single_drive_scatter():
    before = [14.0, 14.4, 13.8, 14.6, 14.2, 13.9, 14.5, 14.1, 14.3, 14.2]       # scatter of +-0.4 V
    assert health.drift(before + [14.3] * 5, "charge_v")["flag"] == "steady"
    assert health.drift(before + [14.75] * 5, "charge_v")["flag"] == "higher"    # inside the band, still a shift
    assert health.drift(before + [14.75] * 5, "charge_v")["band"][1] > 14.75
    assert health.drift(before + [13.6, 14.8, 14.2, 13.7, 14.9], "charge_v")["flag"] == "steady"


def test_the_band_never_goes_below_zero_for_times_and_counts():
    assert health.drift([3.0, 12.0, 5.0, 9.0, 4.0] * 3, "warmup_min")["band"][0] == 0.0
    assert health.drift([-2.0, 3.0, 1.0, -1.0, 0.5] * 3, "idle_trim")["band"][0] < 0


def test_a_drop_in_the_latest_drives_is_flagged_lower():
    d = health.drift([7.0, 7.4, 6.8, 7.1, 6.9] * 3 + [1.5, 2.0, 1.0, 1.8, 1.2], "idle_trim")
    assert d["flag"] == "lower" and d["recent"] == pytest.approx(1.5)


def test_a_rise_is_flagged_higher():
    assert health.drift([5.0] * 12 + [9.0] * 5, "warmup_min")["flag"] == "higher"


def test_too_few_drives_give_no_verdict():
    assert health.drift([14.2] * 14, "charge_v") == {"normal": None, "band": None, "recent": None, "flag": None}
    assert health.drift([None] * 20, "charge_v")["flag"] is None


def test_tiny_wobbles_never_flag_thanks_to_the_floor():
    assert health.drift([14.2] * 10 + [14.25] * 5, "charge_v")["flag"] == "steady"


def test_verdicts_read_plainly():
    assert health.verdict("charge_v", {"normal": 14.3, "recent": 14.2, "flag": "steady"}) == \
        "steady at 14.2 V (normal 14.3 V)"
    assert health.verdict("idle_trim", {"normal": 7.0, "recent": 1.5, "flag": "lower"}) == \
        "lower than normal: 1.5 % (normal 7.0 %)"
    assert health.verdict("misfires", {"normal": 0, "recent": 3, "flag": "higher"}) == "higher than normal: 3 (normal 0)"
    assert health.verdict("misfires", {"normal": None, "recent": None, "flag": None}) == "not enough drives yet"
