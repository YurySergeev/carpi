"""carpi_drives.py: the drive list, saved drives and the drive being recorded, for the phone
page's Analysis tab. Standard library only."""
import json
import os
import shutil
import sys
import time
from pathlib import Path

import pytest

import carpi_drives as cd

ROOT = Path(__file__).resolve().parent.parent
SAMPLE = ROOT / "data" / "drive-2026-09-25_203526.csv"
HEADER = "time,elapsed_s,rpm,speed_kph,coolant_c,lambda_cmd,stft_pct,ltft_pct,load_pct\n"


def row(i, rpm=800):
    return f"2026-11-03T07:00:00,{i * 0.13:.3f},{rpm},0,90,1.0,1,7,20\n"


def save(logs, drive_id, rows=20, meta=None):
    path = logs / f"{drive_id}.csv"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(HEADER + "".join(row(i) for i in range(rows)))
    if meta is not None:
        (logs / f"{drive_id}.json").write_text(json.dumps(meta))
    return path


def test_drive_path_reads_drive_files_inside_logs_only(tmp_path):
    logs = tmp_path / "logs"
    save(logs, "2026-10-06/drive-171502")
    save(logs, "drive-2026-09-25_203526")
    (tmp_path / "secret.csv").write_text("x")
    assert cd.drive_path(logs, "2026-10-06/drive-171502").name == "drive-171502.csv"
    assert cd.drive_path(logs, "drive-2026-09-25_203526").is_file()
    for bad in ("../secret", "2026-10-06/../../secret", "/etc/passwd", "2026-10-06/drive-171502.csv",
                "2026-10-06/drive-999999", "", None, 7):
        with pytest.raises(ValueError, match="no such drive"):
            cd.drive_path(logs, bad)


@pytest.mark.skipif(os.name == "nt", reason="symlinks need extra rights on Windows")
def test_a_symlink_out_of_logs_is_refused(tmp_path):
    logs = tmp_path / "logs"
    (logs / "2026-10-06").mkdir(parents=True)
    (tmp_path / "x.csv").write_text("x")
    (logs / "2026-10-06" / "drive-171502.csv").symlink_to(tmp_path / "x.csv")
    with pytest.raises(ValueError):
        cd.drive_path(logs, "2026-10-06/drive-171502")


def test_drive_names_match_the_upload_safety_check():
    sys.path.insert(0, str(ROOT / "deploy"))
    import check_drives
    for name in ("2026-10-06/drive-171502", "2026-10-06/drive-171502-2", "drive-2026-09-25_203526",
                 "2026-10-06/drive-17150", "drive-2026-09-25_203526-2", "2026-10-06/x"):
        ours = cd.drive_key(name) is not None
        theirs = bool(check_drives.DRIVE.fullmatch(f"{name}.csv") or check_drives.LEGACY.fullmatch(f"{name}.csv"))
        assert ours == theirs, name


def test_the_list_is_newest_first_a_page_at_a_time(tmp_path):
    logs = tmp_path / "logs"
    ids = [f"2026-10-{d:02d}/drive-0{h}0000" for d in range(1, 11) for h in (7, 8)]     # 20 drives
    for drive_id in ids + ["drive-2026-09-25_203526"]:
        save(logs, drive_id, rows=3)
    newest = sorted(ids, reverse=True)
    first = cd.list_drives(logs)
    assert [d["id"] for d in first["drives"]] == newest[:cd.PAGE] and first["more"]
    rest = cd.list_drives(logs, before=first["drives"][-1]["id"])
    assert [d["id"] for d in rest["drives"]] == newest[cd.PAGE:] + ["drive-2026-09-25_203526"]
    assert not rest["more"]
    with pytest.raises(ValueError, match="before"):
        cd.list_drives(logs, before="../x")


def test_list_entries_come_from_each_drives_json(tmp_path):
    logs = tmp_path / "logs"
    save(logs, "2026-10-06/drive-171502", meta={
        "tag": "post-pcv", "rows": 20, "duration_s": 2.5, "preset": {"id": "default", "name": "Full (default)"},
        "complete": False, "publish": False})
    save(logs, "2026-10-06/drive-181502")                                   # no .json yet
    r = cd.list_drives(logs, current="2026-10-06/drive-181502")
    a, b = r["drives"]
    assert r["current"] == "2026-10-06/drive-181502"
    assert b == {"id": "2026-10-06/drive-171502", "day": "2026-10-06", "time": "17:15", "duration_s": 2.5,
                 "rows": 20, "tag": "post-pcv", "preset": "Full (default)", "complete": False, "private": True,
                 "power": None, "uv_s": None, "ready_s": None,       # recorded before the power record
                 "mil": None, "codes": None, "misfires": None}        # ... and before the car record
    assert a["tag"] is None and a["complete"] and not a["private"] and a["time"] == "18:15"


@pytest.mark.parametrize("pi, power", [
    ({"power_flags": [], "under_voltage_first_s": None, "logger_up_s": 11.8}, 0),
    ({"power_flags": ["under-voltage"], "under_voltage_first_s": 12.5, "logger_up_s": 11.8}, 1),
    ({"power_flags": ["under-voltage", "clock capped", "throttled", "soft temperature limit"],
      "under_voltage_first_s": 0.0, "logger_up_s": 11.8}, 15),
    ({"power_flags": None, "under_voltage_first_s": None, "logger_up_s": None}, None),    # couldn't be read
    ({"power_flags": ["something new"], "logger_up_s": 11.8}, 0),                         # unknown flag ignored
])
def test_list_entries_carry_the_power_record(tmp_path, pi, power):
    logs = tmp_path / "logs"
    save(logs, "2026-12-16/drive-080000", meta={"rows": 20, "pi": pi})
    [entry] = cd.list_drives(logs)["drives"]
    assert entry["power"] == power
    assert entry["uv_s"] == pi.get("under_voltage_first_s")
    assert entry["ready_s"] == pi.get("logger_up_s")


def test_list_entries_carry_the_cars_health(tmp_path):
    logs = tmp_path / "logs"
    save(logs, "2026-12-16/drive-080000", meta={"car": {
        "mil": True, "dtc_count": 2, "ready": {"evap": False}, "km_since_cleared": 12,
        "misfires": {"this_cycle": [0, 0, 4, 0], "avg_10": [0, 0, 1, 0]}}})
    save(logs, "2026-12-16/drive-090000", meta={"car": {"mil": False, "dtc_count": 0, "misfires": None}})
    a, b = cd.list_drives(logs)["drives"]
    assert (a["mil"], a["codes"], a["misfires"]) == (False, 0, None)
    assert (b["mil"], b["codes"], b["misfires"]) == (True, 2, [0, 0, 4, 0])


@pytest.mark.parametrize("car", ["broken", {"mil": "yes", "dtc_count": "2", "misfires": {"this_cycle": "x"}}])
def test_a_garbled_car_record_is_ignored(tmp_path, car):
    logs = tmp_path / "logs"
    save(logs, "2026-12-16/drive-080000", meta={"car": car})
    [entry] = cd.list_drives(logs)["drives"]
    assert (entry["mil"], entry["codes"], entry["misfires"]) == (None, None, None)


def test_a_garbled_power_record_is_ignored(tmp_path):
    logs = tmp_path / "logs"
    save(logs, "2026-12-16/drive-080000", meta={"pi": "broken"})
    [entry] = cd.list_drives(logs)["drives"]
    assert (entry["power"], entry["uv_s"], entry["ready_s"]) == (None, None, None)


def logging_now(status, drive_id):
    status.write_text(json.dumps({"state": "logging", "drive": f"{drive_id}.csv", "updated": time.time()}))


@pytest.fixture
def pi(tmp_path):
    logs, status = tmp_path / "logs", tmp_path / "status.json"
    logs.mkdir()
    return cd.Drives(logs=logs, status_file=status), logs, status


def test_no_drive_yet(pi):
    drives, _, _ = pi
    drives.step()
    assert drives.analysis("live") == {"id": None, "live": True, "recording": False, "state": "none"}
    assert drives.analysis_map("live", "rpm", "load_pct", "trim_total", [], "mean") == {"id": None, "state": "none"}


def test_the_drive_being_recorded_is_followed(pi):
    drives, logs, status = pi
    path = save(logs, "2026-11-03/drive-071502", rows=10)
    logging_now(status, "2026-11-03/drive-071502")
    drives.step()
    a = drives.analysis("live")
    assert (a["id"], a["live"], a["recording"], a["state"], a["rows"]) == ("2026-11-03/drive-071502", True, True, "ready", 10)
    assert a["updated_s"] >= 0 and "rpm" in a["columns"] and a["summary"]["trim_bands"]
    with path.open("a") as f:
        f.write(row(10) + row(11) + "2026-11-03T07:00:00,1.5")          # two rows and half a line
    drives.step()
    assert drives.analysis("live")["rows"] == 12
    assert drives.drives()["current"] == "2026-11-03/drive-071502"


def test_a_new_file_starts_fresh_and_a_stopped_logger_ends_the_drive(pi):
    drives, logs, status = pi
    save(logs, "2026-11-03/drive-071502", rows=10)
    logging_now(status, "2026-11-03/drive-071502")
    drives.step()
    save(logs, "2026-11-03/drive-072000", rows=4)
    logging_now(status, "2026-11-03/drive-072000")
    drives.step()
    a = drives.analysis("live")
    assert a["id"] == "2026-11-03/drive-072000" and a["rows"] == 4
    status.write_text(json.dumps({"state": "ended", "updated": time.time()}))
    drives.step()
    a = drives.analysis("live")
    assert a["id"] == "2026-11-03/drive-072000" and not a["recording"] and "updated_s" not in a
    assert drives.drives()["current"] is None


def test_a_saved_drive_loads_in_the_background(pi):
    drives, logs, _ = pi
    shutil.copy(SAMPLE, logs / SAMPLE.name)
    drive_id = SAMPLE.stem
    assert drives.analysis(drive_id) == {"id": drive_id, "live": False, "recording": False, "state": "loading"}
    drives.step()
    a = drives.analysis(drive_id)
    assert a["state"] == "ready" and not a["live"] and a["rows"] == 9944 and a["events_total"] >= len(a["events"])
    with pytest.raises(ValueError, match="no such drive"):
        drives.analysis("2026-01-01/drive-000000")


def test_maps_build_in_the_background(pi):
    drives, logs, status = pi
    save(logs, "2026-11-03/drive-071502", rows=30)
    logging_now(status, "2026-11-03/drive-071502")
    drives.step()
    args = ("live", "rpm", "load_pct", "trim_total", ["running", "warm", "closed_loop"], "mean")
    assert drives.analysis_map(*args) == {"id": "2026-11-03/drive-071502", "state": "loading"}
    drives.step()
    m = drives.analysis_map(*args)
    assert m["state"] == "ready" and m["cells"] and m["x"]["col"] == "rpm" and m["id"] == "2026-11-03/drive-071502"
    drives.analysis_map("live", "rpm", "load_pct", "oil_c", [], "mean")
    drives.step()
    assert drives.analysis_map("live", "rpm", "load_pct", "oil_c", [], "mean") == {
        "id": "2026-11-03/drive-071502", "state": "error", "error": "oil_c isn't in this drive"}
    for bad, msg in (((7, "load_pct", "x", [], "mean"), "x: a column"),
                     (("rpm", "load_pct", "x", ["fast"], "mean"), "filters"),
                     (("rpm", "load_pct", "x", "warm", "mean"), "filters"),
                     (("rpm", "load_pct", "x", [], "median"), "stat")):
        with pytest.raises(ValueError, match=msg):
            drives.analysis_map("live", *bad)


def test_the_worker_thread_runs_and_stops(pi):
    drives, logs, status = pi
    save(logs, "2026-11-03/drive-071502", rows=10)
    logging_now(status, "2026-11-03/drive-071502")
    drives.start()
    try:
        deadline = time.time() + 5
        while drives.analysis("live")["state"] != "ready" and time.time() < deadline:
            time.sleep(0.05)
        assert drives.analysis("live")["rows"] == 10
    finally:
        drives.stop()


def test_replies_stay_under_4_kb(pi, monkeypatch):
    import carpi_control as cc
    import carpi_presets as cp
    import carpi_stats
    drives, logs, _ = pi
    shutil.copy(SAMPLE, logs / SAMPLE.name)
    for i in range(30):
        save(logs, f"2026-10-{i % 28 + 1:02d}/drive-0{i % 9}1500", rows=3, meta={
            "tag": "a-long-tag-for-size", "rows": 123456, "duration_s": 12345.6,
            "preset": {"name": "Pulls (boost & timing)"},
            "pi": {"logger_up_s": 1234.5, "drive_start_s": 12345.6, "under_voltage_first_s": 12345.6,
                   "power_flags": ["under-voltage", "clock capped", "throttled", "soft temperature limit"],
                   "cpu_temp_max_c": 85.5},
            "car": {"mil": True, "dtc_count": 127, "km_since_cleared": 65535, "warmups_since_cleared": 255,
                    "km_with_mil": 65535, "ready": dict.fromkeys(["misfire", "fuel_system", "components",
                    "catalyst", "heated_catalyst", "evap", "secondary_air", "ac", "o2_sensor", "o2_heater",
                    "egr_vvt"], False), "this_drive": None,
                    "misfires": {"this_cycle": [65535] * 8, "avg_10": [65535] * 8}}})
    longest = {"kind": "pull", "level": "info", "t0": 12345.6, "t1": 12399.9, "ongoing": False,
               "text": "6,500→6,800 rpm, peak 24.9 psi, min timing -12.5°, min λ 0.750 (shifts excluded)"}
    monkeypatch.setattr(carpi_stats.Drive, "events", lambda self: [dict(longest)] * 30)
    ctl = cc.Controller(cp.Store(logs.parent), logs.parent / "status.json", stats=drives)
    asks = [{"cmd": "drives"}, {"cmd": "analysis", "drive": SAMPLE.stem},
            {"cmd": "analysis_map", "drive": SAMPLE.stem, "x": "rpm", "y": "load_pct", "z": "lambda_err",
             "filters": ["running", "no_shift"], "stat": "mean"}]
    for msg in asks:                                                     # ask, let the worker run, ask again
        ctl.handle_line(json.dumps(dict(msg, rid=1)))
    drives.step()
    drives.step()
    for msg in asks:
        out = ctl.handle_line(json.dumps(dict(msg, rid=2)))
        assert json.loads(out)["ok"] and len(out) < 4096, (msg["cmd"], len(out))


# ---------- points of interest (carpi_poi), written by the worker ----------

@pytest.fixture
def pi_now(pi):
    drives, logs, status = pi
    drives._poi_settle_s = 0                     # the files in these tests were just written
    return drives, logs, status


def poi_files(logs):
    return sorted(p.relative_to(logs / "poi").as_posix() for p in (logs / "poi").rglob("*.json")) \
        if (logs / "poi").exists() else []


def test_finished_drives_get_points_of_interest_newest_first(pi_now):
    drives, logs, _ = pi_now
    save(logs, "2026-11-02/drive-080000")
    save(logs, "2026-11-03/drive-071502")
    drives.step()
    assert poi_files(logs) == ["2026-11-03/drive-071502.json"]
    drives.step()
    assert poi_files(logs) == ["2026-11-02/drive-080000.json", "2026-11-03/drive-071502.json"]
    drives.step()                                 # nothing left: the next look is 30 s away
    assert drives._poi_next > time.monotonic() + 20


def test_while_a_drive_is_recorded_only_other_drives_are_done_and_slowly(pi_now):
    """Power dies at ignition-off, so the last drive's points are usually done early in the next one."""
    drives, logs, status = pi_now
    save(logs, "2026-11-01/drive-090000")
    save(logs, "2026-11-02/drive-090000")
    save(logs, "2026-11-03/drive-071502", rows=10)
    logging_now(status, "2026-11-03/drive-071502")
    drives.step()
    assert poi_files(logs) == ["2026-11-02/drive-090000.json"]            # the previous drive first
    drives.step()                                                          # the next one waits 20 s
    assert poi_files(logs) == ["2026-11-02/drive-090000.json"]
    assert drives._poi_next > time.monotonic() + 15
    assert drives.poi("live") == {"id": "2026-11-03/drive-071502", "state": "recording"}
    status.write_text(json.dumps({"state": "ended", "updated": time.time()}))
    drives.step()                                 # the drive ended: its points come right away
    assert "2026-11-03/drive-071502.json" in poi_files(logs)
    assert drives.poi("live")["state"] == "ready"


def test_the_phone_asks_for_a_drives_points(pi_now):
    drives, logs, _ = pi_now
    src = ROOT / "data" / "2026-11-02"
    (logs / "2026-11-02").mkdir(parents=True)
    for f in src.glob("drive-105203.*"):
        shutil.copy(f, logs / "2026-11-02" / f.name)
    save(logs, "2026-11-03/drive-071502")         # newer, so the worker would do it first ...
    assert drives.poi("2026-11-02/drive-105203") == {"id": "2026-11-02/drive-105203", "state": "pending"}
    drives.step()                                 # ... but the drive the phone asked for goes first
    reply = drives.poi("2026-11-02/drive-105203")
    assert reply["state"] == "ready" and reply["trip"]["distance_km"] > 40
    assert any(p["kind"] == "pull" for p in reply["points"]) and reply["points_total"] >= len(reply["points"])
    assert len(json.dumps({"poi": reply}, separators=(",", ":"), ensure_ascii=False).encode()) < 4096
    with pytest.raises(ValueError, match="no such drive"):
        drives.poi("2026-01-01/drive-000000")
    assert cd.Drives(logs=logs, status_file=logs / "none.json").poi("live") == {"id": None, "state": "none"}


def test_drive_names_match_carpi_poi():
    import carpi_poi
    assert carpi_poi.DRIVE_ID.pattern == cd.DRIVE_ID.pattern and carpi_poi.LEGACY_ID.pattern == cd.LEGACY_ID.pattern
