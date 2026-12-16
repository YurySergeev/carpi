# Data format

Each drive produces two files in a folder for its day, named after the drive's start time: `~/carpi/logs/2026-09-26/drive-231349.csv` and `.json`. The date and time come from the Pi's clock, which has no battery-backed RTC, so they can be off until the Pi syncs over the internet (`clock_ok`).

## `drive-HHMMSS.csv`

One row per poll loop. Which columns exist, and how often each is filled, depends on the drive's preset ([phone-config.md](phone-config.md)). Values at the preset's top weight appear in every row. The others are blank on the rows where they weren't read (`df.ffill()` fills them).

With the default preset, which matches every drive logged before presets existed (plus `purge_pct` and `fuel_status` from Dec 2026), that's about 7.7 rows/s on this car. The "fast" columns below appear in every row. The "slow" ones rotate, so each refreshes about every 1.6 s.

| Column | PID | Decoding (A, B, … = data bytes) | Unit | Rate (default preset) |
| --- | --- | --- | --- | --- |
| `time` | — | Pi wall clock | ISO 8601 | every row |
| `elapsed_s` | — | monotonic seconds since the drive started | s | every row |
| `clock_ok` | — | 1 once the clock can be trusted: synced over the internet, or set from the phone page | 0/1 | every row |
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

The Pi has no real-time clock, so `time` can be wrong until NTP syncs. Use `elapsed_s` for analysis and `clock_ok` to know when `time` is trustworthy.

## `drive-HHMMSS.json`

Written when the drive starts:

- `start`, `tag`, `request_id`, `supported_pids`
- `utc_offset`: how far the Pi's local time was from UTC when the drive started (`-05:00`), so `start` and `time` can be converted after a trip to another time zone. If daylight saving starts or ends mid-drive, `time` jumps an hour; `elapsed_s` doesn't.
- `preset` (`id` and `name`), and `weights`: PID → weight for the values actually logged
- `fast_pids`: values at the top weight, read every row. `slow_pids`: the rest.
- `follows`: only on a file started by a mid-drive preset change. It names the file before it (`2026-10-06/drive-171502.csv`).
- `publish`: only when it's `false`. **Publish new drives** was off on the phone page at some point during the drive, so the drive is backed up but left off the public analyzer. It's written as soon as the switch goes off and stays even if it's switched back on. Adding it by hand to a drive's `.json` in the private data repo hides a drive that's already public ([data-sync.md](data-sync.md)).

Refreshed every 30 s: `rows`, `duration_s`, `complete`. `"complete": false` means power was cut before the drive ended cleanly.

Written once if the clock becomes trustworthy mid-drive (the phone set it, or NTP synced): `start_corrected`, the drive's real start time. The file name keeps the original, possibly wrong, time.

Written at a clean end: `end`, and `ended_by`. `ended_by` is `engine_off` (normal), `preset_change` (a new file follows), or `stopped` (the service was stopped).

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
