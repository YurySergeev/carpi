"""Run from the CarPi folder:  python -m pytest carpi_app/tests -q"""
import json

import numpy as np
import pandas as pd

from carpi_app import events, filters
from carpi_app.channels import add_derived
from carpi_app.data import Store
from carpi_app.views.map3d import edges_for, table

HEADER = ("time,elapsed_s,clock_ok,rpm,map_kpa,boost_act_kpa,load_pct,timing_deg,stft_pct,lambda_cmd,lambda,"
          "pedal_pct,throttle_pct,speed_kph,coolant_c,iat_c,ltft_pct,volts,baro_kpa")


def frame(n=200, **cols):
    df = pd.DataFrame({"elapsed_s": np.arange(n) * 0.13, "rpm": 2000.0, "boost_act_kpa": 100.0, "baro_kpa": 98.0,
                       "timing_deg": 10.0, "lambda": 1.0, "lambda_cmd": 1.0, "load_pct": 50.0, "pedal_pct": 20.0,
                       "throttle_pct": 30.0, "speed_kph": 60.0, "coolant_c": 90.0, "stft_pct": 0.0,
                       "ltft_pct": 0.0, "volts": 14.2})
    for k, v in cols.items():
        df[k] = v
    return add_derived(df)


def test_spans_merge_and_min_length():
    df = frame(20)
    m = pd.Series([0, 1, 1, 0, 1, 1, 1, 0, 0, 0, 0, 0, 0, 1, 1, 0, 0, 0, 0, 0], dtype=bool)
    assert len(events.spans(df, m)) == 3
    assert len(events.spans(df, m, merge_gap_s=0.3)) == 2          # first two runs are 0.26 s apart
    assert len(events.spans(df, m, min_rows=3)) == 1


def test_shift_is_not_reported_as_lean():
    # an upshift under boost: rpm falls 1,500 in one sample, timing cut, lambda spikes for 2 rows
    rpm = np.r_[np.linspace(3000, 6300, 100), np.linspace(4700, 5500, 100)]
    timing = np.full(200, 5.0)
    timing[100:102] = [-23.5, -4.5]
    lam = np.full(200, 0.99)
    lam[99:101] = [1.5, 1.28]
    df = frame(200, rpm=rpm, timing_deg=timing, boost_act_kpa=200.0, **{"lambda": lam})
    assert events.shift_mask(df).any()
    kinds = {e.kind for e in events.detect(df)}
    assert "shift" in kinds and "lean_boost" not in kinds


def test_real_lean_condition_is_reported():
    lam = np.full(200, 0.99)
    lam[50:60] = 1.15
    df = frame(200, boost_act_kpa=200.0, **{"lambda": lam})
    assert any(e.kind == "lean_boost" for e in events.detect(df))


def test_filters_and_query():
    df = frame(10, speed_kph=[0] * 5 + [60] * 5, rpm=[800] * 5 + [2000] * 5)
    m, err = filters.mask(df, ["idle"], None)
    assert m.sum() == 5 and err is None
    m, err = filters.mask(df, [], "rpm > 1500 and coolant_c >= 80")
    assert m.sum() == 5 and err is None
    m, err = filters.mask(df, [], "rpm >>> 3")  # bad syntax is reported, never raised
    assert m.all() and err and err.startswith("Query ignored")


def test_map_table_bins_and_min_rows():
    df = pd.DataFrame({"rpm": [900, 950, 1600, 1700, 1700, 2600], "load": [15, 18, 35, 38, 33, 70],
                       "timing": [1, 3, 10, 12, 11, 20]})
    ex, _ = edges_for(df["rpm"], 500)
    ey, _ = edges_for(df["load"], 10)
    Z, N = table(df, "rpm", "load", "timing", ex, ey, "mean", 2)
    assert np.nansum(N) == 6
    assert sorted(v for v in Z.flatten() if not np.isnan(v)) == [2.0, 11.0]   # single-row cells dropped


def test_store_dedupes_copies_and_reads_sidecar(tmp_path, monkeypatch):
    monkeypatch.setattr("carpi_app.config.CACHE_DIR", tmp_path / ".cache")
    rows = [HEADER] + [f"2026-10-01T12:00:{i:02d}.000,{i * 0.13:.2f},1,2000,40,99,30,10,0,1,1,20,30,50,90,30,2,14.2,98"
                       for i in range(50)]
    for d in ("logs/2026-10-01", "logs/copy"):
        p = tmp_path / d
        p.mkdir(parents=True)
        (p / "drive-120000.csv").write_text("\n".join(rows) + "\n")
        (p / "drive-120000.json").write_text(json.dumps({"tag": "post-pcv"}))
    s = Store([tmp_path / "logs"])
    assert len(s.drives) == 1
    info = next(iter(s.drives.values()))
    assert info.tag == "post-pcv" and info.start_ok and info.rows == 50
    df, total, err = s.frames(["missing"] + list(s.drives), ["warm"], None)
    assert total == 50 and len(df) == 50 and "boost_psi" in df
    did = next(iter(s.drives))
    assert list(df["drive"].cat.categories) == [did] and df["tag"].iloc[0] == "post-pcv"
    assert s.drive_at(["missing", did], df["order"].iloc[0]) == did


def test_app_builds_in_both_modes(tmp_path, monkeypatch):
    """Catches bad component props / duplicate outputs, which only fail when the layout is built."""
    import importlib
    from carpi_app import app as app_mod, config
    monkeypatch.setattr("carpi_app.config.CACHE_DIR", tmp_path / ".cache")
    for public in (False, True):
        monkeypatch.setattr(config, "PUBLIC", public)
        importlib.reload(app_mod)
        a = app_mod.create_app(Store([tmp_path]))
        assert a.layout is not None and len(a.callback_map) > 10


def test_examples_reference_real_controls():
    from carpi_app.examples import EXAMPLES
    from carpi_app.filters import FILTERS
    from carpi_app.views.guide import CONTROLS
    for e in EXAMPLES:
        assert e["tab"] in ("ts", "sc", "cmp", "map")
        assert set(e.get("filters", [])) <= set(FILTERS), e["id"]
        assert set(e["set"]) <= set(CONTROLS), e["id"]


def test_drive_summaries_carry_health_numbers_through_the_cache(tmp_path, monkeypatch):
    monkeypatch.setattr("carpi_app.config.CACHE_DIR", tmp_path / ".cache")
    rows = [HEADER] + [f"2026-10-01T12:{i // 60:02d}:{i % 60:02d}.000,{i:.2f},1,800,40,99,30,10,1,1,1,15,10,0,90,30,2,14.2,98"
                       for i in range(120)]
    p = tmp_path / "logs" / "2026-10-01"
    p.mkdir(parents=True)
    (p / "drive-120000.csv").write_text("\n".join(rows) + "\n")
    (p / "drive-120000.json").write_text(json.dumps({"car": {"misfires": {"this_cycle": [0, 2, 0, 1]}}}))
    for _ in range(2):                                     # computed, then read back from index.json
        info = next(iter(Store([tmp_path / "logs"]).drives.values()))
        assert info.health["charge_v"] == 14.2 and info.health["idle_trim"] == 3.0
        assert info.health["misfires"] == 3 and info.health["warmup_min"] is None


def test_the_health_figure_has_a_row_per_metric_and_a_verdict_each():
    from types import SimpleNamespace as NS
    from carpi_app import health
    from carpi_app.views.health import build
    drives = [NS(id=f"d{i}", start=f"2026-10-{i + 1:02d}T12:00:00", tag="baseline" if i < 15 else "post-pcv",
                 health={"charge_v": 14.2, "idle_trim": 7.0 if i < 15 else 1.0, "warmup_min": None,
                         "rear_o2_trim": None, "misfires": None}) for i in range(20)]
    fig, verdicts, meta = build(drives)
    assert [v[0] for v in verdicts] == [m[0] for m in health.METRICS.values()]
    flags = {label: flag for label, _, flag in verdicts}
    assert flags["Charging voltage"] == "steady" and flags["Idle fuel trim"] == "lower"
    assert flags["Warm-up time (cold start)"] is None
    assert len(meta) == len(fig.data) == 4                 # 2 metrics x 2 tags
    assert len(fig.layout.shapes) == 2                     # a normal band for each metric with a verdict
    assert sum(t.showlegend for t in fig.data) == 2
    assert "%H" not in "".join(t.hovertemplate for t in fig.data)     # dates only


def test_the_health_figure_judges_weather_measures_at_the_latest_temperature():
    from types import SimpleNamespace as NS
    from carpi_app.views.health import build
    drives = [NS(id=f"d{i}", start=f"2026-11-{i + 1:02d}T12:00:00", tag="baseline",
                 health={"charge_v": 14.2, "idle_trim": 7.0 if i < 15 else 1.0, "warmup_min": None,
                         "rear_o2_trim": 0.5, "misfires": None, "ambient_c": 15.0 if i < 15 else -3.0})
              for i in range(20)]
    fig, verdicts, meta = build(drives)
    v = {label: (text, flag) for label, text, flag in verdicts}
    assert v["Idle fuel trim"] == ("not enough drives near -3 °C yet: 0 of 10", None)
    assert v["Rear O2 trim (catalyst)"][1] == "steady"
    assert all("%{customdata}" in t.hovertemplate for t in fig.data)
    assert {"15 °C", "-3 °C"} <= {c for t in fig.data for c in t.customdata}
    assert build([])[1] == []


def test_the_dyno_figure_pairs_power_and_torque_per_pull():
    from carpi_app.views.dyno import NO_PULLS, build
    pull = {"gear": 2, "t0": 976.0, "t1": 978.9, "rpm": [2000, 2100, 2200], "hp": [100.0, 110.0, 120.0],
            "tq": [262.6, 275.1, 286.4], "peak_hp": [120.0, 2200], "peak_tq": [286.4, 2200],
            "air_c": 20.0, "baro_kpa": 98.0, "sae": 1.02}
    fig, table, meta = build([("d1", "Nov 02", "baseline", pull), ("d2", "Dec 20", "post-pcv", pull)], "tag")
    assert len(fig.data) == 4 and meta[0] == ["d1", 976.0, 978.9] and meta[3][0] == "d2"
    assert fig.data[0].line.color == fig.data[1].line.color != fig.data[2].line.color     # by tag
    assert table[0]["pull"] == "Nov 02 · 2nd gear · 2,000–2,200 rpm" and table[0]["hp"] == "120 hp @ 2,200"
    fig, table, meta = build([], "pull")
    assert table == [] and meta == [] and fig.layout.annotations[0].text == NO_PULLS


def test_drive_summaries_carry_pulls(tmp_path, monkeypatch):
    """A synthetic 2nd-gear pull in a CSV comes back from the summary (and its cache) as one curve."""
    monkeypatch.setattr("carpi_app.config.CACHE_DIR", tmp_path / ".cache")
    from carpi_app.tests.test_dyno import simulate
    df = simulate(gear=2, rpm0=2500, rpm1=5500)
    df.insert(0, "time", [f"2026-10-01T12:00:{i * 0.13:06.3f}" for i in range(len(df))])
    df["clock_ok"] = 1
    p = tmp_path / "logs" / "2026-10-01"
    p.mkdir(parents=True)
    df.to_csv(p / "drive-120000.csv", index=False)
    for _ in range(2):
        info = next(iter(Store([tmp_path / "logs"]).drives.values()))
        assert [x["gear"] for x in info.pulls] == [2]


def _poi_doc(drive, **trip):
    pts = [
        {"kind": "accel", "level": "info", "t0": 10.0, "t1": 21.3, "text": "0–60 mph in 11.3 s, full throttle",
         "v": {"from_mph": 0, "to_mph": 60, "s": 11.3, "full_throttle": True}},
        {"kind": "pull", "level": "info", "t0": 30.0, "t1": 34.0, "text": "Redline pull in 2nd",
         "v": {"rpm_max": 6334, "redline": True}},
        {"kind": "codes", "level": "crit", "t0": None, "t1": None, "text": "Check-engine light on: P0171 stored", "v": {}},
    ]
    return {"version": 1, "drive": drive, "trip": {"distance_km": 40.0, "fuel_l": 3.2, **trip}, "points": pts}


def test_store_finds_each_drives_points_of_interest(tmp_path, monkeypatch):
    monkeypatch.setattr("carpi_app.config.CACHE_DIR", tmp_path / ".cache")
    rows = [HEADER] + [f"2026-10-01T12:00:{i:02d}.000,{i * 0.13:.2f},1,2000,40,99,30,10,0,1,1,20,30,50,90,30,2,14.2,98"
                       for i in range(50)]
    day = tmp_path / "logs" / "2026-10-01"
    day.mkdir(parents=True)
    (day / "drive-120000.csv").write_text("\n".join(rows) + "\n")
    s = Store([tmp_path / "logs"])
    did = next(iter(s.drives))
    assert s.poi(did) is None and s.poi("missing") is None
    poi = tmp_path / "logs" / "poi" / "2026-10-01"
    poi.mkdir(parents=True)
    (poi / "drive-120000.json").write_text(json.dumps(_poi_doc("2026-10-01/drive-120000")))
    assert s.poi(did)["points"][0]["kind"] == "accel"
    (poi / "drive-120000.json").write_text("{broken")
    assert s.poi(did) is None


def test_personal_bests_and_the_points_table():
    from carpi_app.views.points import bests, table
    rows = [("d1", "Sep 29", "baseline", _poi_doc("d1")),
            ("d2", "Nov 02", "baseline", dict(_poi_doc("d2"), points=[
                {"kind": "accel", "level": "info", "t0": 5.0, "t1": 27.3, "text": "0–60 mph in 22.3 s",
                 "v": {"from_mph": 0, "to_mph": 60, "s": 22.3, "full_throttle": False}}])),
            ("d3", "Nov 03", "baseline", {"version": 1, "drive": "d3", "error": "boom"})]
    b = {r["what"]: r for r in bests(rows)}
    assert b["0–60 mph"]["best"] == "11.3 s, full throttle" and b["0–60 mph"]["drive"] == "Sep 29"
    assert b["Highest rpm (full throttle)"]["best"] == "6,334 rpm"
    assert b["Fuel economy (estimate)"]["best"] == "29.4 mpg"
    t = table(rows, None)
    assert [r["kind"] for r in t] == ["Trouble codes", "Acceleration", "Full-throttle pull", "Acceleration"]
    assert t[0]["sev"] == "crit" and t[0]["at"] == "drive" and t[1]["at"] == "0:10"
    assert [r["kind"] for r in table(rows, ["pull"])] == ["Full-throttle pull"]
    assert len({r["id"] for r in t}) == len(t)


# ------------------------------------------------------------------ memory budget
def _store_with(tmp_path, monkeypatch, n=4, rows=300):
    monkeypatch.setattr("carpi_app.config.CACHE_DIR", tmp_path / ".cache")
    for d in range(1, n + 1):
        p = tmp_path / "logs" / f"2026-10-0{d}"
        p.mkdir(parents=True)
        lines = [HEADER] + [f"2026-10-0{d}T12:{i // 60:02d}:{i % 60:02d}.000,{i:.2f},1,800,40,99,30,10,1,1,1,15,10,0,"
                            f"90,30,2,14.2,98" for i in range(rows)]
        (p / "drive-120000.csv").write_text("\n".join(lines) + "\n")
    return Store([tmp_path / "logs"])


def test_drives_in_memory_stay_within_the_budget(tmp_path, monkeypatch):
    store = _store_with(tmp_path, monkeypatch)
    ids = list(store.drives)                                      # oldest first
    one = store.frame(ids[0]).memory_usage(deep=True).sum() / 1e6
    monkeypatch.setattr("carpi_app.config.FRAME_CACHE_MB", one * 2.5)
    for did in ids:
        store.frame(did)
    assert store.in_memory() == ids[-2:] and store.cached_mb() <= one * 2.5    # least recently used went
    store.frame(ids[-2])                                          # opened again: now the most recent
    store.frame(ids[0])
    assert store.in_memory() == [ids[-2], ids[0]]


def test_the_drive_just_opened_stays_even_over_the_budget(tmp_path, monkeypatch):
    store = _store_with(tmp_path, monkeypatch, n=2)
    monkeypatch.setattr("carpi_app.config.FRAME_CACHE_MB", 0.0001)
    ids = list(store.drives)
    for did in ids:
        assert len(store.frame(did)) == 300
    assert store.in_memory() == ids[-1:]


def test_preload_loads_the_newest_drives_that_fit(tmp_path, monkeypatch):
    from carpi_app import data
    store = _store_with(tmp_path, monkeypatch)
    ids = list(store.drives)
    per_drive = store.drives[ids[0]].size * data.FRAME_PER_CSV_BYTE / 1e6
    monkeypatch.setattr("carpi_app.config.FRAME_CACHE_MB", per_drive * 2.5)
    store.preload()
    held = store.in_memory()
    assert ids[-1] in held and ids[0] not in held and held == [d for d in ids if d in held]
    assert store.cached_mb() <= per_drive * 2.5


def test_the_cache_survives_file_times_cut_to_the_second(tmp_path, monkeypatch):
    """Render: the build step caches every drive, then the image keeps file times only to the whole
    second, so a cache keyed on fractions of a second was never used and every start re-parsed every
    drive (Dec 17, 2026: out of memory at 512 MB, every deploy failed)."""
    import os
    from carpi_app import data
    _store_with(tmp_path, monkeypatch, n=2)
    csvs = sorted((tmp_path / "logs").rglob("*.csv"))
    for p in csvs:
        os.utime(p, (1797531719.29185, 1797531719.29185))        # like the build machine
    store = Store([tmp_path / "logs"])
    ids = list(store.drives)
    for did in ids:
        store.frame(did)                                         # cached on disk, as the build does
    for p in csvs:
        os.utime(p, (1797531719.0, 1797531719.0))                # like the image at run time

    def no_parsing(path):
        raise AssertionError(f"re-parsed {path}")
    monkeypatch.setattr(data, "read_csv", no_parsing)
    again = Store([tmp_path / "logs"])
    assert list(again.drives) == ids
    assert all(len(again.frame(did)) == 300 for did in ids)


def test_warming_writes_every_drive_and_keeps_one_in_memory(tmp_path, monkeypatch):
    from carpi_app import data, warm
    _store_with(tmp_path, monkeypatch, n=4)
    monkeypatch.setattr("carpi_app.config.LOG_DIRS", [tmp_path / "logs"])
    made = []
    monkeypatch.setattr(warm, "Store", lambda dirs, **kw: made.append(data.Store(dirs, **kw)) or made[-1])
    warm.main()
    assert len(made[0].in_memory()) == 1
    assert len(list((tmp_path / ".cache" / "frames").glob("*.pkl"))) == 4
