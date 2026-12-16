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


def test_the_map_tab_needs_shared_tracks_and_a_password_in_the_public_app(logs, monkeypatch, tmp_path):
    from carpi_app import app as app_mod
    monkeypatch.setattr(config, "SHARED_TRACKS", tmp_path / "tracks.enc")
    monkeypatch.setattr(config, "PUBLIC", False)
    assert "route" in _tab_ids(app_mod.create_app(Store([logs])).layout)      # your PC: always
    monkeypatch.setattr(config, "PUBLIC", True)
    assert "route" not in _tab_ids(app_mod.create_app(Store([logs])).layout)  # nothing set up
    key = share(monkeypatch, tmp_path, {DID: PIECES})
    assert "route" in _tab_ids(app_mod.create_app(Store([logs])).layout)
    monkeypatch.setattr(config, "ROUTE_PASSWORD", "")
    assert "route" not in _tab_ids(app_mod.create_app(Store([logs])).layout)  # no password: no tab
    share(monkeypatch, tmp_path, {DID: PIECES}, key=sealed.new_key())
    monkeypatch.setattr(config, "TRACK_KEY", key)                              # the wrong key
    assert "route" not in _tab_ids(app_mod.create_app(Store([logs])).layout)
    share(monkeypatch, tmp_path, {})
    assert "route" not in _tab_ids(app_mod.create_app(Store([logs])).layout)  # no tracks yet
    for other in ("map", "points"):
        assert other in _tab_ids(app_mod.create_app(Store([logs])).layout)


# ---------- the public route map: shared tracks, login, alert ----------

from carpi_app import route_login, sealed  # noqa: E402

DID = "2026-10-01/drive-120000"
PIECES = [[[5.0, 41.6, -81.4], [6.0, 41.6001, -81.4002]], [[30.0, 41.7, -81.3], [31.0, 41.7001, -81.3002]]]


def share(monkeypatch, tmp_path, drives, key=None):
    key = key or sealed.new_key()
    path = tmp_path / "tracks.enc"
    path.write_bytes(sealed.seal({"version": 1, "drives": drives}, key))
    monkeypatch.setattr(config, "SHARED_TRACKS", path)
    monkeypatch.setattr(config, "TRACK_KEY", key)
    monkeypatch.setattr(config, "ROUTE_PASSWORD", route_login.hash_password("resume-2026", iterations=1000))
    return key


def test_the_public_app_shows_only_the_shared_pieces(logs, monkeypatch, tmp_path):
    monkeypatch.setattr(config, "PUBLIC", True)
    share(monkeypatch, tmp_path, {DID: PIECES})
    s = Store([logs])
    t = s.track(DID)
    assert list(t["elapsed_s"]) == [5.0, 6.0, 18.0, 30.0, 31.0]                 # a break between the pieces
    assert t["lat"].isna().tolist() == [False, False, True, False, False]
    assert t["lat"].max() < 41.8 and 41.5 not in t["lat"].tolist()             # never the private gps/ file
    assert s.track("2026-10-01/drive-999999") is None


def test_a_bad_shared_file_just_turns_the_map_off(logs, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(config, "PUBLIC", True)
    share(monkeypatch, tmp_path, {DID: PIECES})
    (tmp_path / "tracks.enc").write_bytes(b"CPT1 garbage garbage garbage garbage")
    s = Store([logs])
    assert s.track(DID) is None and s.shared_tracks() == {}
    assert "route map off" in capsys.readouterr().out.lower()


def test_a_broken_route_still_draws_in_pieces(logs, monkeypatch, tmp_path):
    from carpi_app.views import route as m
    monkeypatch.setattr(config, "PUBLIC", True)
    share(monkeypatch, tmp_path, {DID: PIECES})
    s = Store([logs])
    tr = m.joined(s.track(DID), s.frame(DID), "speed_kph")
    fig = m.figure([(DID, "Oct 01", tr, s.poi(DID))], "speed_kph", True)
    assert np.isnan(np.asarray(fig.data[0].y, dtype=float)).sum() == 1           # the line stops at the gap
    assert all(np.isfinite(np.asarray(t.y, dtype=float)).all() for t in fig.data[2:])   # no pin in a gap


class Alerts:
    def __init__(self):
        self.sent = []

    def __call__(self, url, text):
        self.sent.append((url, text))


UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0 Safari/537.36"
HOST = "carpi-analyzer.onrender.com"


def try_login(password, sess, alerts, limiter, ref="https://www.linkedin.com/in/someone"):
    from carpi_app.views import route as m
    return m.attempt(password, ref, sess, {"User-Agent": UA, "X-Forwarded-For": "203.0.113.7"}, "10.0.0.1", HOST,
                     limiter=limiter, alert=alerts, ntfy="https://ntfy.sh/carpi-test")


def test_the_right_password_logs_in_and_alerts_once(monkeypatch, tmp_path):
    from carpi_app.views import route as m
    share(monkeypatch, tmp_path, {DID: PIECES})
    monkeypatch.setattr(config, "PUBLIC", True)
    sess, alerts, lim = {}, Alerts(), route_login.Limiter()
    assert not m.logged_in(sess)
    assert try_login("resume-2026", sess, alerts, lim) == (True, "")
    assert m.logged_in(sess) and sess == {"route": True}
    assert alerts.sent == [("https://ntfy.sh/carpi-test", "Chrome on Windows · came from linkedin.com")]
    assert "203.0.113.7" not in alerts.sent[0][1]


def test_wrong_passwords_never_alert_and_are_limited(monkeypatch, tmp_path):
    share(monkeypatch, tmp_path, {DID: PIECES})
    monkeypatch.setattr(config, "PUBLIC", True)
    sess, alerts, lim = {}, Alerts(), route_login.Limiter()
    for _ in range(route_login.TRIES):
        ok, msg = try_login("guess", sess, alerts, lim)
        assert not ok and "not the password" in msg
    ok, msg = try_login("resume-2026", sess, alerts, lim)                       # even the right one waits
    assert not ok and "wait 10 minutes" in msg and sess == {} and alerts.sent == []
    assert try_login("", {}, alerts, route_login.Limiter()) == (False, "")      # an empty box is no try


def test_nobody_gets_in_without_a_password_setting(monkeypatch, tmp_path):
    share(monkeypatch, tmp_path, {DID: PIECES})
    monkeypatch.setattr(config, "ROUTE_PASSWORD", "")
    sess = {}
    assert not try_login("resume-2026", sess, Alerts(), route_login.Limiter())[0] and sess == {}


def test_on_your_pc_there_is_no_login(monkeypatch):
    from carpi_app.views import route as m
    monkeypatch.setattr(config, "PUBLIC", False)
    assert m.logged_in({})


def test_the_public_app_signs_its_login_cookie(logs, monkeypatch, tmp_path):
    from carpi_app import app as app_mod
    monkeypatch.setattr(config, "PUBLIC", True)
    key = share(monkeypatch, tmp_path, {DID: PIECES})
    server = app_mod.create_app(Store([logs])).server
    assert server.secret_key == route_login.session_secret(key)
    assert server.config["SESSION_COOKIE_HTTPONLY"] and server.config["SESSION_COOKIE_SECURE"]
    assert server.config["SESSION_COOKIE_SAMESITE"] == "Lax"
