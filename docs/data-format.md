# Data format

Each drive produces two files in a folder for its day, named after the drive's start time: `~/carpi/logs/2026-09-26/drive-231349.csv` and `.json`. A third, its points of interest, goes in a folder of its own: `~/carpi/logs/poi/2026-09-26/drive-231349.json` ([below](#poidrive-hhmmssjson-points-of-interest)). With the GPS plugged in, a fourth holds its positions: `~/carpi/logs/gps/2026-09-26/track-231349.csv` ([below](#gpstrack-hhmmsscsv-the-private-gps-track)). The date and time come from the Pi's clock. Without the PiRTC clock chip they can be off until the Pi syncs over the internet or gets a GPS fix (`clock_ok`).

## `drive-HHMMSS.csv`

One row per poll loop. Which columns exist, and how often each is filled, depends on the drive's preset ([phone-config.md](phone-config.md)). Values at the preset's top weight appear in every row. The others are blank on the rows where they weren't read (`df.ffill()` fills them).

With the default preset, which matches every drive logged before presets existed (plus `purge_pct` and `fuel_status` from Dec 2026), that was about 7.7 rows/s on this car, one value per request. From Dec 2026 the logger asks for up to six values per request (the drive's `per_request`) and allows up to 20 rows/s: about 11 rows/s with the engine running (the engine answers more slowly then), 20 with the ignition on and the engine off. The "fast" columns below appear in every row. The "slow" ones rotate, so each refreshes once every 12 rows.

| Column | PID | Decoding (A, B, … = data bytes) | Unit | Rate (default preset) |
| --- | --- | --- | --- | --- |
| `time` | — | Pi wall clock | ISO 8601 | every row |
| `elapsed_s` | — | monotonic seconds since the drive started | s | every row |
| `clock_ok` | — | 1 once the clock can be trusted: synced over the internet, set from the GPS or the phone page, or from a trusted PiRTC (the `.json`'s `clock` says which) | 0/1 | every row |
| `rpm` | 0x0C | (256A+B)/4 | rpm | fast |
| `map_kpa` | 0x0B | A | kPa abs | fast |
| `boost_act_kpa` | 0x70 | (256D+E)/32, multi-frame | kPa abs | fast |
| `boost_cmd_kpa` | 0x70 | (256B+C)/32 | kPa abs | fast (not reported by this ECU) |
| `load_pct` | 0x04 | A·100/255 | % | fast |
| `timing_deg` | 0x0E | A/2 − 64 | ° BTDC | fast |
| `stft_pct` | 0x06 | (A−128)·100/128 | % | fast |
| `lambda` | 0x34 | (256A+B)·2/65536 | λ | fast |
| `o2s1_ma` | 0x34 | (256C+D)/256 − 128 | mA | fast |
| `lambda_cmd` | 0x44 | (256A+B)·2/65536 | λ | fast |
| `rail_kpa` | 0x23 | (256A+B)·10 | kPa gauge | fast |
| `pedal_pct` | 0x49 | A·100/255 | % | fast |
| `throttle_pct` | 0x11 | A·100/255 | % | fast |
| `speed_kph` | 0x0D | A | km/h | fast |
| `coolant_c` | 0x05 | A − 40 | °C | slow |
| `iat_c` | 0x0F | A − 40 | °C | slow |
| `ltft_pct` | 0x07 | (A−128)·100/128 | % | slow |
| `volts` | 0x42 | (256A+B)/1000 | V | slow |
| `baro_kpa` | 0x33 | A | kPa | slow |
| `ambient_c` | 0x46 | A − 40 | °C | slow |
| `fuel_pct` | 0x2F | A·100/255 | % | slow |
| `cat_temp_c` | 0x3C | (256A+B)/10 − 40 | °C | slow |
| `o2s2_v` | 0x15 | A/200 | V | slow |
| `o2s2_trim_pct` | 0x15 | (B−128)·100/128 | % | slow (not used on this car) |
| `lt_o2s2_trim_pct` | 0x56 | (A−128)·100/128 | % | slow |
| `abs_load_pct` | 0x43 | (256A+B)·100/255 | % | slow |
| `run_time_s` | 0x1F | 256A+B | s | slow |
| `purge_pct` | 0x2E | A·100/255, commanded EVAP purge (Dec 2026 on) | % | slow |
| `fuel_status` | 0x03 | A, fuel system 1: 1 open loop (cold), 2 closed loop, 4 open loop (load or fuel cut), 8 open loop (fault), 16 closed loop with a fault; other values blank (Dec 2026 on) | code | slow |

Without the PiRTC, `time` can be wrong until NTP syncs or the GPS gets a fix. Use `elapsed_s` for analysis and `clock_ok` to know when `time` is trustworthy.

### GPS and motion-sensor columns (optional parts, Dec 2026 on)

Present only when the part was plugged in at the start of the drive ([how-it-works.md](how-it-works.md#gps-clock-chip-and-motion-sensor-optional)). A cell is blank when there was no reading for that row: no fix newer than half a second, or the motion sensor not yet aligned. **No column holds a position**; positions are only in the private track.

| Column | What | Unit |
| --- | --- | --- |
| `gps_speed_kph` | GPS speed (speedometers read a few percent high) | km/h |
| `gps_alt_m` | Altitude above sea level | m |
| `gps_heading_deg` | Direction of travel, 0 = north | ° |
| `gps_sats`, `gps_hdop` | Satellites in the fix, and its horizontal dilution (under 2 is good) | count, — |
| `accel_fwd_g` | Acceleration forward (braking is negative), averaged over the row; on a slope it includes gravity's share | g |
| `accel_side_g` | Acceleration to the left (turning left is positive) | g |
| `accel_up_g` | Vertical, with gravity taken out (bumps) | g |
| `accel_peak_g` | The highest horizontal g among the row's 100 Hz samples | g |
| `yaw_dps` | Turning rate, left positive | °/s |
| `imu_x_g`, `imu_y_g`, `imu_z_g`, `imu_gx_dps`, `imu_gy_dps`, `imu_gz_dps` | The sensor's own axes, averaged over the row, before alignment (recorded from the start, so early rows can be aligned later) | g, °/s |

## `drive-HHMMSS.json`

Written when the drive starts:

- `start`, `tag`, `request_id`, `supported_pids`
- `utc_offset`: how far the Pi's local time was from UTC when the drive started (`-05:00`), so `start` and `time` can be converted after a trip to another time zone. If daylight saving starts or ends mid-drive, `time` jumps an hour; `elapsed_s` doesn't.
- `preset` (`id` and `name`), and `weights`: PID → weight for the values actually logged
- `fast_pids`: values at the top weight, read every row. `slow_pids`: the rest.
- `follows`: only on a file that continues a drive: after a mid-drive preset change, or once the file before it reached 40 MB (`--part-mb`). It names the file before it (`2026-10-06/drive-171502.csv`).
- `per_request` (Dec 2026 on): how many values one request asked for, 6; 1 if the engine stopped answering several at once and the rest of the drive was read one value at a time. `batch_fallback_s`: when that happened, in seconds into the drive, else `null`.
- `publish`: only when it's `false`. **Publish new drives** was off on the phone page at some point during the drive, so the drive is backed up but left off the public analyzer. It's written as soon as the switch goes off and stays even if it's switched back on. Adding it by hand to a drive's `.json` in the private data repo hides a drive that's already public ([data-sync.md](data-sync.md)).

Refreshed every 30 s: `rows`, `duration_s`, `complete`. `"complete": false` means power was cut before the drive ended cleanly.

Written once if the clock becomes trustworthy mid-drive (the phone set it, or NTP synced): `start_corrected`, the drive's real start time. The file name keeps the original, possibly wrong, time.

Written at a clean end: `end`, and `ended_by`. `ended_by` is `engine_off` (normal), `preset_change` or `part_full` (a new file follows), or `stopped` (the service was stopped).

Refreshed every 30 s (drives from Dec 2026 on): `pi`, the Pi's own health over the drive. Each field is `null` when it couldn't be read.

- `logger_up_s`: how long after the kernel started the logger was ready (the boot time a drive's start can miss).
- `drive_start_s`: how long after the kernel started this drive began recording.
- `power_flags`: what the Pi's firmware has flagged since boot: `under-voltage`, `clock capped`, `throttled`, `soft temperature limit`. `[]` is clean. The flags stay set once raised, so a dip between readings still shows.
- `under_voltage_first_s`: the drive's `elapsed_s` when under-voltage first showed; `0` if it was already flagged when the drive started.
- `cpu_temp_max_c`: the highest CPU temperature read (every 5 s).

The record is saved with the regular refresh, not the moment a flag appears: the supply sags as the ignition turns off, so an `under_voltage_first_s` in a drive's last seconds is that sag, not a problem while driving.

Read at the drive's start and every 60 s, refreshed with the `.json` (drives from Dec 2026 on): `car`, the car's own health. Read-only requests only: Mode 01, Mode 03 and 07 (codes), plus Mode 06 `A0` and `A2`–`A5`. Any field the engine didn't answer is `null`.

- `mil`: the check-engine light is on. `dtc_count`: how many trouble codes are stored (not which; CarPi doesn't read codes).
- `ready`: readiness monitors since codes were last cleared (PID 01), `{monitor: complete}` for the monitors this engine has: `misfire`, `fuel_system`, `components`, `catalyst`, `heated_catalyst`, `evap`, `secondary_air`, `ac`, `o2_sensor`, `o2_heater`, `egr_vvt`. `this_drive`: the same for this drive cycle (PID 41).
- `km_since_cleared` (PID 31), `warmups_since_cleared` (PID 30), `km_with_mil` (PID 21).
- `codes`, `pending`: the trouble codes themselves (`["P0171"]`), stored (Mode 03) and pending (Mode 07, one drive cycle before a code is stored). Read at the start, whenever `dtc_count` changes, and every 5 minutes. Read-only: CarPi never clears codes.
- `misfires`: Mode 06 misfire counts per cylinder, `{"this_cycle": [...], "avg_10": [...]}`: this (or the last) driving cycle, and the average of the last 10. `null` if the engine doesn't answer Mode 06; the logger then stops asking for that drive.

Written at the start and refreshed with the `.json` (Dec 2026 on):

- `clock`: where the Pi's time came from: `ntp` (the internet), `gps`, `phone`, `rtc` (the PiRTC chip, set earlier from one of those), or `none`.
- `gps` (GPS plugged in): `first_fix_s` (when the drive first had a fix; `null` if never), `fix_pct` (share of rows with one), `sats_max`, `hdop_median`.
- `imu` (motion sensor plugged in): `aligned`, `aligned_at_s` (`null` if it came aligned from an earlier drive), `up` and `forward` (unit vectors in the sensor's own axes), `source` (`saved`, `this drive`, or `null` while still aligning).

## `poi/…/drive-HHMMSS.json`: points of interest

Written on the Pi by `carpi_poi.py` (run by the Bluetooth service's background worker) once a drive is over, and uploaded with the drives. The car's USB power dies at ignition-off, so this usually happens early in the next drive, at low priority: the drive just before the current one first, then any older drive without a file, one every 20 s while driving. On a PC, `python carpi_poi.py --logs logs` writes them for every drive in `logs/` (`--force` redoes them). A file is redone when its drive's `.csv` or `.json` changes, or when `carpi_poi.VERSION` goes up.

`{"version": 3, "drive": "2026-09-26/drive-231349", "trip": {...}, "points": [...]}`, or `{"version", "drive", "error"}` when the drive can't be read. Times are seconds into the drive (`elapsed_s`), never a time of day.

`trip`: `duration_s`, `running_s`, `moving_s`, `idle_s`, `efficiency_pct` (moving share of moving + idling, as Bouncie defines it), `distance_km`, `stops`, `avg_moving_kph`, `top_speed_kph`, `max_rpm`, `full_throttle_s`, `rapid_accels` and `hard_brakes` (speed up or down by 8 mph within about a second), `fuel_l` (an estimate from absolute load, SAE J1979 PID 43: air g/s = load × 1.184 g/L × 1.984 L × rpm / 120, fuel = air / (14.7 × commanded λ), nothing while the engine cuts fuel; within about 10 % of the EPA figures on this car), `start_coolant_c`, `ambient_c`, `iat_rise_c` (intake over ambient under boost). With the GPS (version 2; `null` without it): `climb_m` (metres climbed, ignoring the GPS's wander of a metre or two), `alt_min_m`, `alt_max_m`, `speedo_error_pct` (the speedometer against GPS speed at a steady 50 km/h or more; positive reads high), `gps_fix_pct`.

Each point: `kind`, `level` (`info`, `warn`, `crit`), `t0`, `t1` (seconds; `null` for the drive as a whole), `text`, and `v`, its values:

| `kind` | When | `v` |
| --- | --- | --- |
| `warmup` | A cold start (coolant ≤ 40 °C): minutes to 80 °C, or "didn't reach 80 °C" | `reached`, `minutes`, `idle_min`, `fast_idle_s`, `start_c`, `end_c`, `ambient_c`, `km` |
| `battery` | Logging began before the crank: volts with the ignition on, and the dip while cranking (`warn` under 9.6 V) | `rest_v`, `crank_v` |
| `accel` | The drive's best 0–30, 0–60, 30–50, 50–70 mph, timed from the speed readings (every row, crossings interpolated: about ±0.1 s). Timed by GPS speed instead when the GPS covered the same run with a good fix (6+ satellites, HDOP ≤ 2.5, a reading at least every half second) and its speed followed the car's all through it (within 5 km/h or 8 %, the same time behind, up to 1.5 s; from version 3): `source` `gps`, and "(GPS)" in the text | `from_mph`, `to_mph`, `s`, `pedal_max`, `full_throttle`, `source` (`obd` or `gps`) |
| `distance` | The drive's best ⅛ and ¼ mile from a stop, at full throttle (by GPS when it can, as above) | `miles`, `s`, `trap_mph`, `full_throttle`, `source` |
| `pull` | Each full-throttle stretch (the analyzer's "Hard acceleration"); a redline pull reaches 6,000 rpm | `gears`, `rpm_start`, `rpm_max`, `mph_start`, `mph_end`, `peak_psi`, `peak_rpm`, `spool_s` (to 90 % of the pull's peak boost), `min_timing`, `min_lambda` (shifts excluded), `max_iat_c`, `redline` |
| `hard_brake` | Slowing by 8 mph a second or more. With the motion sensor recording, braking of 0.36 g or more over half a second instead. From version 3, motion-sensor readings count only where the sensor agreed with the car's own acceleration (from its speed, over a second) within 0.15 g for 3/4 of its readings within 1.5 s; elsewhere the speed readings decide | `from_mph`, `to_mph`, `peak_g`, `source` (`speed` or `imu`) |
| `g_peak` | Motion sensor: the drive's hardest braking, acceleration and cornering (each over half a second) and its biggest bump (one row), if 0.1 g or more, from readings that agreed with the car (as above) | `what` (`braking`, `launch`, `cornering`, `bump`), `g`, `mph` |
| `top_speed`, `peak_boost` | The drive's highest | `mph`, `kph` / `psi`, `rpm` |
| `timing_dip`, `lean_boost`, `low_volts`, `high_trim`, `long_idle` | The analyzer's warnings (`carpi_stats.py`, same rules as `carpi_app/events.py`) | |
| `codes`, `misfires`, `power` | From the drive's `.json`: trouble codes (`crit` with the check-engine light on), misfires this cycle, the Pi's under-voltage | `stored`, `pending`, `mil` / `this_cycle` |

The phone's Analysis tab shows them for a saved drive (request `poi`, protocol 7), and the analyzer's **Points** tab lists them with personal bests over every drive.

## `gps/…/track-HHMMSS.csv`: the private GPS track

Written by the logger while the drive is recorded, one row a second while the GPS has a fix (no fix all drive, no file). It's the only file with positions. It uploads to the private `carpi-data` repo with its drive, and stops there: the public analyzer and viewer never read `gps/`, and the upload check allows positions nowhere else ([data-sync.md](data-sync.md)). The analyzer on your own PC draws it in its **Route map** tab.

| Column | What | Unit |
| --- | --- | --- |
| `elapsed_s` | Seconds since the drive started, the same clock as the drive's CSV | s |
| `lat`, `lon` | Position (WGS 84), 6 decimals (about 0.1 m) | ° |
| `alt_m`, `kph`, `heading_deg`, `sats`, `hdop` | As in the drive's GPS columns | |

## Tags

Put one word in `~/carpi/tag.txt` (for example `baseline`, `post-pcv`, `stage1`). Every drive after that carries it in its metadata, which is how before/after groups get compared.

## Handy conversions

- Boost in psi = (`boost_act_kpa` − `baro_kpa`) / 6.895
- °F = °C × 1.8 + 32
- mph = km/h × 0.621

```python
import pandas as pd

df = pd.read_csv("data/drive-2026-09-25_203526.csv").ffill()  # the sample drive in this repo
df["boost_psi"] = (df["boost_act_kpa"] - df["baro_kpa"]) / 6.895
df["fuel_trim_pct"] = df["stft_pct"] + df["ltft_pct"]
```
