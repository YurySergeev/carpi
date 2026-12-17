"""Tests for fleet(): the viewer's story from every drive."""
import json
import re

import pytest

import carpi_analysis as ca
from test_analysis import _frame


def _drive(folder, name, idle_trim=5.0, idle_rows=50, rpm=800, drive_rows=0, drive_trim=1.0, meta=None):
    """A synthetic drive, 10 rows a second: warm idle (speed 0), then optional driving at
    1,500 rpm and 50 km/h. meta: a dict for the .json sidecar, a string for its raw text, None for none."""
    rows = [[i * 0.1, rpm, 0, idle_trim, 0.0, 90, 1.0, 98, 98] for i in range(idle_rows)]
    rows += [[(idle_rows + i) * 0.1, 1500, 50, drive_trim, 0.0, 90, 1.0, 98, 98] for i in range(drive_rows)]
    path = folder / name
    path.parent.mkdir(parents=True, exist_ok=True)
    _frame(rows).to_csv(path, index=False)
    if meta is not None:
        path.with_suffix(".json").write_text(meta if isinstance(meta, str) else json.dumps(meta), encoding="utf-8")
    return path


def test_pooled_bands_are_weighted_by_time_in_band(tmp_path):
    a = _drive(tmp_path, "2026-10-01/drive-100000.csv", idle_trim=10.0, idle_rows=101)   # 10 s at +10%
    b = _drive(tmp_path, "2026-10-02/drive-100000.csv", idle_trim=4.0, idle_rows=31)     # 3 s at +4%
    idle = ca.fleet([a, b])["groups"][0]["bands"][0]
    assert idle["label"] == "Idle, under 1,000"
    assert idle["seconds"] == pytest.approx(13.0)
    assert idle["total_pct"] == pytest.approx(112 / 13, abs=0.01)     # not the plain mean, 7.0


def test_band_without_data_in_any_drive_is_none(tmp_path):
    top = ca.fleet([_drive(tmp_path, "2026-10-01/drive-100000.csv")])["groups"][0]["bands"][3]
    assert top == {"label": "2,500 and up", "seconds": 0.0, "total_pct": None}


def test_drives_are_grouped_by_tag(tmp_path):
    paths = [
        _drive(tmp_path, "2026-10-01/drive-100000.csv", meta={"start": "2026-10-01T10:00:00", "tag": "baseline"}),
        _drive(tmp_path, "2026-10-02/drive-100000.csv", meta={"start": "2026-10-02T10:00:00"}),
        _drive(tmp_path, "2026-12-20/drive-100000.csv", idle_trim=1.0,
               meta={"start": "2026-12-20T10:00:00", "tag": "post-pcv"}),
    ]
    story = ca.fleet(paths)
    assert [(g["label"], g["drives"]) for g in story["groups"]] == [("Before PCV repair", 2), ("After PCV repair", 1)]
    assert [p[2] for p in story["points"]] == [0, 0, 1]
    assert story["groups"][1]["bands"][0]["total_pct"] == pytest.approx(1.0)


def test_drives_that_cannot_be_analyzed_are_skipped_and_counted(tmp_path):
    good = _drive(tmp_path, "2026-10-01/drive-100000.csv")
    short = _drive(tmp_path, "2026-10-01/drive-110000.csv", idle_rows=5)        # under 10 rows
    no_cols = tmp_path / "2026-10-01" / "drive-120000.csv"                      # a preset without the viewer's columns
    no_cols.write_text("time,elapsed_s,rpm\nt,0.0,800\n", encoding="utf-8")
    undated = _drive(tmp_path, "misc/drive-x.csv")                              # no sidecar, no date in its path
    totals = ca.fleet([good, short, no_cols, undated])["totals"]
    assert (totals["drives"], totals["skipped"]) == (1, 3)


def test_totals_add_up(tmp_path):
    a = _drive(tmp_path, "2026-10-01/drive-100000.csv", drive_rows=3600)        # 6 min at 50 km/h = 5 km
    b = _drive(tmp_path, "2026-10-05/drive-100000.csv")
    t = ca.fleet([a, b])["totals"]
    assert t["drives"] == 2
    assert t["samples"] == 50 + 3600 + 50
    assert t["miles"] == pytest.approx(5 * ca.KPH_TO_MPH, abs=0.1)
    assert t["hours"] == pytest.approx(0.1)
    assert t["latest"] == "2026-10-05"


def test_points_are_dated_sorted_and_never_carry_a_time(tmp_path):
    late = _drive(tmp_path, "2026-10-20/drive-090000.csv", idle_trim=6.0, meta={"start": "2026-10-20T09:00:00"})
    # the clock was fixed mid-drive: the corrected start wins over the start and the folder
    early = _drive(tmp_path, "2026-11-04/drive-090000.csv", idle_trim=8.0, idle_rows=601,
                   meta={"start": "2026-11-04T09:00:00", "start_corrected": "2026-10-01T18:30:00"})
    story = ca.fleet([late, early])
    assert story["points"] == [["2026-10-01", 8.0, 0, 1], ["2026-10-20", 6.0, 0, 0]]
    assert not re.search(r"\d{1,2}:\d{2}", json.dumps(story))


@pytest.mark.parametrize("name, meta, day", [
    ("2026-11-04/drive-210710.csv", None, "2026-11-04"),           # day folder, no sidecar
    ("drive-2026-09-25_203526.csv", None, "2026-09-25"),           # older file name, no sidecar
    ("2026-11-04/drive-210710.csv", "", "2026-11-04"),             # empty sidecar (a power cut)
    ("2026-11-04/drive-210710.csv", "[1, 2]", "2026-11-04"),       # sidecar that isn't an object
    ("2026-11-04/drive-210710.csv", {"start": "garbage"}, "2026-11-04"),
])
def test_date_falls_back_to_the_file_name(tmp_path, name, meta, day):
    assert ca.fleet([_drive(tmp_path, name, meta=meta)])["points"][0][0] == day


def test_checks_are_tallied_across_drives(tmp_path):
    ok = _drive(tmp_path, "2026-10-01/drive-100000.csv")                 # 800 rpm warm idle
    high = _drive(tmp_path, "2026-10-02/drive-100000.csv", rpm=980)      # idles too fast
    checks = {c["name"]: c for c in ca.fleet([ok, high])["checks"]}
    assert checks["RPM decoding"] == {"name": "RPM decoding", "reference": "Warm idle around 800 rpm",
                                      "passed": 1, "failed": 1, "not_run": 0}
    assert checks["Charging"]["not_run"] == 2                            # no voltage logged
    assert len(checks) == 7


def test_story_is_strict_json(tmp_path):
    json.dumps(ca.fleet([_drive(tmp_path, "2026-10-01/drive-100000.csv")]), allow_nan=False)


def test_no_drives_gives_an_empty_story():
    story = ca.fleet([])
    assert story["totals"] == {"drives": 0, "skipped": 0, "miles": 0.0, "hours": 0.0, "samples": 0, "latest": None}
    assert story["points"] == [] and [g["drives"] for g in story["groups"]] == [0, 0]


# ---------- health over time ----------

def _healthy(folder, day, volts=14.2, misfires=None, ambient=None):
    """A drive with 2 minutes of warm idle and charging voltage; misfires: this-cycle counts for the .json;
    ambient: its outside temperature (°C)."""
    path = _drive(folder, f"{day}/drive-100000.csv", idle_rows=1200,
                  meta={"start": f"{day}T10:00:00", **({"car": {"misfires": {"this_cycle": misfires}}}
                                                         if misfires is not None else {})})
    df = __import__("pandas").read_csv(path)
    df["volts"] = volts
    if ambient is not None:
        df["ambient_c"] = ambient
    df.to_csv(path, index=False)
    return path


def test_health_has_one_point_per_drive_by_date_and_never_a_time(tmp_path):
    paths = [_healthy(tmp_path, f"2026-10-{d:02d}", volts=14.0 + d / 100) for d in (3, 1, 2)]
    health = {h["key"]: h for h in ca.fleet(paths)["health"]}
    assert list(health) == ["charge_v"]                      # nothing else measurable in these drives
    h = health["charge_v"]
    assert h["label"] == "Charging voltage" and h["unit"] == "V"
    assert h["points"] == [["2026-10-01", 14.01, 0, None], ["2026-10-02", 14.02, 0, None],
                           ["2026-10-03", 14.03, 0, None]]                # [day, value, group, outside °C]
    assert h["flag"] is None and h["verdict"] == "not enough drives yet"
    assert not re.search(r"\d{1,2}:\d{2}", json.dumps(health))


def test_health_judges_the_latest_drives_against_the_earlier_ones(tmp_path):
    paths = [_healthy(tmp_path, f"2026-10-{d:02d}", volts=14.2 if d <= 10 else 13.2) for d in range(1, 16)]
    h = ca.fleet(paths)["health"][0]
    assert (h["normal"], h["recent"], h["flag"]) == (14.2, 13.2, "lower")
    assert h["verdict"] == "lower than normal: 13.2 V (normal 14.2 V)"
    assert h["band"][0] < 14.2 < h["band"][1]


def test_health_judges_weather_measures_at_the_latest_drives_temperature(tmp_path):
    paths = [_healthy(tmp_path, f"2026-10-{d:02d}", ambient=15 if d <= 12 else -3) for d in range(1, 18)]
    h = {h["key"]: h for h in ca.fleet(paths)["health"]}["charge_v"]
    assert (h["points"][0][3], h["points"][-1][3]) == (15.0, -3.0)
    assert h["flag"] is None and h["verdict"] == "not enough drives near -3 °C yet: 0 of 10"


def test_misfires_join_once_five_drives_have_them(tmp_path):
    four = [_healthy(tmp_path, f"2026-10-{d:02d}", misfires=[0, 0, d, 0]) for d in range(1, 5)]
    assert "misfires" not in {h["key"] for h in ca.fleet(four)["health"]}
    five = four + [_healthy(tmp_path, "2026-10-05", misfires=[1, 0, 0, 0])]
    h = {h["key"]: h for h in ca.fleet(five)["health"]}["misfires"]
    assert [p[1] for p in h["points"]] == [1, 2, 3, 4, 1]


def test_idle_trim_stays_in_the_finding_not_in_health(tmp_path):
    keys = {h["key"] for h in ca.fleet([_healthy(tmp_path, "2026-10-01")])["health"]}
    assert "idle_trim" not in keys


def test_days_count_drives_and_miles_per_date(tmp_path):
    paths = [
        _drive(tmp_path, "2026-10-01/drive-100000.csv", drive_rows=720),     # 72 s at 50 km/h = 1 km
        _drive(tmp_path, "2026-10-01/drive-110000.csv", drive_rows=1440),    # 2 km
        _drive(tmp_path, "2026-10-03/drive-100000.csv"),                     # idle only
        _drive(tmp_path, "2026-10-02/drive-100000.csv", idle_rows=5),        # skipped: too short
    ]
    story = ca.fleet(paths)
    days = story["days"]
    assert [d[0] for d in days] == ["2026-10-01", "2026-10-03"]              # sorted; the skipped day is absent
    assert [d[1] for d in days] == [2, 1]
    assert days[0][2] == pytest.approx(3 * ca.KPH_TO_MPH, abs=0.1) and days[1][2] == 0
    assert sum(d[1] for d in days) == story["totals"]["drives"]
    assert sum(d[2] for d in days) == pytest.approx(story["totals"]["miles"], abs=0.1)
    assert all(re.fullmatch(r"\d{4}-\d{2}-\d{2}", d[0]) for d in days)


def test_no_drives_gives_no_days():
    assert ca.fleet([])["days"] == []
