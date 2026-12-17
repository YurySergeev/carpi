"""deploy/check_drives.py: the safety check carpi-data's workflow runs before publishing anything."""
import json
import os
import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "deploy"))
import check_drives as cd  # noqa: E402

SAMPLE = ROOT / "data" / "2026-09-26"


@pytest.fixture
def tree(tmp_path):
    """A clean carpi-data checkout: the repo's own files and two real drives."""
    day = tmp_path / "2026-09-26"
    day.mkdir()
    for f in SAMPLE.glob("drive-*"):
        shutil.copy(f, day / f.name)
    (tmp_path / "README.md").write_text("carpi-data\n")
    (tmp_path / ".gitignore").write_text("*.tmp\n")
    (tmp_path / ".github" / "workflows").mkdir(parents=True)
    (tmp_path / ".github" / "workflows" / "publish.yml").write_text("name: x\n")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "HEAD").write_text("anything goes in .git\n")
    return tmp_path


def _meta(tree, **changes):
    path = tree / "2026-09-26" / "drive-231349.json"
    meta = json.loads(path.read_text())
    meta.update(changes)
    path.write_text(json.dumps(meta))
    return path


def _only_problem(tree, fragment):
    found = cd.problems(tree)
    assert len(found) == 1 and fragment in found[0], found
    return found[0]


def test_clean_tree_passes(tree):
    assert cd.problems(tree) == []
    assert cd.main([str(tree)]) == 0


def test_legacy_flat_names_pass(tree):
    shutil.copy(SAMPLE / "drive-223818.csv", tree / "drive-2026-09-25_223818.csv")
    shutil.copy(SAMPLE / "drive-223818.json", tree / "drive-2026-09-25_223818.json")
    shutil.copy(SAMPLE / "drive-223818.csv", tree / "2026-09-26" / "drive-223818-2.csv")
    assert cd.problems(tree) == []


def test_power_cut_tail_passes(tree):
    path = tree / "2026-09-26" / "drive-223818.csv"
    with open(path, "ab") as f:
        f.write(b"2026-09-25T22:59:01.120,1243.0,0,81")        # a line cut off mid-write
        f.write(b"\x00" * 4096)                                 # and the block it was in
    assert cd.problems(tree) == []


def test_new_metadata_keys_pass(tree):
    _meta(tree, start_corrected="2026-09-26T18:13:49", utc_offset="-04:00", publish=False)
    assert cd.problems(tree) == []


def test_several_values_per_request_and_drive_parts_pass(tree):
    _meta(tree, per_request=6, batch_fallback_s=None, ended_by="part_full")
    assert cd.problems(tree) == []
    _meta(tree, per_request=1, batch_fallback_s=412.3, follows="2026-09-26/drive-223818.csv")
    assert cd.problems(tree) == []


def test_drive_files_up_to_45_mb_pass():
    assert cd.MAX_CSV == 45_000_000                         # 40 MB parts (carpi_logger.PART_MB) and room


PI = {"logger_up_s": 11.8, "drive_start_s": 34.0, "power_flags": ["under-voltage", "throttled"],
      "under_voltage_first_s": 12.5, "cpu_temp_max_c": 61.2}


def test_the_pis_power_record_passes(tree):
    _meta(tree, pi=PI)
    assert cd.problems(tree) == []
    _meta(tree, pi=dict.fromkeys(PI))                         # nothing could be read: all null
    assert cd.problems(tree) == []


@pytest.mark.parametrize("pi", [
    "ok", dict(PI, html="<b>"), dict(PI, logger_up_s="11.8"), dict(PI, cpu_temp_max_c=float("inf")),
    dict(PI, power_flags=["<script>"]), dict(PI, power_flags="under-voltage"),
])
def test_a_bad_power_record_fails(tree, pi):
    path = tree / "2026-09-26" / "drive-231349.json"
    meta = json.loads(path.read_text())
    meta["pi"] = pi
    path.write_text(json.dumps(meta, allow_nan=True))
    _only_problem(tree, "'pi'")


CAR = {"mil": False, "dtc_count": 0,
       "ready": {"misfire": True, "catalyst": True, "evap": False, "o2_sensor": True},
       "this_drive": {"catalyst": False, "evap": False},
       "km_since_cleared": 1834, "warmups_since_cleared": 41, "km_with_mil": 0,
       "misfires": {"this_cycle": [0, 0, 3, 0], "avg_10": [0, 0, 1, 0]},
       "codes": ["P0171"], "pending": ["P2187", "U0100", "C0035", "B1A00"]}


def test_the_cars_health_record_passes(tree):
    _meta(tree, car=CAR)
    assert cd.problems(tree) == []
    _meta(tree, car=dict.fromkeys(CAR))                       # a car that answered none of it
    assert cd.problems(tree) == []
    _meta(tree, car=dict(CAR, misfires={"this_cycle": [None, 2, None, 0], "avg_10": [0, 0, 0, 0]}))
    assert cd.problems(tree) == []


@pytest.mark.parametrize("car", [
    "ok", dict(CAR, html="<b>"), dict(CAR, mil="no"), dict(CAR, dtc_count="0"), dict(CAR, dtc_count=-1),
    dict(CAR, km_since_cleared=1.5), dict(CAR, ready={"<script>": True}), dict(CAR, ready={"evap": "yes"}),
    dict(CAR, misfires={"this_cycle": [0] * 9}), dict(CAR, misfires={"other": [0]}),
    dict(CAR, codes="P0171"), dict(CAR, codes=["P4171"]), dict(CAR, codes=["p0171"]), dict(CAR, codes=["<b>"]),
    dict(CAR, pending=["P0171"] * 33), dict(CAR, pending=[171]),
])
def test_a_bad_car_record_fails(tree, car):
    _meta(tree, car=car)
    _only_problem(tree, "'car'")


def test_monitor_names_match_the_logger():
    sys.path.insert(0, str(ROOT))
    import carpi_logger
    assert cd.CAR_MONITORS == set(carpi_logger.MONITORS_B + carpi_logger.MONITORS_CD)


def test_purge_and_fuel_system_columns_pass(tree):
    path = tree / "2026-09-26" / "drive-231349.csv"
    path.write_text("time,elapsed_s,rpm,purge_pct,fuel_status\n2026-09-26T23:13:49.000,0.0,800,12.5,2\n")
    assert cd.problems(tree) == []


def test_power_flag_names_match_the_pi(tree):
    sys.path.insert(0, str(ROOT))
    import carpi_system
    assert cd.PI_FLAGS == set(carpi_system.THROTTLE_BITS.values())


@pytest.mark.parametrize("name", ["evil.html", "2026-09-26/notes.txt", "2026-09-26/drive-231349.csv.tmp",
                                  ".github/workflows/other.yml", "data/drive-231349.csv"])
def test_unexpected_paths_fail(tree, name):
    path = tree / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("hello")
    _only_problem(tree, name)


def test_unknown_column_fails(tree):
    path = tree / "2026-09-26" / "drive-223818.csv"
    text = path.read_text()
    path.write_text(text.replace("time,elapsed_s", "time,script_src", 1))
    _only_problem(tree, "unknown column 'script_src'")


@pytest.mark.parametrize("bad", ["<b>hi</b>", "nan", "inf", "12abc"])
def test_text_in_a_number_column_fails(tree, bad):
    path = tree / "2026-09-26" / "drive-223818.csv"
    lines = path.read_text().splitlines(keepends=True)
    cells = lines[5].split(",")
    cells[3] = bad                                              # rpm
    lines[5] = ",".join(cells)
    path.write_text("".join(lines))
    _only_problem(tree, "line 6")


def test_odd_time_value_fails(tree):
    path = tree / "2026-09-26" / "drive-223818.csv"
    lines = path.read_text().splitlines(keepends=True)
    lines[3] = '<script>alert(1)</script>' + lines[3][lines[3].index(","):]
    path.write_text("".join(lines))
    _only_problem(tree, "line 4")


def test_oversized_csv_fails(tree, monkeypatch):
    monkeypatch.setattr(cd, "MAX_CSV", 1000)
    found = cd.problems(tree)
    assert len(found) == 2 and all("too big" in p for p in found)


@pytest.mark.parametrize("meta, fragment", [
    ([1, 2], "not a JSON object"),
    ({"start": "2026-09-26T18:13:49", "html": "<b>"}, "unknown key 'html'"),
    ({"start": "x" * 1000}, "'start'"),
    ({"start": "2026-09-26T18:13:49", "publish": "no"}, "'publish'"),
    ({"start": "2026-09-26T18:13:49", "utc_offset": "EST"}, "'utc_offset'"),
    ({"start": "2026-09-26T18:13:49", "rows": "many"}, "'rows'"),
    ({"start": "2026-09-26T18:13:49", "weights": {"0C": "<b>"}}, "'weights'"),
    ({"start": "2026-09-26T18:13:49", "supported_pids": ["0C"] * 300}, "'supported_pids'"),
    ({"start": "2026-09-26T18:13:49", "per_request": "six"}, "'per_request'"),
    ({"start": "2026-09-26T18:13:49", "per_request": 7}, "'per_request'"),
    ({"start": "2026-09-26T18:13:49", "batch_fallback_s": "soon"}, "'batch_fallback_s'"),
])
def test_bad_metadata_fails(tree, meta, fragment):
    (tree / "2026-09-26" / "drive-231349.json").write_text(json.dumps(meta))
    _only_problem(tree, fragment)


def test_unparseable_json_fails(tree):
    (tree / "2026-09-26" / "drive-231349.json").write_text("{not json")
    _only_problem(tree, "drive-231349.json")


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="no symlinks")
def test_symlinks_fail(tree):
    link = tree / "2026-09-26" / "drive-000001.csv"
    try:
        os.symlink(tree / "README.md", link)
    except OSError:
        pytest.skip("can't create symlinks here")
    _only_problem(tree, "symlink")


def test_main_reports_and_fails(tree, capsys):
    (tree / "evil.html").write_text("<script>")
    assert cd.main([str(tree)]) == 1
    assert "evil.html" in capsys.readouterr().out


# ---------- points of interest (poi/, carpi_poi.py) ----------

def _poi(tree):
    """Real points-of-interest files for the tree's drives, as the Pi writes them."""
    import carpi_poi
    for drive in ("2026-09-26/drive-223818", "2026-09-26/drive-231349"):
        old = 1_700_000_000
        os.utime(tree / f"{drive}.csv", (old, old))
        carpi_poi.write(tree, drive)
    return tree / "poi" / "2026-09-26" / "drive-231349.json"


def test_points_of_interest_pass(tree):
    path = _poi(tree)
    assert json.loads(path.read_text(encoding="utf-8"))["points"]
    assert cd.problems(tree) == []


def test_an_error_record_passes(tree):
    path = _poi(tree)
    path.write_text(json.dumps({"version": 1, "drive": "2026-09-26/drive-231349", "error": "ValueError: no rows"}))
    assert cd.problems(tree) == []


def _bad_point(**change):
    p = {"kind": "pull", "level": "info", "t0": 1.0, "t1": 2.0, "text": "Full-throttle pull", "v": {"rpm_max": 6000}}
    p.update(change)
    return p


@pytest.mark.parametrize("change, fragment", [
    ({"points": [_bad_point(kind="exploit")]}, "bad point 0"),
    ({"points": [_bad_point(level="fatal")]}, "bad point 0"),
    ({"points": [_bad_point(text="x" * 300)]}, "bad point 0"),
    ({"points": [_bad_point(v={"nested": {"a": 1}})]}, "bad point 0"),
    ({"points": [_bad_point(t0="12:30")]}, "bad point 0"),
    ({"points": [dict(_bad_point(), extra=1)]}, "bad point 0"),
    ({"points": "lots"}, "bad points"),
    ({"trip": {"secret": 1}}, "bad trip"),
    ({"trip": {"fuel_l": "a lot"}}, "bad trip"),
    ({"drive": "2026-09-26/drive-223818"}, "names another drive"),
    ({"version": True}, "bad version"),
    ({"html": "<script>"}, "unexpected keys"),
])
def test_bad_points_of_interest_fail(tree, change, fragment):
    path = _poi(tree)
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc.update(change)
    path.write_text(json.dumps(doc))
    assert cd.problems(tree) == [f"poi/2026-09-26/drive-231349.json: {fragment}"]


@pytest.mark.parametrize("name", ["poi/notes.json", "poi/2026-09-26/drive-231349.csv", "poi/x/../drive-1.json",
                                  "poi/2026-09-26/drive-231349.json.tmp", "poi/poi/2026-09-26/drive-231349.json"])
def test_other_files_in_poi_fail(tree, name):
    (tree / name).parent.mkdir(parents=True, exist_ok=True)
    (tree / name).write_text("{}")
    assert any(p.startswith(name.replace("x/../", "")) or "unexpected file" in p for p in cd.problems(tree))


def test_poi_names_match_carpi_poi():
    import carpi_poi
    assert cd.POI_KINDS == set(carpi_poi.KINDS)
    assert cd.POI_TRIP == set(carpi_poi.TRIP_KEYS)
    assert cd.POI_LEVELS == set(carpi_poi.LEVELS)


# ---------- GPS and motion sensor ----------

TRACK = "elapsed_s,lat,lon,alt_m,kph,heading_deg,sats,hdop\n1.0,41.5,-81.5,300.0,36.0,90.0,9,0.8\n2.0,41.50011,-81.5,300.1,,,9,0.8\n"


def _track(tree, text=TRACK, name="gps/2026-09-26/track-223818.csv"):
    path = tree / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def test_sensor_columns_and_records_pass(tree):
    import carpi_sensors
    path = tree / "2026-09-26" / "drive-223818.csv"
    lines = path.read_text().splitlines()
    path.write_text("\n".join([lines[0] + "," + ",".join(carpi_sensors.COLUMNS)]
                              + [l + "," + ",".join(["0.1"] * len(carpi_sensors.COLUMNS)) for l in lines[1:]]) + "\n")
    _meta(tree, clock="gps", gps={"first_fix_s": 31.2, "fix_pct": 97.5, "sats_max": 11, "hdop_median": 0.9},
          imu={"aligned": True, "aligned_at_s": 120.4, "up": [0.01, -0.02, 0.99], "forward": [0.7, 0.7, 0.0],
               "source": "this drive"})
    _track(tree)
    assert cd.problems(tree) == []


def test_a_drive_that_never_got_a_fix_or_alignment_passes(tree):
    _meta(tree, clock="none", gps={"first_fix_s": None, "fix_pct": 0.0, "sats_max": None, "hdop_median": None},
          imu={"aligned": False, "aligned_at_s": None, "up": None, "forward": None, "source": None})
    assert cd.problems(tree) == []


@pytest.mark.parametrize("column", ["lat", "lon", "gps_lat", "Longitude", "location"])
def test_a_position_in_a_drive_fails(tree, column):
    path = tree / "2026-09-26" / "drive-223818.csv"
    text = path.read_text()
    path.write_text(text.replace("time,elapsed_s", f"time,{column}", 1))
    _only_problem(tree, "a position")


@pytest.mark.parametrize("meta, fragment", [
    ({"clock": "sundial"}, "clock"),
    ({"gps": {"fix_pct": 90, "lat": 41.5}}, "gps"),
    ({"gps": {"fix_pct": "lots"}}, "gps"),
    ({"imu": {"aligned": True, "up": [1, 2]}}, "imu"),
    ({"imu": {"aligned": "yes"}}, "imu"),
    ({"imu": {"source": "the internet"}}, "imu"),
])
def test_bad_sensor_records_fail(tree, meta, fragment):
    _meta(tree, **meta)
    _only_problem(tree, fragment)


@pytest.mark.parametrize("text, fragment", [
    (TRACK.replace("hdop", "hdop,note"), "columns"),
    (TRACK.replace("elapsed_s,lat", "elapsed_s,latitude"), "columns"),
    (TRACK.replace("41.5,-81.5", "91.5,-81.5", 1), "out of range"),
    (TRACK.replace("-81.5,300.0", "-181.5,300.0", 1), "out of range"),
    (TRACK.replace("36.0", "<b>", 1), "isn't a number"),
    ("", "empty"),
])
def test_a_bad_track_fails(tree, text, fragment):
    _track(tree, text)
    _only_problem(tree, fragment)


@pytest.mark.parametrize("name", ["gps/2026-09-26/drive-223818.csv", "gps/track-223818.csv",
                                  "2026-09-26/track-223818.csv", "gps/2026-09-26/track-223818.json",
                                  "poi/gps/2026-09-26/track-223818.csv"])
def test_a_track_anywhere_else_fails(tree, name):
    _track(tree, name=name)
    assert cd.problems(tree), name


def test_a_position_key_in_a_point_of_interest_fails(tree):
    path = tree / "poi" / "2026-09-26" / "drive-231349.json"
    path.parent.mkdir(parents=True)
    point = {"kind": "top_speed", "level": "info", "t0": 1, "t1": 2, "text": "x", "v": {"mph": 76, "lat": 41.5}}
    path.write_text(json.dumps({"version": 1, "drive": "2026-09-26/drive-231349", "trip": {}, "points": [point]}))
    _only_problem(tree, "bad point 0")


def test_the_check_knows_every_sensor_column():
    import carpi_sensors
    assert set(carpi_sensors.COLUMNS) <= cd.COLUMNS and cd.TRACK_COLUMNS == carpi_sensors.TRACK_COLUMNS
    assert not any(carpi_sensors.is_position(c) for c in cd.COLUMNS)
