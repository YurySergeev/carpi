"""Dyno: estimated engine power and torque against rpm for every full-throttle pull in the selected
drives (dyno.py; computed once per drive into the summaries). Overlay pulls to compare, e.g. before and
after a tune: colour by tag. Click a curve to open that pull in the time series."""
import plotly.graph_objects as go
from dash import Input, Output, State, dcc, html, no_update

from .. import config, dyno
from . import G_DRIVES, JUMP, TABS, View, control, empty_fig, lazy_callback, register
from ._plot import short_label

ORDINAL = {1: "1st", 2: "2nd", 3: "3rd", 4: "4th", 5: "5th", 6: "6th"}
NO_PULLS = ("No pull in these drives qualifies: a curve needs full throttle in one gear for 2+ s across "
            "1,500+ rpm. In D the gearbox upshifts around 3,000 rpm, so use S or the paddles, from about "
            "2,000 rpm in 2nd or 3rd.")


def pull_label(when, p):
    return f"{when} · {ORDINAL.get(p['gear'], p['gear'])} gear · {p['rpm'][0]:,}–{p['rpm'][-1]:,} rpm"


def method_text(p):
    """How the pull was measured: the motion sensor (with the speed-only figure as a check) or speed."""
    if p.get("method") != "accel":
        return "Speed (engine rpm)"
    c = p.get("check") or {}
    if not isinstance(c.get("speed_peak_hp"), (int, float)):
        return "Motion sensor"
    return f"Motion sensor; speed alone {c['speed_peak_hp']:.0f} hp ({c['diff_pct']:+.0f}%: slope)"


def build(rows, color_by="pull"):
    """rows: [(drive id, when, tag, pull)]. -> (figure, table rows, [(drive id, t0, t1) per trace])."""
    if not rows:
        return empty_fig(NO_PULLS), [], []
    tags = list(dict.fromkeys(r[2] for r in rows))
    fig, table, meta = go.Figure(), [], []
    for i, (did, when, tag, p) in enumerate(rows):
        color = config.color(tags.index(tag) if color_by == "tag" else i)
        name = pull_label(when, p) + (f" · {tag}" if color_by == "tag" else "")
        for key, unit, dash in (("hp", "hp", "solid"), ("tq", "lb-ft", "dash")):
            fig.add_trace(go.Scatter(
                x=p["rpm"], y=p[key], mode="lines", name=f"{name} · {unit}", legendgroup=f"{i}",
                line=dict(color=color, dash=dash, width=2.5 if key == "hp" else 2),
                hovertemplate=f"%{{x:,}} rpm: %{{y:.0f}} {unit}<extra>{name}</extra>"))
            meta.append([did, p["t0"], p["t1"]])
        table.append({"pull": pull_label(when, p), "tag": tag,
                      "hp": f"{p['peak_hp'][0]:.0f} hp @ {p['peak_hp'][1]:,}",
                      "tq": f"{p['peak_tq'][0]:.0f} lb-ft @ {p['peak_tq'][1]:,}",
                      "air": f"{p['air_c']:.0f} °C, {p['baro_kpa']:.0f} kPa (×{p['sae']:.2f})",
                      "how": method_text(p)})
    fig.update_layout(height=560, margin=dict(l=60, r=20, t=20, b=50), hovermode="closest", uirevision=color_by,
                      xaxis_title="Engine speed (rpm)", yaxis_title="Engine hp (solid) · lb-ft (dashed)",
                      legend=dict(orientation="h", y=-0.15, yanchor="top", x=0))
    return fig, table, meta


@register
class Dyno(View):
    id, label, order = "dyno", "Dyno", 37

    def layout(self, store):
        return html.Div([
            html.Div([
                control("Colour by", dcc.RadioItems(id="dyno-color", value="pull", inline=True, className="checks",
                                                    options=[{"label": " Pull", "value": "pull"},
                                                             {"label": " Tag (before / after)", "value": "tag"}])),
            ], className="toolbar"),
            html.Div(dyno.ASSUMPTIONS, className="ctl-hint"),
            html.Table(id="dyno-table", className="dyno-table"),
            dcc.Store(id="dyno-curves"),
            dcc.Loading(dcc.Graph(id="dyno-graph", config={"displaylogo": False}),
                        type="dot", color=config.SERIES[0]),
            html.Div("Click a curve to open that pull in the time series.", className="ctl-hint"),
        ])

    def callbacks(self, app, store):
        @lazy_callback(app, self.id, Output("dyno-graph", "figure"), Output("dyno-table", "children"),
                       Output("dyno-curves", "data"), Input(G_DRIVES, "value"), Input("dyno-color", "value"))
        def draw(ids, color_by):
            rows = [(did, short_label(store, did), store.drives[did].tag, p)
                    for did in ids or [] if did in store.drives for p in store.drives[did].pulls]
            fig, table, meta = build(rows, color_by)
            head = html.Tr([html.Th(h) for h in ("Pull", "Tag", "Peak power", "Peak torque", "Air (SAE factor)",
                                                 "Measured from")])
            body = [html.Tr([html.Td(r[k]) for k in ("pull", "tag", "hp", "tq", "air", "how")]) for r in table]
            return fig, ([head] + body if body else []), meta

        @app.callback(Output(JUMP, "data", allow_duplicate=True), Output(TABS, "value", allow_duplicate=True),
                      Input("dyno-graph", "clickData"), State("dyno-curves", "data"), prevent_initial_call=True)
        def jump(click, curves):
            try:
                did, t0, t1 = curves[click["points"][0]["curveNumber"]]
            except (TypeError, KeyError, IndexError, ValueError):
                return no_update, no_update
            if did not in store.drives:
                return no_update, no_update
            return {"drive": did, "t0": t0 - 2, "t1": t1 + 2}, "ts"
