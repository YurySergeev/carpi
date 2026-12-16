"""The private GPS tracks (logs/gps/) and the route map: found on this PC, never in the public app.
Local only (CI has no pandas). Run from the CarPi folder:  python -m pytest carpi_app/tests -q"""
import importlib
import json

import numpy as np
import pytest

from carpi_app import config
from carpi_app.data import Store, track_file

HEADER = ("time,elapsed_s,clock_ok,rpm,map_kpa,boost_act_kpa,load_pct,timing_deg,stft_pct,lambda_cmd,lambda,"
          "pedal_pct,throttle_pct,speed_kph,coolant_c,iat_c,ltft_pct,volts,baro_kpa")
TRACK = "elapsed_s,lat,lon,alt_m,kph,heading_deg,sats,hdop\n"


@pytest.fixture
def logs(tmp_path, monkeypatch):
    monkeypatch.setattr("carpi_app.config.CACHE_DIR", tmp_path / ".cache")
    rows = [HEADER] + [f"2026-10-01T12:00:{i % 60:02d}.000,{i * 0.5:.2f},1,2000,40,99,30,10,0,1,1,20,30,{i},90,30,2,14.2,98"
                       for i in range(100)]
    day = tmp_path / "logs" / "2026-10-01"
    day.mkdir(parents=True)
    (day / "drive-120000.csv").write_text("\n".join(rows) + "\n")
    gps = tmp_path / "logs" / "gps" / "2026-10-01"
    gps.mkdir(parents=True)
    (gps / "track-120000.csv").write_text(TRACK + "".join(
        f"{t}.0,{41.5 + t * 1e-4:.6f},{-81.5 + t * 2e-4:.6f},300,{2 * t},90,9,0.8\n" for t in range(50)))
    poi = tmp_path / "logs" / "poi" / "2026-10-01"
    poi.mkdir(parents=True)
    (poi / "drive-120000.json").write_text(json.dumps({"version": 2, "drive": "2026-10-01/drive-120000", "trip": {},
        "points": [{"kind": "g_peak", "level": "info", "t0": 20.2, "t1": 20.2, "text": "Hardest braking 0.62 g",
                    "v": {"what": "braking", "g": 0.62, "mph": 25}}]}))
    return tmp_path / "logs"


def test_a_drives_track_is_found_next_to_it(logs):
    csv = logs / "2026-10-01" / "drive-120000.csv"
    assert track_file(csv) == logs / "gps" / "2026-10-01" / "track-120000.csv"
    assert track_file(logs / "2026-10-01" / "drive-130000.csv") is None
    s = Store([logs])
    did = next(iter(s.drives))
    t = s.track(did)
    assert len(t) == 50 and t["lat"].iat[0] == pytest.approx(41.5) and s.track("missing") is None
    assert len(s.drives) == 1                                 # a track is never a drive


def test_tracks_are_never_read_in_the_public_app(logs, monkeypatch):
    s = Store([logs])
    monkeypatch.setattr(config, "PUBLIC", True)
    assert s.track(next(iter(s.drives))) is None


def test_a_garbled_track_is_none(logs):
    (logs / "gps" / "2026-10-01" / "track-120000.csv").write_text("nonsense\n1,2\n")
    s = Store([logs])
    assert s.track(next(iter(s.drives))) is None


def test_the_route_is_coloured_by_a_channel_and_the_points_are_pinned(logs):
    from carpi_app.views import route as m
    s = Store([logs])
    did = next(iter(s.drives))
    tr = m.joined(s.track(did), s.frame(did), "speed_kph")
    assert tr["value"].iat[10] == pytest.approx(20)           # elapsed 10 s = row 20 = 20 km/h
    [(lat, lon, p)] = m.pins(tr, s.poi(did))
    assert lat == pytest.approx(41.5 + 20e-4) and p["kind"] == "g_peak"
    for plain in (False, True):
        fig = m.figure([(did, "Oct 01", tr, s.poi(did))], "speed_kph", plain)
        kinds = {t.type for t in fig.data}
        assert kinds == ({"scatter"} if plain else {"scattermap"})
        route, pin = fig.data[1], fig.data[2]
        assert list(route.customdata[0]) == [did, 0.0] and list(pin.customdata[0])[:2] == [did, 20.2]
    assert fig.layout.yaxis.scaleanchor == "x"                # plain: true proportions
    assert m.figure([(did, "Oct 01", tr, None)], "speed_kph", False).layout.map.style == "open-street-map"


def test_an_unknown_channel_still_draws_the_route(logs):
    from carpi_app.views import route as m
    s = Store([logs])
    did = next(iter(s.drives))
    tr = m.joined(s.track(did), s.frame(did), "not_a_column")
    assert tr["value"].isna().all() and len(m.figure([(did, "x", tr, None)], "not_a_column", True).data) == 2


def _tab_ids(layout):
    stack = [layout]
    while stack:
        c = stack.pop()
        if getattr(c, "id", None) == "g-tabs":
            return [t.value for t in c.children]
        kids = getattr(c, "children", None)
        stack.extend(kids if isinstance(kids, list) else [kids] if kids is not None and not isinstance(kids, str) else [])
    return []


def test_the_map_tab_is_only_in_the_local_app(logs, monkeypatch):
    from carpi_app import app as app_mod
    for public in (False, True):
        monkeypatch.setattr(config, "PUBLIC", public)
        importlib.reload(app_mod)
        ids = _tab_ids(app_mod.create_app(Store([logs])).layout)
        assert ("route" in ids) is (not public) and "map" in ids and "points" in ids, ids
