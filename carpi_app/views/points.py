"""Points: each drive's points of interest (carpi_poi.py writes them on the Pi after every drive, into
logs/poi/): personal bests over every drive, and the points of the drives picked in the sidebar.
Click a row to open that moment in the time series."""
from dash import Input, Output, State, ctx, dash_table, dcc, html, no_update

from .. import config
from . import G_DRIVES, JUMP, TABS, View, control, lazy_callback, register
from ._plot import short_label

KINDS = {                      # carpi_poi.KINDS
    "warmup": "Warm-up", "battery": "Battery at start", "accel": "Acceleration", "distance": "Distance run",
    "pull": "Full-throttle pull", "hard_brake": "Hard braking", "g_peak": "G-force", "top_speed": "Top speed",
    "peak_boost": "Peak boost",
    "timing_dip": "Timing dip", "lean_boost": "Lean under boost", "low_volts": "Low voltage",
    "high_trim": "High fuel trim", "long_idle": "Long idle", "codes": "Trouble codes", "misfires": "Misfires",
    "power": "Pi power",
}
RUNS = [("accel", (0, 30), "0–30 mph"), ("accel", (0, 60), "0–60 mph"), ("accel", (30, 50), "30–50 mph"),
        ("accel", (50, 70), "50–70 mph"), ("distance", 0.125, "1/8 mile"), ("distance", 0.25, "1/4 mile")]
MPG_MIN_KM = 8                 # shorter drives say little about fuel economy
NO_FILES = ("No points-of-interest files for these drives yet. The Pi writes one after every drive "
            "(logs/poi/, uploaded with the drives); for drives on this PC run  python carpi_poi.py --logs logs")
TABLE_STYLE = dict(
    style_as_list_view=True, page_size=15, sort_action="native",
    style_cell={"fontFamily": "Inter, 'Segoe UI', system-ui, sans-serif", "fontSize": 13, "padding": "6px 10px",
                "textAlign": "left", "backgroundColor": config.SURFACE, "whiteSpace": "normal", "height": "auto"},
    style_header={"fontWeight": 600, "backgroundColor": "#f3f2ee"},
    style_data_conditional=[
        {"if": {"filter_query": '{sev} = "crit"', "column_id": "kind"}, "color": "#c23030", "fontWeight": 600},
        {"if": {"filter_query": '{sev} = "warn"', "column_id": "kind"}, "color": "#a26b00", "fontWeight": 600},
        {"if": {"state": "active"}, "backgroundColor": "#e8f1fc", "border": "1px solid #2a78d6"}])


def _points(doc):
    return [p for p in (doc or {}).get("points") or [] if isinstance(p, dict)]


def _row(i, did, when, what, best, p=None):
    return {"id": str(i), "what": what, "best": best, "drive": when, "did": did,
            "t0": p.get("t0") if p else None, "t1": p.get("t1") if p else None}


def bests(rows):
    """rows: [(drive id, when, tag, document)] -> the best of each run and record over all of them."""
    out = []

    def add(what, best, did, when, p=None):
        out.append(_row(len(out), did, when, what, best, p))

    for kind, key, label in RUNS:
        found = [(p["v"]["s"], did, when, p) for did, when, _, doc in rows for p in _points(doc)
                 if p.get("kind") == kind and isinstance(p.get("v"), dict) and isinstance(p["v"].get("s"), (int, float))
                 and (p["v"].get("miles") == key if kind == "distance"
                      else (p["v"].get("from_mph"), p["v"].get("to_mph")) == key)]
        if found:
            s, did, when, p = min(found, key=lambda f: f[0])
            add(label, f"{s:.1f} s" + (", full throttle" if p["v"].get("full_throttle") else "")
                + (" (GPS)" if p["v"].get("source") == "gps" else ""), did, when, p)

    def record(label, kind, key, fmt, pick=max):
        found = [(p["v"][key], did, when, p) for did, when, _, doc in rows for p in _points(doc)
                 if p.get("kind") == kind and isinstance((p.get("v") or {}).get(key), (int, float))]
        if found:
            v, did, when, p = pick(found, key=lambda f: f[0])
            add(label, fmt(v), did, when, p)

    record("Top speed", "top_speed", "mph", lambda v: f"{v:.0f} mph")
    record("Highest rpm (full throttle)", "pull", "rpm_max", lambda v: f"{v:,.0f} rpm")
    record("Peak boost", "peak_boost", "psi", lambda v: f"{v:.1f} psi")
    record("Quickest cold-start warm-up", "warmup", "minutes", lambda v: f"{v:.1f} min", pick=min)
    for what, label in (("braking", "Hardest braking"), ("launch", "Hardest acceleration"),
                        ("cornering", "Hardest cornering")):
        found = [(p["v"]["g"], did, when, p) for did, when, _, doc in rows for p in _points(doc)
                 if p.get("kind") == "g_peak" and (p.get("v") or {}).get("what") == what
                 and isinstance(p["v"].get("g"), (int, float))]
        if found:
            g, did, when, p = max(found, key=lambda f: f[0])
            add(label, f"{g:.2f} g", did, when, p)
    economy = []
    for did, when, _, doc in rows:
        trip = (doc or {}).get("trip") or {}
        km, litres = trip.get("distance_km"), trip.get("fuel_l")
        if isinstance(km, (int, float)) and isinstance(litres, (int, float)) and km >= MPG_MIN_KM and litres > 0:
            economy.append((km * 0.621371 / (litres / 3.785), did, when))
    if economy:
        mpg, did, when = max(economy)
        add("Fuel economy (estimate)", f"{mpg:.1f} mpg", did, when)
    return out


def table(rows, kinds):
    """The points of the given drives, each drive's own (t0 null) first, then by time; kinds: a filter."""
    out = []
    for did, when, _, doc in rows:
        pts = sorted(_points(doc), key=lambda p: (p.get("t0") is not None, p.get("t0") or 0.0))
        for p in pts:
            if kinds and p.get("kind") not in kinds:
                continue
            t0 = p.get("t0")
            at = "drive" if t0 is None else f"{int(t0 // 60)}:{int(t0 % 60):02d}"
            out.append({"id": str(len(out)), "drive": when, "at": at, "kind": KINDS.get(p.get("kind"), p.get("kind")),
                        "detail": p.get("text", ""), "sev": p.get("level", "info"), "did": did, "t0": t0,
                        "t1": p.get("t1")})
    return out


@register
class Points(View):
    id, label, order = "points", "Points", 38

    def layout(self, store):
        return html.Div([
            html.Div("Points of interest, worked out on the Pi after every drive (carpi_poi.py): warm-ups, "
                     "acceleration runs, full-throttle pulls, hard braking, the battery at start, and warnings. "
                     "Click a row to open it in the time series.", className="ctl-hint"),
            html.H3("Personal bests (every drive)", className="section"),
            dash_table.DataTable(id="points-bests", data=[], hidden_columns=["did", "t0", "t1"],
                                 columns=[{"name": n, "id": i} for n, i in [("", "what"), ("Best", "best"),
                                                                            ("Drive", "drive"), ("did", "did"),
                                                                            ("t0", "t0"), ("t1", "t1")]],
                                 **TABLE_STYLE),
            html.H3("Points in the selected drives", className="section"),
            html.Div([control("Show", dcc.Dropdown(id="points-kinds", multi=True, placeholder="Every kind",
                                                   options=[{"label": v, "value": k} for k, v in KINDS.items()]),
                              "100%")], className="toolbar"),
            html.Div(id="points-note", className="info"),
            dash_table.DataTable(id="points-table", data=[], hidden_columns=["sev", "did", "t0", "t1"],
                                 columns=[{"name": n, "id": i} for n, i in [("Drive", "drive"), ("At", "at"),
                                                                            ("Point", "kind"), ("Detail", "detail"),
                                                                            ("sev", "sev"), ("did", "did"),
                                                                            ("t0", "t0"), ("t1", "t1")]],
                                 filter_action="native", **TABLE_STYLE),
        ])

    def callbacks(self, app, store):
        def rows_for(ids):
            return [(did, short_label(store, did), store.drives[did].tag, doc)
                    for did in ids if did in store.drives and (doc := store.poi(did)) is not None]

        @lazy_callback(app, self.id, Output("points-bests", "data"), Output("points-table", "data"),
                       Output("points-note", "children"), Input(G_DRIVES, "value"), Input(G_DRIVES, "options"),
                       Input("points-kinds", "value"))
        def draw(ids, _opts, kinds):
            everything = rows_for(list(store.drives))
            picked = rows_for(ids or [])
            rows = table(picked, kinds)
            missing = len(ids or []) - len(picked)
            note = NO_FILES if not picked else (f"{missing} of the selected drives have no file yet." if missing else "")
            return bests(everything), rows, note

        @app.callback(Output(JUMP, "data", allow_duplicate=True), Output(TABS, "value", allow_duplicate=True),
                      Input("points-bests", "active_cell"), Input("points-table", "active_cell"),
                      State("points-bests", "data"), State("points-table", "data"), prevent_initial_call=True)
        def jump(cell_b, cell_t, rows_b, rows_t):
            cell, rows = (cell_b, rows_b) if ctx.triggered_id == "points-bests" else (cell_t, rows_t)
            r = next((x for x in rows or [] if cell and x["id"] == cell.get("row_id")), None)
            if r is None or r["did"] not in store.drives:
                return no_update, no_update
            t0, t1 = r.get("t0"), r.get("t1")
            if t0 is None:
                return {"drive": r["did"], "t0": None}, "ts"
            return {"drive": r["did"], "t0": max(0.0, t0 - 5), "t1": (t1 if t1 is not None else t0) + 5}, "ts"
