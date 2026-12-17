"""carpi_poi.py: the points of interest written after each drive (logs/poi/<drive id>.json)."""
import json
import os
import re
import time
from pathlib import Path

import pytest

import carpi_poi as poi

ROOT = Path(__file__).resolve().parent.parent
DT = 0.13
COLS = ["time", "elapsed_s", "rpm", "speed_kph", "pedal_pct", "throttle_pct", "load_pct", "abs_load_pct",
        "timing_deg", "stft_pct", "ltft_pct", "lambda", "lambda_cmd", "coolant_c", "iat_c", "ambient_c",
        "volts", "boost_act_kpa", "baro_kpa"]
CRUISE = {"rpm": 2000, "pedal_pct": 25, "throttle_pct": 20, "load_pct": 40, "abs_load_pct": 30, "timing_deg": 20,
          "stft_pct": 0, "ltft_pct": 2, "lambda": 1.0, "lambda_cmd": 1.0, "coolant_c": 90, "iat_c": 25,
          "ambient_c": 15, "volts": 14.2, "boost_act_kpa": 100, "baro_kpa": 98}
IDLE = dict(CRUISE, rpm=800, speed_kph=0, pedal_pct=14.5, throttle_pct=3, abs_load_pct=18)


def csv_text(rows, cols=COLS, dt=DT):
    out = [",".join(cols)]
    for i, r in enumerate(rows):
        r = {"time": "2026-12-16T10:15:00", "elapsed_s": round(i * dt, 3), **r}
        out.append(",".join("" if r.get(c) is None else str(r[c]) for c in cols))
    return "\n".join(out) + "\n"


def kinds(doc, kind):
    return [p for p in doc["points"] if p["kind"] == kind]


def launch(accel_kph_s=96.56 / 10, seconds=18.0, idle_s=3.0, **extra):
    """Idle, then a steady acceleration from a stop; speed read as whole km/h, like the car's."""
    rows = [dict(IDLE) for _ in range(int(idle_s / DT))]
    for k in range(int(seconds / DT)):
        v = accel_kph_s * k * DT
        rows.append(dict(CRUISE, speed_kph=round(v), rpm=1500 + 30 * v, pedal_pct=60, throttle_pct=95, **extra))
    return rows


# ---------- acceleration runs ----------

def test_a_launch_gives_0_to_30_and_0_to_60_and_the_rolling_runs():
    doc = poi.analyze_text(csv_text(launch()))
    runs = {(p["v"]["from_mph"], p["v"]["to_mph"]): p for p in kinds(doc, "accel")}
    assert runs[(0, 60)]["v"]["s"] == pytest.approx(10.0, abs=0.15)
    assert runs[(0, 30)]["v"]["s"] == pytest.approx(5.0, abs=0.15)
    assert runs[(30, 50)]["v"]["s"] == pytest.approx(3.33, abs=0.15)
    assert runs[(50, 70)]["v"]["s"] == pytest.approx(3.33, abs=0.15)
    r = runs[(0, 60)]
    assert r["v"]["full_throttle"] is True and r["text"] == f"0–60 mph in {r['v']['s']:.1f} s, full throttle"
    assert runs[(0, 60)]["t0"] == pytest.approx(3.0, abs=0.2)


def test_quarter_and_eighth_mile_from_a_stop():
    doc = poi.analyze_text(csv_text(launch(seconds=19)))
    d = {p["v"]["miles"]: p for p in kinds(doc, "distance")}
    a = 96.56 / 10 / 3.6                                            # m/s^2
    for miles in (0.125, 0.25):
        t = (2 * miles * 1609.344 / a) ** 0.5
        assert d[miles]["v"]["s"] == pytest.approx(t, abs=0.2)
        assert d[miles]["v"]["trap_mph"] == pytest.approx(a * t * 3.6 / 1.609344, abs=1.5)


def test_distances_need_full_throttle():
    rows = [dict(r, pedal_pct=30, throttle_pct=40) for r in launch(seconds=19)]
    doc = poi.analyze_text(csv_text(rows))
    assert kinds(doc, "distance") == [] and kinds(doc, "accel")      # the runs stay, marked part throttle
    assert all(p["v"]["full_throttle"] is False for p in kinds(doc, "accel"))


def test_lifting_ends_a_run():
    rows = launch(seconds=4)                                        # to about 38 km/h
    rows += [dict(CRUISE, speed_kph=30) for _ in range(20)]         # dropped 8 km/h
    rows += [dict(CRUISE, speed_kph=round(30 + 9.656 * k * DT)) for k in range(80)]
    runs = {(p["v"]["from_mph"], p["v"]["to_mph"]) for p in kinds(poi.analyze_text(csv_text(rows)), "accel")}
    assert (0, 30) not in runs and (0, 60) not in runs


def test_only_each_runs_best_is_kept():
    slow = launch(accel_kph_s=4, seconds=14)
    quick = launch(accel_kph_s=8, seconds=7)
    rows = slow + [dict(IDLE) for _ in range(30)] + quick
    zero30 = [p for p in kinds(poi.analyze_text(csv_text(rows)), "accel") if p["v"]["to_mph"] == 30]
    assert len(zero30) == 1 and zero30[0]["v"]["s"] == pytest.approx(48.28 / 8, abs=0.2)
    assert zero30[0]["v"]["full_throttle"] is True


# ---------- warm-up ----------

def warm_up_rows(minutes=8.0, idle_s=120.0, fast_idle_s=40.0, start_c=20):
    n = int(minutes * 60 / DT) + 200
    rows = []
    for k in range(n):
        t = k * DT
        c = min(95, start_c + (80 - start_c) * t / (minutes * 60))
        if t < idle_s:
            rows.append(dict(IDLE, coolant_c=round(c, 1), rpm=1200 if t < fast_idle_s else 800))
        else:
            rows.append(dict(CRUISE, coolant_c=round(c, 1), speed_kph=50))
    return rows


def test_a_cold_start_records_its_warm_up_and_the_idling_in_it():
    [w] = kinds(poi.analyze_text(csv_text(warm_up_rows())), "warmup")
    assert w["v"]["reached"] is True and w["v"]["minutes"] == pytest.approx(8.0, abs=0.1)
    assert w["v"]["idle_min"] == pytest.approx(2.0, abs=0.05) and w["v"]["fast_idle_s"] == pytest.approx(40, abs=1)
    assert w["v"]["start_c"] == 20 and w["text"] == "Warm-up: 8.0 min to 80 °C, 2.0 min of it idling"


def test_a_short_cold_drive_says_it_never_warmed_up():
    rows = warm_up_rows(minutes=20)[: int(6 * 60 / DT)]
    [w] = kinds(poi.analyze_text(csv_text(rows)), "warmup")
    assert w["v"]["reached"] is False and w["text"].startswith("Didn't reach 80 °C in 6.0 min")


def test_a_warm_start_has_no_warm_up():
    assert kinds(poi.analyze_text(csv_text([dict(IDLE) for _ in range(100)])), "warmup") == []


# ---------- pulls ----------

def pull_rows(gear_ratio=73.5, rpm0=2600, rpm1=6300, seconds=4.0, peak_psi=19.0):
    rows = [dict(CRUISE, speed_kph=round(rpm0 / gear_ratio)) for _ in range(20)]
    n = int(seconds / DT)
    for k in range(n):
        f = k / (n - 1)
        rpm = rpm0 + (rpm1 - rpm0) * f
        psi = peak_psi * min(1.0, f / 0.3)                     # full boost 30 % into the pull
        rows.append(dict(CRUISE, rpm=round(rpm), speed_kph=round(rpm / gear_ratio), pedal_pct=60, throttle_pct=95,
                         boost_act_kpa=round(98 + psi * 6.895, 1), timing_deg=5, iat_c=40))
    rows += [dict(CRUISE, speed_kph=round(rpm1 / gear_ratio)) for _ in range(20)]
    return rows


def test_a_full_throttle_pull_to_redline():
    [p] = kinds(poi.analyze_text(csv_text(pull_rows())), "pull")
    v = p["v"]
    assert v["redline"] is True and v["gears"] == [2] and v["rpm_max"] == 6300
    assert v["peak_psi"] == pytest.approx(19.0, abs=0.1) and v["spool_s"] == pytest.approx(0.27 * 4, abs=0.3)
    assert v["min_timing"] == 5 and v["max_iat_c"] == 40
    assert p["text"].startswith("Redline pull in 2nd: 2,600→6,300 rpm")


def test_a_pull_without_speed_or_boost_readings_still_reads_cleanly():
    cols = [c for c in COLS if c not in ("speed_kph", "boost_act_kpa")]
    [p] = kinds(poi.analyze_text(csv_text(pull_rows(), cols)), "pull")
    assert p["text"] == "Redline pull: 2,600→6,300 rpm" and p["v"]["mph_start"] is None and p["v"]["gears"] == []


def test_a_shorter_pull_is_not_a_redline():
    [p] = kinds(poi.analyze_text(csv_text(pull_rows(gear_ratio=46.1, rpm1=4500))), "pull")
    assert p["v"]["redline"] is False and p["v"]["gears"] == [3] and p["text"].startswith("Full-throttle pull in 3rd")


# ---------- braking, battery, facts ----------

def brake_rows(rate_kph_s):
    rows = [dict(CRUISE, speed_kph=100) for _ in range(20)]
    v = 100.0
    while v > 20:
        v -= rate_kph_s * DT
        rows.append(dict(CRUISE, speed_kph=round(max(v, 20))))
    return rows + [dict(CRUISE, speed_kph=20) for _ in range(20)]


def test_hard_braking_is_8_mph_a_second_or_more():
    doc = poi.analyze_text(csv_text(brake_rows(16)))           # 9.9 mph/s
    [b] = kinds(doc, "hard_brake")
    assert b["v"]["from_mph"] == pytest.approx(62, abs=2) and b["v"]["to_mph"] == pytest.approx(12, abs=2)
    assert b["v"]["peak_g"] == pytest.approx(16 / 3.6 / 9.80665, abs=0.05)
    assert doc["trip"]["hard_brakes"] == 1
    assert kinds(poi.analyze_text(csv_text(brake_rows(10))), "hard_brake") == []     # 6.2 mph/s


def test_the_battery_before_and_during_the_crank():
    rows = [dict(IDLE, rpm=0, volts=12.5) for _ in range(20)] + [dict(IDLE, rpm=0, volts=9.4)]
    rows += [dict(IDLE, rpm=250, volts=10.1), dict(IDLE, rpm=900, volts=13.9)] + [dict(IDLE) for _ in range(30)]
    [b] = kinds(poi.analyze_text(csv_text(rows)), "battery")
    assert b["v"] == {"rest_v": 12.5, "crank_v": 9.4} and b["level"] == "warn"
    assert b["text"] == "Battery at start: 12.5 V, 9.4 V while cranking"


def test_no_battery_point_when_logging_began_after_the_start():
    assert kinds(poi.analyze_text(csv_text([dict(IDLE) for _ in range(50)])), "battery") == []


def test_top_speed_and_peak_boost():
    doc = poi.analyze_text(csv_text(pull_rows()))
    [top] = kinds(doc, "top_speed")
    [boost] = kinds(doc, "peak_boost")
    assert top["v"]["mph"] == pytest.approx(86 / 1.609344, abs=0.6)
    assert boost["v"]["psi"] == pytest.approx(19.0, abs=0.1) and boost["v"]["rpm"] > 3000


# ---------- the trip ----------

def test_trip_time_distance_stops_and_efficiency():
    rows = [dict(IDLE) for _ in range(int(60 / DT))]                       # 1 min idle
    rows += [dict(CRUISE, speed_kph=60) for _ in range(int(120 / DT))]     # 2 min at 60 km/h
    rows += [dict(IDLE) for _ in range(int(30 / DT))]                      # a stop
    rows += [dict(CRUISE, speed_kph=60) for _ in range(int(60 / DT))]
    t = poi.analyze_text(csv_text(rows))["trip"]
    assert t["distance_km"] == pytest.approx(3.0, abs=0.1) and t["stops"] == 1
    assert t["moving_s"] == pytest.approx(180, abs=2) and t["idle_s"] == pytest.approx(90, abs=2)
    assert t["efficiency_pct"] == pytest.approx(66.7, abs=1) and t["avg_moving_kph"] == pytest.approx(60, abs=1)
    assert t["top_speed_kph"] == 60 and t["ambient_c"] == 15


def test_fuel_is_estimated_from_absolute_load():
    rows = [dict(CRUISE, speed_kph=100, abs_load_pct=25) for _ in range(int(600 / DT))]
    t = poi.analyze_text(csv_text(rows))["trip"]
    grams = 0.25 * 1.184 * 1.984 * 2000 / 120 / 14.7 * (len(rows) - 1) * DT
    assert t["fuel_l"] == pytest.approx(grams / 745, rel=0.01)


def test_no_fuel_while_the_engine_cuts_it_coasting():
    rows = [dict(CRUISE, speed_kph=100, abs_load_pct=25, **{"lambda": 1.99}) for _ in range(200)]
    assert poi.analyze_text(csv_text(rows))["trip"]["fuel_l"] == 0
    no_load = [c for c in COLS if c != "abs_load_pct"]
    assert poi.analyze_text(csv_text([dict(CRUISE, speed_kph=50)] * 50, no_load))["trip"]["fuel_l"] is None


# ---------- warnings and the drive's .json ----------

def test_the_analyzers_warnings_carry_over():
    rows = [dict(IDLE) for _ in range(int(200 / DT))]                      # over 3 minutes at idle
    [w] = kinds(poi.analyze_text(csv_text(rows)), "long_idle")
    assert w["text"].startswith("Idle longer than 3 min: 3.3 min")


def test_codes_misfires_and_power_come_from_the_drives_json():
    meta = {"car": {"mil": True, "codes": ["P0171"], "pending": ["P2187"],
                    "misfires": {"this_cycle": [0, 0, 4, 0], "avg_10": [0, 0, 1, 0]}},
            "pi": {"power_flags": ["under-voltage"], "under_voltage_first_s": 312.0}}
    doc = poi.analyze_text(csv_text([dict(IDLE)] * 20), meta)
    [c], [m], [p] = kinds(doc, "codes"), kinds(doc, "misfires"), kinds(doc, "power")
    assert c["level"] == "crit" and c["text"] == "Check-engine light on: P0171 stored, P2187 pending"
    assert m["text"] == "Misfires this drive: cyl 3 ×4" and m["v"]["this_cycle"] == [0, 0, 4, 0]
    assert p["t0"] == 312.0 and p["level"] == "warn"


# ---------- real drives ----------

def test_the_second_pull_drive():
    doc = poi.analyze(ROOT / "data" / "2026-11-02" / "drive-105203.csv", {}, "2026-11-02/drive-105203")
    runs = {(p["v"]["from_mph"], p["v"]["to_mph"]): p["v"]["s"] for p in kinds(doc, "accel")}
    assert 15 < runs[(0, 60)] < 30
    pulls = kinds(doc, "pull")
    assert pulls and max(p["v"]["peak_psi"] for p in pulls) == pytest.approx(18.9, abs=0.3)
    assert doc["trip"]["distance_km"] == pytest.approx(31.5 * 1.609344, rel=0.03)
    assert 15 < doc["trip"]["distance_km"] / doc["trip"]["fuel_l"] * 2.352 < 45     # mpg, an estimate


def test_the_cold_start_drive():
    doc = poi.analyze(ROOT / "data" / "2026-09-26" / "drive-223818.csv", {}, "2026-09-26/drive-223818")
    [w] = kinds(doc, "warmup")
    assert w["v"]["reached"] is True and 3 < w["v"]["minutes"] < 20


def test_output_is_strict_json_with_seconds_never_a_time_of_day():
    doc = poi.analyze(ROOT / "data" / "2026-11-02" / "drive-105203.csv", {}, "2026-11-02/drive-105203")
    text = json.dumps(doc, allow_nan=False, ensure_ascii=False)
    assert not re.search(r"(?<!\d)\d{1,2}:\d{2}(?!\d)", text)
    assert set(doc) == {"version", "drive", "trip", "points"} and set(doc["trip"]) == set(poi.TRIP_KEYS)
    assert {p["kind"] for p in doc["points"]} <= set(poi.KINDS)
    assert all(set(p) == {"kind", "level", "t0", "t1", "text", "v"} for p in doc["points"])


# ---------- files ----------

def make_logs(tmp_path, ids=("2026-12-16/drive-101500", "2026-12-15/drive-080000"), age_s=60):
    logs = tmp_path / "logs"
    for i in ids:
        p = logs / f"{i}.csv"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(csv_text([dict(IDLE)] * 20), encoding="utf-8")
        p.with_suffix(".json").write_text("{}", encoding="utf-8")
        old = time.time() - age_s
        os.utime(p, (old, old))
        os.utime(p.with_suffix(".json"), (old, old))
    return logs


def test_pending_writes_newest_first_then_nothing_is_left(tmp_path):
    logs = make_logs(tmp_path)
    assert poi.pending(logs) == ["2026-12-16/drive-101500", "2026-12-15/drive-080000"]
    poi.write(logs, "2026-12-16/drive-101500")
    out = logs / "poi" / "2026-12-16" / "drive-101500.json"
    doc = json.loads(out.read_text(encoding="utf-8"))
    assert doc["version"] == poi.VERSION and doc["drive"] == "2026-12-16/drive-101500"
    assert poi.read(logs, "2026-12-16/drive-101500") == doc
    assert poi.pending(logs) == ["2026-12-15/drive-080000"]
    assert not list(logs.rglob("*.tmp"))


def test_a_changed_json_or_an_older_version_is_redone(tmp_path):
    logs = make_logs(tmp_path, ids=("2026-12-16/drive-101500",))
    poi.write(logs, "2026-12-16/drive-101500")
    assert poi.pending(logs) == []
    later = time.time() + 5
    os.utime(logs / "2026-12-16" / "drive-101500.json", (later, later))        # say, a tag set on the phone
    assert poi.pending(logs) == ["2026-12-16/drive-101500"]
    poi.write(logs, "2026-12-16/drive-101500")
    p = logs / "poi" / "2026-12-16" / "drive-101500.json"
    p.write_text(json.dumps({"version": poi.VERSION - 1, "drive": "x", "error": "old"}), encoding="utf-8")
    os.utime(p, (later + 5, later + 5))
    assert poi.pending(logs) == ["2026-12-16/drive-101500"]


def test_the_drive_being_recorded_and_fresh_files_wait(tmp_path):
    logs = make_logs(tmp_path)
    assert poi.pending(logs, skip="2026-12-16/drive-101500") == ["2026-12-15/drive-080000"]
    fresh = make_logs(tmp_path / "b", ids=("2026-12-16/drive-120000",), age_s=2)
    assert poi.pending(fresh) == []
    assert poi.pending(fresh, settle_s=0) == ["2026-12-16/drive-120000"]


def test_a_file_that_isnt_a_drive_gets_an_error_record_not_retries(tmp_path):
    logs = make_logs(tmp_path, ids=("2026-12-16/drive-101500",))
    (logs / "2026-12-16" / "drive-101500.csv").write_text("hello\nworld\n", encoding="utf-8")
    os.utime(logs / "2026-12-16" / "drive-101500.csv", (time.time() - 60,) * 2)
    poi.write(logs, "2026-12-16/drive-101500")
    doc = poi.read(logs, "2026-12-16/drive-101500")
    assert set(doc) == {"version", "drive", "error"} and poi.pending(logs) == []


def test_only_drive_ids_are_accepted(tmp_path):
    for bad in ("../etc/passwd", "poi/2026-12-16/drive-101500", "2026-12-16/drive-1015"):
        with pytest.raises(ValueError):
            poi.write(tmp_path, bad)


# ---------- the phone's reply ----------

def test_the_phone_reply_puts_warnings_first_and_stays_under_4_kb():
    doc = {"version": 1, "drive": "2026-12-16/drive-101500", "trip": {k: 123456.7 for k in poi.TRIP_KEYS},
           "points": [{"kind": "pull", "level": "info", "t0": 1000.0 + i, "t1": 1004.0 + i,
                       "text": "Full-throttle pull in 2nd: 2,600→6,300 rpm, 15→53 mph, 19.0 psi" + "x" * 60,
                       "v": {"gears": [2], "rpm_max": 6300, "peak_psi": 19.0}} for i in range(150)]
                     + [{"kind": "lean_boost", "level": "crit", "t0": 5.0, "t1": 6.0, "text": "Lean under boost",
                         "v": {}}]}
    out = poi.compact(doc, "2026-12-16/drive-101500")
    assert len(json.dumps({"poi": out}, separators=(",", ":"), ensure_ascii=False).encode()) < 4000
    assert out["state"] == "ready" and out["points"][0]["kind"] == "lean_boost"
    assert out["points_total"] == 151 and len(out["points"]) < 151
    assert "v" not in out["points"][1]                                     # the phone gets text and times
    assert poi.compact({"version": 1, "drive": "x", "error": "boom"}, "x") == {"id": "x", "state": "error",
                                                                                "error": "boom"}


def test_the_cli_backfills_a_folder(tmp_path, capsys):
    logs = make_logs(tmp_path)
    assert poi.main(["--logs", str(logs)]) == 0
    assert poi.pending(logs) == [] and "2 drive(s)" in capsys.readouterr().out
    assert poi.main(["--logs", str(logs), "--force", "2026-12-15/drive-080000"]) == 0


# ---------- GPS and motion sensor (version 2, checked against the car's speed in 3) ----------

SCOLS = COLS + ["gps_speed_kph", "gps_alt_m", "gps_sats", "gps_hdop", "accel_fwd_g", "accel_side_g", "accel_up_g"]
A = 96.56 / 10                                                     # km/h a second: 0-60 mph in 10.0 s
G_KPH_S = 9.80665 * 3.6                                            # 1 g in km/h a second


def gps_launch(seconds=12.0, idle_s=3.0, sats=9, hdop=0.8, gap=None, a=A, stuck=None, lag_s=0.0):
    """Idle, then a launch: the car's speedometer reads 3 % high (in whole km/h), the GPS reads true,
    lag_s behind; over stuck=(t0, t1) the GPS speed holds still while the car keeps going."""
    rows = [dict(IDLE, gps_speed_kph=0.0, gps_sats=sats, gps_hdop=hdop, gps_alt_m=300) for _ in range(int(idle_s / DT))]
    for k in range(int(seconds / DT)):
        v = a * k * DT
        t_gps = min(k * DT, stuck[0]) if stuck and k * DT < stuck[1] else k * DT
        r = dict(CRUISE, speed_kph=round(v * 1.03), rpm=1500 + 30 * v, pedal_pct=60, throttle_pct=95,
                 gps_speed_kph=round(max(0.0, a * (t_gps - lag_s)), 2), gps_sats=sats, gps_hdop=hdop, gps_alt_m=300)
        if gap and gap[0] <= k * DT < gap[1]:
            r.update(gps_speed_kph=None, gps_sats=None, gps_hdop=None, gps_alt_m=None)
        rows.append(r)
    return rows


def test_the_version_is_3():
    assert poi.VERSION == 3 and "g_peak" in poi.KINDS
    assert {"climb_m", "alt_min_m", "alt_max_m", "speedo_error_pct", "gps_fix_pct"} <= set(poi.TRIP_KEYS)


def test_runs_are_timed_by_gps_speed_with_a_good_fix():
    doc = poi.analyze_text(csv_text(gps_launch(), SCOLS))
    runs = {(p["v"]["from_mph"], p["v"]["to_mph"]): p for p in kinds(doc, "accel")}
    r = runs[(0, 60)]
    assert r["v"]["source"] == "gps" and r["v"]["s"] == pytest.approx(10.0, abs=0.1)   # the true time
    assert r["text"].endswith("(GPS)")
    assert runs[(30, 50)]["v"]["source"] == "gps"


def test_the_cars_speed_times_them_without_a_good_fix():
    for rows in (gps_launch(sats=4), gps_launch(hdop=3.5), gps_launch(gap=(6.0, 7.0))):
        doc = poi.analyze_text(csv_text(rows, SCOLS))
        r = {(p["v"]["from_mph"], p["v"]["to_mph"]): p for p in kinds(doc, "accel")}[(0, 60)]
        assert r["v"]["source"] == "obd" and r["v"]["s"] == pytest.approx(10.0 / 1.03, abs=0.15)
        assert not r["text"].endswith("(GPS)")


def test_without_gps_runs_say_they_came_from_the_car():
    doc = poi.analyze_text(csv_text(launch()))
    assert {p["v"]["source"] for p in kinds(doc, "accel")} == {"obd"}


def runs_of(doc):
    return {(p["v"]["from_mph"], p["v"]["to_mph"]): p for p in kinds(doc, "accel")}


def test_gps_speed_that_falls_behind_the_cars_doesnt_time_the_run():
    """Dec 16: the GPS's speed held still for seconds while the car pulled hard, then caught up, and
    "30-50 mph in 1.9 s (GPS)" was really 4.3 s. The car's speed times such a run."""
    runs = runs_of(poi.analyze_text(csv_text(gps_launch(stuck=(4.0, 6.0)), SCOLS)))
    r = runs[(30, 50)]
    assert r["v"]["source"] == "obd" and r["v"]["s"] == pytest.approx(20 * 1.609344 / (A * 1.03), abs=0.15)
    assert runs[(0, 60)]["v"]["source"] == "obd"
    assert runs[(50, 70)]["v"]["source"] == "gps"            # after it caught up, the GPS still times runs


def test_gps_a_steady_second_behind_still_times_runs():
    r = runs_of(poi.analyze_text(csv_text(gps_launch(lag_s=1.0), SCOLS)))[(0, 60)]
    assert r["v"]["source"] == "gps" and r["v"]["s"] == pytest.approx(10.0, abs=0.1)


def test_a_slower_gps_run_elsewhere_doesnt_replace_the_cars_best():
    rows = gps_launch(stuck=(4.0, 6.0))
    v = rows[-1]["speed_kph"]
    while v > 0:                                             # slow down to a stop, then a gentle launch
        v = max(0, v - 10 * DT)
        rows.append(dict(CRUISE, speed_kph=round(v), gps_speed_kph=round(v / 1.03, 2), gps_sats=9, gps_hdop=0.8,
                         gps_alt_m=300))
    rows += gps_launch(seconds=24.0, a=A / 2)
    r = runs_of(poi.analyze_text(csv_text(rows, SCOLS)))[(30, 50)]
    assert r["v"]["source"] == "obd" and r["v"]["s"] == pytest.approx(20 * 1.609344 / (A * 1.03), abs=0.15)


LAUNCH_G = 0.42


def g_drive(brake_g=0.62):
    """Cruise at 50 km/h with a firm launch, a hard left turn, a pothole and a hard stop."""
    rows = [dict(CRUISE, speed_kph=50, accel_fwd_g=0.0, accel_side_g=0.0, accel_up_g=0.0) for _ in range(40)]
    rows += [dict(CRUISE, speed_kph=round(50 + LAUNCH_G * G_KPH_S * k * DT), accel_fwd_g=LAUNCH_G, accel_side_g=0.0,
                  accel_up_g=0.0) for k in range(23)]
    top = rows[-1]["speed_kph"]
    rows += [dict(CRUISE, speed_kph=top, accel_fwd_g=0.0, accel_side_g=0.55, accel_up_g=0.0) for _ in range(10)]
    rows += [dict(CRUISE, speed_kph=top, accel_fwd_g=0.0, accel_side_g=0.0, accel_up_g=0.85)]
    rows += [dict(CRUISE, speed_kph=top, accel_fwd_g=0.0, accel_side_g=0.0, accel_up_g=0.0) for _ in range(10)]
    rate = brake_g * G_KPH_S                                 # km/h a second
    rows += [dict(CRUISE, speed_kph=max(0, round(top - rate * k * DT)), accel_fwd_g=-brake_g, accel_side_g=0.0,
                  accel_up_g=0.0) for k in range(int(top / rate / DT) + 1)]
    rows += [dict(IDLE, accel_fwd_g=0.0, accel_side_g=0.0, accel_up_g=0.0) for _ in range(20)]
    return rows


def test_the_hardest_g_of_each_kind():
    doc = poi.analyze_text(csv_text(g_drive(), SCOLS))
    g = {p["v"]["what"]: p for p in kinds(doc, "g_peak")}
    assert set(g) == {"braking", "launch", "cornering", "bump"}
    assert g["braking"]["v"]["g"] == pytest.approx(0.62, abs=0.01) and "braking" in g["braking"]["text"]
    assert g["launch"]["v"]["g"] == pytest.approx(LAUNCH_G, abs=0.01)
    assert g["cornering"]["v"]["g"] == pytest.approx(0.55, abs=0.01) and "left" in g["cornering"]["text"]
    assert g["bump"]["v"]["g"] == pytest.approx(0.85, abs=0.01)
    assert g["cornering"]["v"]["mph"] == pytest.approx(92 / 1.609344, abs=1)


def test_hard_braking_comes_from_the_motion_sensor_when_its_there():
    doc = poi.analyze_text(csv_text(g_drive(), SCOLS))
    [b] = kinds(doc, "hard_brake")
    assert b["v"]["source"] == "imu" and b["v"]["peak_g"] == pytest.approx(0.62, abs=0.01)
    assert b["v"]["from_mph"] == pytest.approx(57, abs=2) and doc["trip"]["hard_brakes"] == 1


def imu_rows(n, kph, fwd=0.0, side=0.0, up=0.0):
    return [dict(CRUISE, speed_kph=kph, accel_fwd_g=fwd, accel_side_g=side, accel_up_g=up) for _ in range(n)]


def test_a_knock_the_cars_speed_doesnt_show_isnt_hard_braking():
    rows = imu_rows(40, 60) + imu_rows(15, 60, fwd=-0.45) + imu_rows(40, 60)    # steady 60 km/h throughout
    doc = poi.analyze_text(csv_text(rows, SCOLS))
    assert kinds(doc, "hard_brake") == [] and doc["trip"]["hard_brakes"] == 0
    assert "braking" not in {p["v"]["what"] for p in kinds(doc, "g_peak")}


def test_a_sensor_knocked_off_true_counts_only_once_it_reads_right_again():
    """Dec 16: the sensor tipped on its mount and read 0.26 g of braking too much for ten minutes,
    so gentle stops looked hard, until it re-learned its mounting at a stop."""
    bias = -0.26
    rows = imu_rows(150, 50, fwd=bias)
    v = 50.0
    while v > 0:                                             # a gentle stop: 0.23 g, read as 0.49 g
        v = max(0.0, v - 8 * DT)
        rows.append(dict(CRUISE, speed_kph=round(v), accel_fwd_g=round(-8 / G_KPH_S + bias, 3), accel_side_g=0.0,
                         accel_up_g=0.0))
    rows += [dict(IDLE, accel_fwd_g=bias, accel_side_g=0.0, accel_up_g=0.0) for _ in range(60)]
    rows += [dict(IDLE, accel_fwd_g=0.0, accel_side_g=0.0, accel_up_g=0.0) for _ in range(40)]   # re-learned
    for k in range(40):                                      # then a real 0.3 g launch, read right
        rows.append(dict(CRUISE, speed_kph=round(0.3 * G_KPH_S * k * DT), accel_fwd_g=0.3, accel_side_g=0.0,
                         accel_up_g=0.0))
    doc = poi.analyze_text(csv_text(rows, SCOLS))
    assert kinds(doc, "hard_brake") == [] and doc["trip"]["hard_brakes"] == 0
    g = {p["v"]["what"]: p["v"]["g"] for p in kinds(doc, "g_peak")}
    assert "braking" not in g and g["launch"] == pytest.approx(0.3, abs=0.02)


def test_a_jolt_isnt_the_hardest_acceleration_or_a_bump():
    """Dec 16: the sensor swung on its cable in a turn: 0.95 g "forward" and 0.7 g "up" for 1.5 s."""
    rows = imu_rows(40, 30)
    for k in range(46):                                      # a gentle 0.2 g pull for 6 s
        jolt = 15 <= k < 27
        rows.append(dict(CRUISE, speed_kph=round(30 + 0.2 * G_KPH_S * k * DT), accel_fwd_g=0.95 if jolt else 0.2,
                         accel_side_g=-0.4 if jolt else 0.0, accel_up_g=-0.7 if jolt else 0.0))
    rows += imu_rows(40, rows[-1]["speed_kph"])
    g = {p["v"]["what"]: p["v"]["g"] for p in kinds(poi.analyze_text(csv_text(rows, SCOLS)), "g_peak")}
    assert g["launch"] == pytest.approx(0.2, abs=0.02)
    assert "bump" not in g and "cornering" not in g


def test_firm_but_not_hard_braking_isnt_hard_by_the_motion_sensor():
    doc = poi.analyze_text(csv_text(g_drive(brake_g=0.30), SCOLS))
    assert kinds(doc, "hard_brake") == [] and doc["trip"]["hard_brakes"] == 0


def test_climb_altitude_speedometer_error_and_fix_share():
    rows = []
    for k in range(400):                                           # 52 s at a true 60 km/h
        alt = 300 + min(k, 200) * 0.25 - max(0, k - 200) * 0.15   # up 50 m, then down 30 m
        rows.append(dict(CRUISE, speed_kph=62, gps_speed_kph=60.0, gps_sats=10, gps_hdop=0.7, gps_alt_m=round(alt, 1)))
    trip = poi.analyze_text(csv_text(rows, SCOLS))["trip"]
    assert trip["climb_m"] == pytest.approx(50, abs=3)
    assert (trip["alt_min_m"], trip["alt_max_m"]) == (300.0, 350.0)
    assert trip["speedo_error_pct"] == pytest.approx(3.3, abs=0.1)
    assert trip["gps_fix_pct"] == 100.0


def test_a_drive_without_sensors_leaves_their_trip_values_empty():
    doc = poi.analyze_text(csv_text(launch()))
    assert kinds(doc, "g_peak") == []
    assert all(doc["trip"][k] is None for k in ("climb_m", "alt_min_m", "alt_max_m", "speedo_error_pct", "gps_fix_pct"))
