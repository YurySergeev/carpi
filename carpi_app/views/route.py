"""Route map: the selected drives' routes from their private GPS tracks (logs/gps/, written by the logger when
the GPS is plugged in), coloured by any channel, with the points of interest pinned. Click the route or a
pin to open that moment in the time series.

On your PC: every track, no password. In the public app the tab appears only once deploy/route_setup.py
has set it up: behind a password (printed on Yury's resume, so treat it as public), showing only the trimmed
pieces deploy/publish.py sealed (no positions within 2+ miles of any start or end, drives at least 3 days
old), and every successful login sends Yury a phone alert (route_login.py)."""
import math

import flask
import numpy as np
import pandas as pd
import plotly.graph_objects as go
from dash import Input, Output, State, dcc, html, no_update

from .. import channels, config, route_login
from . import G_DRIVES, JUMP, TABS, View, control, empty_fig, lazy_callback, register
from ._plot import short_label
from .points import KINDS

NO_TRACKS = ("No GPS tracks for these drives. The logger writes one (logs/gps/<day>/track-HHMMSS.csv) "
             "on every drive while the GPS has a fix.")
TILES_NOTE = ("Street-map tiles come from openstreetmap.org: your browser asks it for the area on screen. "
              "Pick “Plain” to draw the route on its own, with nothing sent anywhere.")
LOCAL_HINT = ("Each drive's route from its GPS track, which stays on this PC (logs/gps/; the public analyzer only "
              "gets trimmed pieces, behind a password). Coloured by the channel you pick; big dots are points of "
              "interest. Click to open that moment in the time series.")
PUBLIC_HINT = ("Where CarPi has been, from its GPS. To keep home and other places private, nothing within 2 "
               "miles or more of where any drive starts or ends is shown, and only drives at least 3 days old. "
               "Coloured by the channel you pick; big dots are points of interest. Click to open that moment in "
               "the time series.")
LOGIN_HINT = "The route map is password-protected. You'll find the password on Yury's resume."
LOGIN_FIRST = "Enter the password above to see the routes."
PUBLIC_NO_TRACKS = ("No shared route for these drives: only drives at least 3 days old with a GPS track have one. "
                    "Try “All” in the sidebar.")
WRONG = "That's not the password."
TOO_MANY = "Too many tries: wait 10 minutes and try again."
LIMITER = route_login.Limiter()
JOIN_TOLERANCE_S = 2.0
COLORS = ["#2a78d6", "#c2410c", "#15803d", "#7c3aed", "#b45309", "#0f766e"]


def joined(track, frame, color):
    """The track with the channel's value at each point (the nearest row within 2 s), as "value"."""
    out = track.copy()
    out["value"] = np.nan
    if frame is None or color not in frame.columns:
        return out
    right = frame[["elapsed_s", color]].dropna().astype("float64").sort_values("elapsed_s")
    if right.empty:
        return out
    left = out.drop(columns="value").astype({"elapsed_s": "float64"})
    merged = pd.merge_asof(left, right.rename(columns={color: "value"}), on="elapsed_s",
                           direction="nearest", tolerance=JOIN_TOLERANCE_S)
    return merged


def pins(track, doc):
    """The drive's points of interest that have a time, placed at the nearest track point."""
    out = []
    if track.empty:
        return out
    t = track["elapsed_s"].to_numpy()
    for p in (doc or {}).get("points") or []:
        t0 = p.get("t0") if isinstance(p, dict) else None
        if not isinstance(t0, (int, float)):
            continue
        k = int(np.clip(np.searchsorted(t, t0), 0, len(t) - 1))
        if k and abs(t[k - 1] - t0) < abs(t[k] - t0):
            k -= 1
        if abs(t[k] - t0) > 10 or not np.isfinite(track["lat"].iat[k]):
            continue                            # the GPS had no fix then, or that part isn't shown
        out.append((track["lat"].iat[k], track["lon"].iat[k], p))
    return out


def _clock(s):
    s = int(s)
    return f"{s // 60}:{s % 60:02d}"


def figure(drives, color, plain):
    """drives: [(drive id, label, joined track, points-of-interest doc)]."""
    unit = channels.meta(color)[1] if color else ""
    name = channels.label(color, unit=False) if color else ""
    lat = pd.concat([d[2]["lat"] for d in drives])
    lon = pd.concat([d[2]["lon"] for d in drives])
    vals = pd.concat([d[2]["value"] for d in drives]).dropna()
    lo, hi = (float(vals.quantile(0.02)), float(vals.quantile(0.98))) if len(vals) else (0.0, 1.0)
    fig = go.Figure()
    Scatter = go.Scatter if plain else go.Scattermap
    xy = (lambda la, lo_: dict(x=lo_, y=la)) if plain else (lambda la, lo_: dict(lat=la, lon=lo_))
    for n, (did, label, tr, doc) in enumerate(drives):
        text = [f"{label}<br>{_clock(t)} · {name}: " + ("—" if pd.isna(v) else f"{v:.1f} {unit}")
                for t, v in zip(tr["elapsed_s"], tr["value"])]
        fig.add_trace(Scatter(**xy(tr["lat"], tr["lon"]), mode="lines", hoverinfo="skip", showlegend=False,
                              line=dict(width=2, color="#b9b7b0")))
        fig.add_trace(Scatter(
            **xy(tr["lat"], tr["lon"]), mode="markers", name=label, text=text, hovertemplate="%{text}<extra></extra>",
            customdata=np.column_stack([np.full(len(tr), did, dtype=object), tr["elapsed_s"].to_numpy(dtype=object)]),
            marker=dict(size=6, color=tr["value"], colorscale="Turbo", cmin=lo, cmax=hi,
                        showscale=n == 0, colorbar=dict(
                            orientation="h", x=0.5, xanchor="center", y=1.0, yanchor="bottom", len=0.6,
                            thickness=10, title=dict(text=f"{name} ({unit})" if unit else name, side="top")))))
        ps = pins(tr, doc)
        if ps:
            fig.add_trace(Scatter(
                **xy([p[0] for p in ps], [p[1] for p in ps]), mode="markers", name=f"{label}: points",
                text=[f"{KINDS.get(p['kind'], p['kind'])}: {p.get('text', '')}" for _, _, p in ps],
                hovertemplate="%{text}<extra></extra>",
                customdata=[[did, p["t0"], p.get("t1")] for _, _, p in ps],
                marker=dict(size=13, color=COLORS[n % len(COLORS)], symbol="circle" if not plain else "diamond",
                            opacity=0.9)))
    fig.update_layout(margin=dict(l=10, r=10, t=70, b=10), legend=dict(orientation="h", y=-0.02),
                      paper_bgcolor=config.SURFACE)
    if plain:
        mid = float(lat.mean())
        fig.update_layout(plot_bgcolor="#f7f6f2", xaxis=dict(visible=False),
                          yaxis=dict(visible=False, scaleanchor="x", scaleratio=1 / max(math.cos(math.radians(mid)), 0.1)))
    else:
        span = max(float(lon.max() - lon.min()), float(lat.max() - lat.min()) * 1.6, 0.003)
        fig.update_layout(map=dict(style="open-street-map", center=dict(lat=float(lat.mean()), lon=float(lon.mean())),
                                   zoom=float(np.clip(math.log2(360 / span) - 0.6, 1, 17))))
    return fig


def logged_in(sess):
    """On your PC there's no login; in the public app, this browser has entered the password."""
    return not config.PUBLIC or bool(sess.get("route"))


def attempt(password, referrer, sess, headers, remote, host, limiter=LIMITER, stored=None, ntfy=None,
            alert=route_login.send_alert):
    """One login try: (ok, message). Right: marks the session and alerts Yury (browser and where the
    visitor came from; never their address). Wrong: counts toward the try limit, no alert."""
    stored = config.ROUTE_PASSWORD if stored is None else stored
    ntfy = config.NTFY if ntfy is None else ntfy
    addr = route_login.client_address(headers, remote)
    if limiter.blocked(addr):
        return False, TOO_MANY
    if not password:
        return False, ""
    if not route_login.check_password(password, stored):
        limiter.fail(addr)
        return False, WRONG
    sess["route"] = True
    alert(ntfy, route_login.alert_text(headers.get("User-Agent", ""), referrer, host))
    return True, ""


@register
class MapView(View):
    id, label, order = "route", "Route map", 39

    def available(self, store):
        if not config.PUBLIC:
            return True
        return bool(config.ROUTE_PASSWORD) and store is not None and bool(store.shared_tracks())

    def layout(self, store):
        cols = store.columns()
        login = [html.Div([
            html.Div(LOGIN_HINT, className="ctl-hint"),
            html.Div([
                dcc.Input(id="route-pass", type="password", placeholder="Password", autoComplete="off",
                          n_submit=0, style={"width": "220px"}),
                html.Button("Show the routes", id="route-go", className="btn"),
            ], className="toolbar"),
            html.Div(id="route-login-msg", className="err-inline"),
        ], id="route-login-box")] if config.PUBLIC else []
        body = html.Div([
            html.Div(PUBLIC_HINT if config.PUBLIC else LOCAL_HINT, className="ctl-hint"),
            html.Div([
                control("Colour by", dcc.Dropdown(id="route-color", options=channels.options(cols), clearable=False,
                                                  value="speed_kph" if "speed_kph" in cols else None), "300px"),
                control("Background", dcc.RadioItems(id="route-bg", inline=True, value="osm", options=[
                    {"label": " Street map", "value": "osm"}, {"label": " Plain (offline)", "value": "plain"}])),
            ], className="toolbar"),
            html.Div(id="route-note", className="info"),
            dcc.Graph(id="route-graph", style={"height": "72vh"}, config={"scrollZoom": True}),
        ], id="route-body", style={"display": "none"} if config.PUBLIC else {})
        return html.Div([dcc.Store(id="route-auth"), dcc.Store(id="route-ref"), *login, body])

    def callbacks(self, app, store):
        if config.PUBLIC:
            app.clientside_callback("function(_) { return document.referrer || ''; }",
                                    Output("route-ref", "data"), Input("route-ref", "id"))

            @app.callback(Output("route-auth", "data"), Output("route-login-msg", "children"),
                          Output("route-pass", "value"), Input("route-go", "n_clicks"),
                          Input("route-pass", "n_submit"), State("route-pass", "value"), State("route-ref", "data"),
                          prevent_initial_call=True)
            def login(_clicks, _enter, password, referrer):
                req = flask.request
                ok, msg = attempt(password, referrer, flask.session, req.headers, req.remote_addr, req.host)
                return ok, msg, ""

            @app.callback(Output("route-login-box", "style"), Output("route-body", "style"),
                          Input("route-auth", "data"), Input(TABS, "value"))
            def show(_auth, _tab):
                ok = logged_in(flask.session)
                return ({"display": "none"} if ok else {}), ({} if ok else {"display": "none"})

        @lazy_callback(app, self.id, Output("route-graph", "figure"), Output("route-note", "children"),
                       Input(G_DRIVES, "value"), Input("route-color", "value"), Input("route-bg", "value"),
                       Input("route-auth", "data"))
        def draw(ids, color, bg, _auth):
            if not logged_in(flask.session):
                return empty_fig(LOGIN_FIRST), ""
            drives = []
            for did in ids or []:
                track = store.track(did) if did in store.drives else None
                if track is None or track.empty:
                    continue
                drives.append((did, short_label(store, did), joined(track, store.frame(did), color), store.poi(did)))
            if not drives:
                return empty_fig(PUBLIC_NO_TRACKS if config.PUBLIC else NO_TRACKS), ""
            missing = len(ids) - len(drives)
            note = " ".join(x for x in (TILES_NOTE if bg == "osm" else "",
                                        f"{missing} of the selected drives have no track." if missing else "") if x)
            return figure(drives, color, bg == "plain"), note

        @app.callback(Output(JUMP, "data", allow_duplicate=True), Output(TABS, "value", allow_duplicate=True),
                      Input("route-graph", "clickData"), prevent_initial_call=True)
        def jump(click):
            pts = (click or {}).get("points") or []
            cd = pts[0].get("customdata") if pts else None
            if not cd or cd[0] not in store.drives or not isinstance(cd[1], (int, float)):
                return no_update, no_update
            t1 = cd[2] if len(cd) > 2 and isinstance(cd[2], (int, float)) else cd[1]
            return {"drive": cd[0], "t0": max(0.0, cd[1] - 10), "t1": t1 + 10}, "ts"

