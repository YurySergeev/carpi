# CarPi Analyzer

A local app for exploring drive logs interactively: stacked time series with a shared crosshair,
X-vs-Y scatter, multi-drive comparison, health trends, a virtual dyno, and ECU-style 3-axis maps. It runs on your machine and
reads the CSVs straight from `logs/` and `data/`. Nothing is uploaded.

## Run it

```
pip install -r carpi_app/requirements.txt
python -m carpi_app            # or double-click analyzer.bat
```

It scans `logs/` and `data/` (including subfolders), then opens http://127.0.0.1:8050.
Options: `--logs D:\some\folder` (repeatable), `--port 8060`, `--no-browser`, `--debug` (reloads when you edit code).
After copying new logs over from the Pi, click **Rescan log folders**. Only new or changed files get parsed.
Identical copies of a file in two folders are only listed once.

## The sidebar (applies to every tab)

- **Drives**: pick any number. `?` after a start time means the Pi clock never synced on that drive, so the time is a guess.
- **Filters**: tick to keep only matching rows (they combine with AND). Examples: Warm + Closed loop + Idle for idle trims, or Under boost + Exclude DSG shifts for timing/lambda under load.
- **Query**: any pandas condition on any column, applied on Enter. Examples: `rpm > 3000 and coolant_c >= 80`, `abs(lambda_err) > 0.05`, `iat_c.between(30, 45)`.

## Tabs

| Tab | What it's for |
|---|---|
| **Time series** | One drive, any channels stacked with one shared zoom (scroll, drag or double-click) and a crosshair across all panels. Related channels share a panel (λ act/cmd, trims, temps…). The **Events** table lists detected moments (hard accelerations, timing dips under boost, lean under boost, low voltage, high trims, long idles, peak boost, DSG shifts). Click a row to zoom to it. |
| **X vs Y** | Any channel against any other across all selected drives, coloured by drive, tag or a third channel. Turn on *Density* for big selections and *Binned median line* to compare trends. **Click a point to jump to that moment in the time series.** |
| **Compare drives** | *Trend per drive* (e.g. median idle trim per drive over time, coloured by tag), *Distribution per drive* (box plots), *Histogram per tag* (baseline vs post-repair), *Overlay traces*. |
| **Health** | Every drive, one number each: cold-start warm-up time, charging voltage, idle fuel trim, rear O2 trim (catalyst) and misfires. The grey band is where most drives fell before the latest 5 (the car's own normal), and a verdict says whether the latest 5 have moved more than drive-to-drive scatter explains. Ignores the sidebar's drive picks. Click a point to open that drive. The math is `health.py`, shared with the public viewer. |
| **Dyno** | Estimated engine hp and lb-ft against rpm for every full-throttle pull in the selected drives (2+ s in one gear across 1,500+ rpm; in D the gearbox upshifts too early, so use S or the paddles). Colour by tag to compare before and after. The assumptions (weight, drag, drivetrain loss, SAE J1349 weather correction) are listed on the tab and in `dyno.py`. With the motion sensor fitted, a pull is measured from its forward g instead, which corrects for hills; the table shows the speed-only figure beside it as a check. Click a curve to open the pull. |
| **Points** | Each drive's points of interest, written by the Pi after every drive (`carpi_poi.py`, `logs/poi/`): warm-ups, 0–60 and other runs, full-throttle and redline pulls, hard braking, the battery at start, warnings. **Personal bests** over every drive on top, then the points of the drives picked in the sidebar. Click a row to open it in the time series. For drives that came to this PC without a file: `python carpi_poi.py --logs logs`. |
| **Route map** | The selected drives' routes from their GPS tracks (`logs/gps/`), coloured by any channel, with the points of interest as big dots; click the route or a dot to open that moment. **Street map** loads OpenStreetMap tiles for the area on screen; **Plain (offline)** draws the route on its own and sends nothing anywhere. On your PC: every track in full. In the public app: behind a password, only trimmed pieces (nothing within 2+ miles of any start or end, drives at least 3 days old), and only once it's set up ([data-sync.md](../docs/data-sync.md)). |
| **3-axis map** | Bins X and Y like an ECU table (e.g. rpm × load) and shows mean, median, max, p95 or count of Z in each cell, as a table or a 3D surface. Pick **Tag A and Tag B** to get an A − B difference map (e.g. timing after the tune minus baseline). |

## Extending it

Everything is a small registry, so new analyses never touch the core:

| Add… | Where | How |
|---|---|---|
| A derived channel | `channels.py` | function + `@derived("name", "Label", "unit")`. It appears in every dropdown. |
| A sidebar filter | `filters.py` | function returning a True/False Series + `@row_filter("key", "Label")` |
| An event detector | `events.py` | function returning `Event`s + `@detector("kind", "Label")`. Use `spans()` to turn a mask into events. |
| A whole new tab | `views/yourview.py` | subclass `View`, decorate with `@register`, add the module name to the list at the bottom of `views/__init__.py`. `views/map3d.py` is a complete example. `local_only = True` keeps a tab out of the public app (`views/route.py`). |

Tabs get data through `store.frames(drive_ids, filter_keys, query, columns=[...])`. That returns every selected
drive stacked into one DataFrame with `drive`, `tag` and `elapsed_s` columns, already filtered. To make clicks in
your tab open the time series at that moment, write `{"drive": id, "t0": seconds, "t1": seconds}` to the
`JUMP` store (see `views/scatter.py`).

Tests: `python -m pytest carpi_app/tests -q`

## Notes specific to this car

- The `gear` channel comes from rpm per km/h, matched to this car's measured ratios (`GEARS` in `dyno.py`:
  6th 19.0 … 2nd 73.5). Use it in queries, e.g. `gear == 3 and pedal_pct >= 45`.

- The pedal PID reads about 14.5% at rest and only about 60% at the floor, so "hard throttle" means pedal ≥ 45% and throttle ≥ 75%.
  The values are `HARD_PEDAL` / `HARD_THROTTLE` in `events.py`.
- DSG upshifts under load cut timing to about −25° and spike lambda for ~0.3 s. `shift_mask()` finds these moments,
  the timing-dip and lean-under-boost detectors ignore them, and the *Exclude DSG shift moments* filter removes them from charts.
- Charging voltage on this car is managed by the car itself ("smart charging"), so 12.5–13 V while cruising
  can be normal. The low-voltage event only fires after more than 60 s below 12.4 V.

## Putting it online (Render, free)

`deploy/publish.py` bundles the app and every unique drive into `deploy/build/site/` (Dockerfile + gunicorn,
read-only "public" mode) and pushes it to a separate GitHub repo that Render deploys from.

One-time setup:
1. Create an **empty** GitHub repo (no README), e.g. `carpi-live`.
2. `python deploy/publish.py render`, then paste the repo URL when asked. It's remembered in `deploy/build/.remote`.
3. On render.com (sign in with GitHub): **New > Blueprint**, pick the repo, **Apply**. `render.yaml` sets it up as a
   free Docker web service in Ohio. If Render asks for a card for the Blueprint, use
   **New > Web Service** instead: pick the repo, keep the Docker runtime and choose the **Free** instance type.

After that, `python deploy/publish.py render` after every batch of new logs. Render redeploys on its own
(3–5 min). Leave drives out with `--exclude "*2026-09-25*"`. `python deploy/publish.py build` builds without pushing.

How it stays usable on Render's free box (0.1 CPU, 512 MB, sleeps after 15 min idle):
- CSVs are parsed once during the Docker build (`python -m carpi_app.warm`), so startup only loads ready-made frames.
- Only the visible tab recomputes, and coming back to a tab with unchanged inputs costs nothing (`lazy_callback`).
- Figures send compact numeric arrays: box plots and histograms are computed on the server, and scatter is capped at 60k points.
- Dash/Plotly JavaScript comes from a CDN, not the tiny server.

I tested this at 0.1 CPU and 512 MB with all 28 drives: every interaction finished in about 3 s or less, with peak memory around 220 MB.
A first visit after the service has been asleep takes about a minute while Render wakes it.

Hugging Face also works (`python deploy/publish.py hf --repo NAME/carpi-analyzer`), but Docker Spaces need PRO since July 2026.

Public mode (`CARPI_PUBLIC=1`) hides the rescan button and local paths. The Route map appears there only
with `CARPI_TRACK_KEY`, `CARPI_ROUTE_PASSWORD` and a `tracks.enc` that opens (`deploy/route_setup.py`); each
login sends an alert to `CARPI_NTFY`. The Query box always uses
`safe_query.py`, a whitelist parser (columns, numbers, comparisons, and/or/not, arithmetic, `abs`,
`.between`, `.isna`), so nothing typed there can run code. Locally `python -m carpi_app` works as before.
