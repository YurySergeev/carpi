"""deploy/publish.py: building from a given folder (the carpi-data checkout), and private drives.
Local only (CI has no pandas). Run from the CarPi folder:  python -m pytest carpi_app/tests -q"""
import json
import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "deploy"))
import publish  # noqa: E402

SAMPLE = ROOT / "data" / "2026-09-26"


@pytest.fixture
def logs(tmp_path, monkeypatch):
    from carpi_app import config
    monkeypatch.setattr(publish, "BUILD", tmp_path / "build" / "site")
    monkeypatch.setattr(config, "CACHE_DIR", tmp_path / "cache")
    day = tmp_path / "drives" / "2026-09-26"
    day.mkdir(parents=True)
    for f in SAMPLE.glob("drive-*"):
        shutil.copy(f, day / f.name)
    return tmp_path / "drives"


def bundle():
    return sorted(p.relative_to(publish.BUILD / "drives").as_posix() for p in (publish.BUILD / "drives").rglob("*"))


def test_builds_from_the_given_folder_only(logs):
    assert publish.build([], [], dirs=[logs]) == 2
    assert bundle() == ["2026-09-26", "2026-09-26/drive-223818.csv", "2026-09-26/drive-223818.json",
                        "2026-09-26/drive-231349.csv", "2026-09-26/drive-231349.json"]


def test_private_drives_are_left_out(logs, capsys):
    meta_path = logs / "2026-09-26" / "drive-231349.json"
    meta = json.loads(meta_path.read_text())
    meta_path.write_text(json.dumps(dict(meta, publish=False)))
    assert publish.build([], [], dirs=[logs]) == 1
    assert "drive-231349.csv" not in " ".join(bundle())
    assert "left out 1 private drive" in capsys.readouterr().out


def test_points_of_interest_travel_with_their_drives(logs):
    poi = logs / "poi" / "2026-09-26"
    poi.mkdir(parents=True)
    for name in ("drive-223818", "drive-231349"):
        (poi / f"{name}.json").write_text(json.dumps({"version": 1, "drive": f"2026-09-26/{name}", "error": "x"}))
    meta_path = logs / "2026-09-26" / "drive-231349.json"
    meta_path.write_text(json.dumps(dict(json.loads(meta_path.read_text()), publish=False)))
    assert publish.build([], [], dirs=[logs]) == 1
    files = bundle()
    assert "poi/2026-09-26/drive-223818.json" in files
    assert not any("231349" in f for f in files)              # a private drive's points stay behind too


def test_gps_tracks_are_never_published(logs):
    track = logs / "gps" / "2026-09-26" / "track-223818.csv"
    track.parent.mkdir(parents=True)
    track.write_text("elapsed_s,lat,lon,alt_m,kph,heading_deg,sats,hdop\n1.0,41.5,-81.5,300,36,90,9,0.8\n")
    assert publish.build([], [], dirs=[logs]) == 2                 # still just the two drives
    files = bundle()
    assert not any("gps" in f or "track" in f for f in files)
    everything = [p for p in publish.BUILD.rglob("*") if p.is_file()]
    assert not any("41.5,-81.5" in p.read_text(errors="ignore") for p in everything if p.suffix in (".csv", ".json"))
