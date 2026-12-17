"""Health: one number per drive for each health metric, over every drive, with the car's own normal band
and a plain verdict for the latest drives. The numbers come from the drive summaries (data.py runs
health.drive_metrics once per drive and caches it), so this tab never loads a whole drive."""
import pandas as pd
import plotly.graph_objects as go
from dash import Input, Output, State, dcc, html, no_update
from plotly.subplots import make_subplots

from .. import config, health
from . import JUMP, TABS, G_DRIVES, View, empty_fig, lazy_callback, register


def build(drives):
    """drives: DriveInfo in date order. -> (figure, [(label, verdict, flag)], [[drive id per point] per trace])."""
    drives = [d for d in drives if d.start]
    if not drives:
        return empty_fig("No drives with a known date yet."), [], []
    tags = list(dict.fromkeys(d.tag for d in drives))
    keys = list(health.METRICS)
    fig = make_subplots(rows=len(keys), cols=1, shared_xaxes=True, vertical_spacing=0.04,
                        subplot_titles=[health.METRICS[k][0] for k in keys])
    verdicts, meta = [], []
    for row, key in enumerate(keys, start=1):
        label, unit, digits, _ = health.METRICS[key]
        have = [d for d in drives if (d.health or {}).get(key) is not None]
        d = health.drift([x.health[key] for x in have], key, [x.health.get("ambient_c") for x in have])
        verdicts.append((label, health.verdict(key, d), d["flag"]))
        for i, tag in enumerate(tags):
            pts = [x for x in have if x.tag == tag]
            if not pts:
                continue
            fig.add_trace(go.Scatter(
                x=[pd.Timestamp(x.start).normalize() for x in pts], y=[x.health[key] for x in pts],
                customdata=[health.temp_text(x.health.get("ambient_c")) for x in pts],
                mode="markers", name=tag, legendgroup=tag, showlegend=tag not in _shown(fig),
                marker=dict(size=7, color=config.color(i)),
                hovertemplate=f"%{{x|%b %d, %Y}} · {tag}<br>%{{y:.{digits}f}} {unit} · %{{customdata}}<extra></extra>"),
                row=row, col=1)
            meta.append([x.id for x in pts])
        if d["band"]:          # after the points: Plotly leaves shapes off a subplot that has none yet
            fig.add_hrect(y0=d["band"][0], y1=d["band"][1], row=row, col=1, line_width=0,
                          fillcolor=config.MUTED, opacity=0.15, layer="below")
        fig.update_yaxes(title_text=unit or "count", row=row, col=1)
    fig.update_layout(height=190 * len(keys) + 60, margin=dict(l=60, r=20, t=40, b=30),
                      legend=dict(orientation="h", y=1.02, yanchor="bottom", x=0), hovermode="closest",
                      uirevision="health")
    return fig, verdicts, meta


def _shown(fig):
    return {t.name for t in fig.data if t.showlegend}


@register
class Health(View):
    id, label, order = "health", "Health", 35

    def layout(self, store):
        return html.Div([
            html.Div("Every drive, one number each. The grey band is where most drives fell before the latest 5 "
                     "(this car's own normal; it needs 10+ drives with the value). The verdict says whether the "
                     "latest 5 drives' median has moved from normal by more than drive-to-drive scatter explains. "
                     "Warm-up time, charging voltage and idle fuel trim change with the weather, so for them normal "
                     "is only the earlier drives within 5 °C of the latest drives' outside temperature. "
                     "Click a point to open that drive. The sidebar's drive picks don't apply here.",
                     className="ctl-hint"),
            html.Ul(id="health-verdicts", className="health-verdicts"),
            dcc.Store(id="health-curves"),
            dcc.Loading(dcc.Graph(id="health-graph", config={"displaylogo": False}),
                        type="dot", color=config.SERIES[0]),
        ])

    def callbacks(self, app, store):
        @lazy_callback(app, self.id, Output("health-graph", "figure"), Output("health-verdicts", "children"),
                       Output("health-curves", "data"), Input(G_DRIVES, "options"))
        def draw(_opts):
            fig, verdicts, meta = build(list(store.drives.values()))
            items = [html.Li([html.B(f"{label}: "), html.Span(text, className=f"flag-{flag or 'none'}")])
                     for label, text, flag in verdicts]
            return fig, items, meta

        @app.callback(Output(JUMP, "data", allow_duplicate=True), Output(TABS, "value", allow_duplicate=True),
                      Input("health-graph", "clickData"), State("health-curves", "data"), prevent_initial_call=True)
        def jump(click, curves):
            try:
                pt = click["points"][0]
                did = curves[pt["curveNumber"]][pt["pointNumber"]]
            except (TypeError, KeyError, IndexError):
                return no_update, no_update
            if did not in store.drives:
                return no_update, no_update
            return {"drive": did, "t0": None}, "ts"
