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
