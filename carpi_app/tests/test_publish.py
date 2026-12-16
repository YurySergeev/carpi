"""deploy/publish.py: building from a given folder (the carpi-data checkout), and private drives.
Local only (CI has no pandas). Run from the CarPi folder:  python -m pytest carpi_app/tests -q"""
import json
import math
import shutil
import sys
from datetime import date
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


def test_gps_tracks_are_never_published(logs, monkeypatch):
    monkeypatch.delenv("CARPI_TRACK_KEY", raising=False)
    track = logs / "gps" / "2026-09-26" / "track-223818.csv"
    track.parent.mkdir(parents=True)
    track.write_text("elapsed_s,lat,lon,alt_m,kph,heading_deg,sats,hdop\n1.0,41.5,-81.5,300,36,90,9,0.8\n")
    assert publish.build([], [], dirs=[logs]) == 2                 # still just the two drives
    files = bundle()
    assert not any("gps" in f or "track" in f for f in files)
    everything = [p for p in publish.BUILD.rglob("*") if p.is_file()]
    assert not any("41.5,-81.5" in p.read_text(errors="ignore") for p in everything if p.suffix in (".csv", ".json"))
    assert not (publish.BUILD / "tracks.enc").exists()             # no key: no route map at all


# ---------- the public route map (deploy/share_tracks.py, carpi_app/sealed.py) ----------

TODAY = date(2026, 12, 16)


def east(start, seconds, mps=20.0):
    lat, lon = start
    return [(float(s), lat, lon + s * mps / (111_320 * math.cos(math.radians(lat)))) for s in range(seconds + 1)]


def put_track(logs, name, rows, day="2026-09-26"):
    path = logs / "gps" / day / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("elapsed_s,lat,lon,alt_m,kph,heading_deg,sats,hdop\n" + "".join(
        f"{t:.2f},{la:.6f},{lo:.6f},300,72,90,9,0.8\n" for t, la, lo in rows))
    return rows


def opened(key):
    from carpi_app import sealed
    return sealed.unseal((publish.BUILD / "tracks.enc").read_bytes(), key)


def test_with_the_key_the_trimmed_tracks_travel_sealed(logs, monkeypatch):
    from carpi_app import sealed
    import share_tracks as st
    key = sealed.new_key()
    monkeypatch.setenv("CARPI_TRACK_KEY", key)
    rows = put_track(logs, "track-223818.csv", east((41.5, -81.5), 900))
    assert publish.build([], [], dirs=[logs], today=TODAY) == 2
    blob = (publish.BUILD / "tracks.enc").read_bytes()
    assert b"41.5" not in blob and b"drive-223818" not in blob
    shared = opened(key)
    [pieces] = shared["drives"].values()
    assert list(shared["drives"]) == ["2026-09-26/drive-223818"]
    hidden = st.hidden_squares([rows])
    pts = [p for piece in pieces for p in piece]
    assert pts and all(st.square(la, lo) not in hidden for _, la, lo in pts)
    assert len(pts) < len(rows) - 200                              # both ends gone
    assert not any("gps" in f or "track" in f for f in bundle())


def test_recent_and_private_drives_stay_off_the_map_but_still_hide_places(logs, monkeypatch):
    from carpi_app import sealed
    import share_tracks as st
    key = sealed.new_key()
    monkeypatch.setenv("CARPI_TRACK_KEY", key)
    rows = put_track(logs, "track-223818.csv", east((41.5, -81.5), 1500))
    middle = rows[750]
    put_track(logs, "track-231349.csv", east((middle[1], middle[2]), 30))     # the other drive starts mid-way
    meta_path = logs / "2026-09-26" / "drive-231349.json"
    meta_path.write_text(json.dumps(dict(json.loads(meta_path.read_text()), publish=False)))
    publish.build([], [], dirs=[logs], today=TODAY)
    shared = opened(key)["drives"]
    assert list(shared) == ["2026-09-26/drive-223818"]                       # the private drive isn't shown...
    assert len(shared["2026-09-26/drive-223818"]) == 2                        # ...but its start is hidden
    near = st.square(middle[1], middle[2])
    assert all(st.square(la, lo) != near for piece in shared["2026-09-26/drive-223818"] for _, la, lo in piece)
    publish.build([], [], dirs=[logs], today=date(2026, 9, 27))               # it started Sep 25: too recent
    assert opened(key)["drives"] == {}


TELL = ("time,elapsed_s,clock_ok,rpm,map_kpa,boost_act_kpa,load_pct,timing_deg,stft_pct,lambda_cmd,lambda,"
        "pedal_pct,throttle_pct,speed_kph,coolant_c,iat_c,ltft_pct,volts,baro_kpa,gps_heading_deg,yaw_dps,accel_fwd_g")


def test_direction_columns_are_blanked_where_the_map_is_hidden(logs, monkeypatch):
    monkeypatch.delenv("CARPI_TRACK_KEY", raising=False)
    day = logs / "2026-09-27"
    day.mkdir()
    lines = [TELL] + [f"2026-09-27T08:{i // 60:02d}:{i % 60:02d}.000,{i}.0,1,2000,40,99,30,10,0,1,1,20,30,72,90,30,2,14.2,98,"
                      f"{90 + i % 7}.5,1.5,0.05" for i in range(1200)]
    (day / "drive-080000.csv").write_text("\n".join(lines) + "\n")
    rows = put_track(logs, "track-080000.csv", east((41.5, -81.5), 1199), day="2026-09-27")
    publish.build([], [], dirs=[logs], today=TODAY)
    out = (publish.BUILD / "drives" / "2026-09-27" / "drive-080000.csv").read_text().splitlines()
    head = out[0].split(",")
    hi, yi, si, fi = (head.index(c) for c in ("gps_heading_deg", "yaw_dps", "speed_kph", "accel_fwd_g"))
    first, mid, last = (out[1 + i].split(",") for i in (0, 600, 1199))
    assert first[hi] == first[yi] == "" and last[hi] == last[yi] == ""        # near the start and end: gone
    assert mid[hi] != "" and mid[yi] == "1.5"                                   # out on the open road: kept
    assert all(r.split(",")[si] == "72" and r.split(",")[fi] == "0.05" for r in out[1:])
    (logs / "gps" / "2026-09-27" / "track-080000.csv").unlink()                # no track: first/last 4 mi
    publish.build([], [], dirs=[logs], today=TODAY)
    out = (publish.BUILD / "drives" / "2026-09-27" / "drive-080000.csv").read_text().splitlines()
    cell = [r.split(",")[hi] for r in out[1:]]                                  # 15 mi at 45 mph; 4 mi = 322 s
    assert cell[300] == cell[900] == "" and cell[340] != "" and cell[850] != ""

