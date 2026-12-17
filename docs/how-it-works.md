# How it works

## Why listening isn't enough

On the Audi's MQB platform, the J533 gateway keeps powertrain traffic off the OBD port. A passive `candump` with the engine running sees exactly one frame, the gateway's keep-alive:

```
(1783030596.181238) can0 17F00010#2010000000000000   # ~2 Hz, identical every time
```

So CarPi asks for every value it needs. A real exchange from the car:

| Step | CAN ID | Data | Meaning |
| --- | --- | --- | --- |
| Request | `0x7E0` | `02 01 0C 55 55 55 55 55` | Mode 01, PID `0x0C` (RPM), padded to 8 bytes |
| Reply | `0x7E8` | `04 41 0C 0C 77 …` | `0x0C77` / 4 = 797.75 rpm |

If the engine doesn't answer on its physical address (`0x7E0`), the logger falls back to the functional broadcast ID `0x7DF`.

## Multi-frame replies (ISO-TP)

Boost pressure (PID `0x70`) comes back as 12 bytes, too long for one CAN frame. The ECU sends a First Frame, CarPi answers with a Flow Control frame (`30 00 05`: send everything, 5 ms apart), and the ECU sends Consecutive Frames. The reassembly is about 20 lines in `Engine._receive()`, so `python-can` stays the only dependency. `Engine.request()` (OBD-II Mode 01 and 06), `Engine.read_codes()` (Modes 03 and 07) and `Engine.read_did()` (UDS `0x22`, below) all use it.

## Data path

```mermaid
flowchart LR
    ECU["Engine ECU<br/>J623"] <-->|powertrain CAN| GW["Gateway<br/>J533"]
    GW <-->|diagnostic CAN, 500 kbps| OBD["OBD-II port"]
    OBD <-->|pins 6 and 14| HAT["CAN HAT<br/>MCP2515"]
    HAT <-->|SPI0, IRQ GPIO 25| PI["Raspberry Pi 4<br/>carpi_logger.py"]
    GPS["USB GPS<br/>(optional)"] -->|NMEA, 10 fixes/s| PI
    IMU["MPU-6050<br/>I2C bus 6 (optional)"] -->|100 samples/s| PI
    RTC["PiRTC<br/>I2C bus 1 (optional)"] <-->|the time| PI
    PI -->|one CSV + JSON per drive,<br/>private GPS track| SD[("SD card<br/>~/carpi/logs")]
    PI -->|status.json, live.json<br/>(RAM)| BLE["carpi_ble.py"]
    BLE <-->|Bluetooth LE| PHONE["Phone<br/>web/config page"]
    PHONE -->|preset, tag, upload settings| BLE
    BLE -->|active_preset.json, tag.txt, upload.json| PI
    SD -->|carpi_sync.py: git push<br/>finished drives, any internet| DATA[("GitHub carpi-data<br/>(private)")]
    DATA -->|Action: safety check,<br/>publish.py render| LIVE["carpi-live → Render<br/>public analyzer"]
    DATA -->|git pull| PC["PC<br/>analyzer, reports, viewer"]
```

The phone never talks to the car. `carpi_ble.py` only reads the logger's status files and writes the preset, tag and upload-settings files the logger and `carpi_sync.py` read. See [phone-config.md](phone-config.md). The upload side, its keys and its safety check are in [data-sync.md](data-sync.md). The Analysis tab reads the drive files too: `carpi_drives.py`, in the Bluetooth service, follows the CSV the logger is writing and runs `carpi_stats.py` on it (and on a saved drive when the phone asks), so the logger does no extra work.

## Logger states

```mermaid
stateDiagram-v2
    [*] --> Waiting
    Waiting --> Detecting: bus traffic seen (gateway keep-alive)
    Detecting --> Logging: engine answers PID 0x00
    Detecting --> Waiting: ~2 min without an answer, silent until the bus sleeps
    Logging --> Logging: preset changed (file closed, new file started)
    Logging --> Ended: 8 s without a reply (ignition off)
    Ended --> Detecting: CSV and JSON closed
```

- **Waiting:** listen only. Kernel-level CAN filters pass only engine replies (`0x7E8`) and the gateway keep-alive. Nothing is transmitted while the car is asleep, so the Pi can't wake it or drain the battery.
- **Detecting:** a `PID 0x00` request every 3 s, for at most ~2 minutes per bus wake-up.
- **Logging:** read the ECU's supported-PID bitmaps, then poll the values in the active preset, capped at 20 rows/s (`--hz`). A row's values go out up to six per request (SAE J1979 allows six on CAN; this engine answers them in one reply): at the start of each drive the logger reads each value once alone to learn how long its answer is, then splits each reply by those lengths (`RowReader`). A request that comes back empty, refused or incomplete is reread one value at a time; three in a row and the rest of the drive goes one at a time (`per_request` 1 in the `.json`). A file that reaches 40 MB (`--part-mb`) ends and the drive goes on in a new one that `follows` it. Each value has a weight; values at the preset's top weight are read on every row, half the top weight every other row, and so on (`carpi_presets.Schedule`). The built-in default reproduces the original setup: 12 values on every row and 12 taking turns, one per row. Every second the logger checks whether the phone picked a different preset; if so, it closes the file and starts a new one. It also checks whether publishing was switched off, and if so marks the drive private (`"publish": false`).
- **Ended:** final `fsync`, and the metadata is marked complete.

## Surviving power cuts

The car's USB port drops power the moment the ignition turns off, so the logger assumes it can die at any time:

- the CSV is line-buffered and `fsync`ed every 5 s,
- the JSON metadata is written to a temp file and atomically renamed, every 30 s,
- a drive that never closed cleanly keeps `"complete": false`,
- a new drive never overwrites an old one, even when the clock repeats after a reboot (`-2`, `-3`… suffixes, files opened in exclusive mode).

At most about 5 s of data is lost per cut.

## GPS, clock chip and motion sensor (optional)

Three small parts add what the car can't report. Each is optional: with none plugged in, a drive is exactly what it was before. Wiring and setup are in [pi-setup](../pi-setup/README.md).

- **GPS** (Adafruit Ultimate GPS with USB): `carpi_gps.py` reads it straight from the serial port (no `gpsd`), sets it to 10 fixes a second, checks every sentence's checksum, and keeps the latest fix. Each row gets GPS speed, altitude, heading, satellites and HDOP. **The position goes only into the drive's private track** (`logs/gps/<day>/track-HHMMSS.csv`, one row a second). The drive CSV never holds one, and the upload check refuses any file that tries ([data-sync.md](data-sync.md)).
- **Motion sensor** (MPU-6050): `carpi_imu.py` reads it 100 times a second over I2C; each row gets the average and the peak since the row before. It can be mounted any way round: it learns "down" from gravity while the car is stopped, and "forward" from the first few seconds of speeding up or braking in a straight line (matched against the car's own speed). It keeps that in `~/carpi/imu_alignment.json` and checks it again each drive, so moving the sensor is noticed and learned again. Until it's aligned, only its raw axes are recorded.
- **Clock** (`carpi_clock.py`): the Pi 4 has no clock of its own. At start-up the logger takes the time from the PiRTC chip, but only if CarPi itself last set the chip from a good source (`~/carpi/rtc.json`), and the time is plausible. When the internet hasn't set the time, the first good GPS fix does, once per boot. Whenever the time is good (internet, GPS or the phone), the logger writes it to the chip. The drive's `.json` says where its time came from (`"clock"`).

- **Buzzer** (Arduino Modulino Buzzer, chained off the motion sensor on bus 6): `carpi_beep.py`, run by the Bluetooth service because that keeps going when the logger can't. 1 short: ready; 2 short: recording; 5 quick: GPS fix and sensor aligned; 1 long every 2 minutes: a problem. Switched on and off from the phone ([phone-config.md](phone-config.md)).

`carpi_sensors.py` ties them together for the logger. Points of interest, the phone, the analyzer and the dyno use the new columns; see [data-format.md](data-format.md).

## VW-specific reads (UDS)

Some values, like oil temperature, aren't in standard OBD-II on this car. `Engine.read_did()` reads them with UDS ReadDataByIdentifier (service `0x22`): physical addressing, in the engine's current diagnostic session, with no session changes or security access. `0x22` can only read. If the engine refuses, it raises `NegativeResponse` with the reason. Identifiers get added one at a time, after they're confirmed on the car; the only one so far is the oil-temperature candidate `0x202F`, checked once with `probe_oil.py` ([phone-config.md](phone-config.md#oil-temperature-being-confirmed)).

## Files on the Pi

| Path | Written by | What |
| --- | --- | --- |
| `~/carpi/logs/YYYY-MM-DD/drive-HHMMSS.csv` + `.json` | logger | the drives ([data-format.md](data-format.md)) |
| `~/carpi/logs/gps/YYYY-MM-DD/track-HHMMSS.csv` | logger | a drive's GPS positions, once a second (private: only trimmed, encrypted pieces reach the password-protected public route map) |
| `~/carpi/logs/poi/YYYY-MM-DD/drive-HHMMSS.json` | Bluetooth service | a drive's points of interest (`carpi_poi.py`) |
| `~/carpi/tag.txt` | phone or you | one word copied into each new drive's metadata |
| `~/carpi/active_preset.json` | phone | the preset in use (none = the built-in default) |
| `~/carpi/presets/<id>.json` | phone | presets saved from the phone |
| `~/carpi/supported.json` | logger | which values the car answers to, so the phone can grey out the rest |
| `~/carpi/upload.json` | phone | `{auto, publish}`: the Uploads card's two switches (missing = both on) |
| `~/carpi/imu_alignment.json` | logger | how the motion sensor is mounted: "up" and "forward" in its own axes |
| `~/carpi/rtc.json` | logger | when CarPi last set the PiRTC, and from what (internet, GPS or phone) |
| `~/carpi/beep.json` | phone | `{on}`: the Beeps switch (missing = on) |
| `~/carpi/logs/.git` | `carpi_sync.py` | makes `logs` a checkout of the private `carpi-data` repo ([data-sync.md](data-sync.md)) |
| `~/.ssh/carpi_data`, `~/.ssh/known_hosts_github` | `carpi_sync.py --keygen` | the Pi's upload key (it can write `carpi-data` only) and GitHub's pinned host key |
| `~/carpi/probes/` | probes | `probe_addressing.py` and `probe_oil.py` results |
| `/run/carpi/status.json` | logger | state, current file, rows, request rate (RAM, every 2 s) |
| `/run/carpi/live.json` | logger | latest reading of every value, for the Live tab (RAM, every 0.5 s while logging) |
| `/run/carpi/clock_from_phone` | Bluetooth service | the phone page set the clock, so the logger's `clock_ok` is 1 (RAM) |
| `/run/carpi/clock_from_gps`, `clock_from_rtc` | logger | it set the clock from the GPS / the PiRTC this boot (RAM) |
| `/run/carpi/sync.json` | `carpi_sync.py` | the last upload's state, drives waiting, last error (RAM; ages counted from boot) |
| `/run/carpi/sync-now` | Bluetooth service | **Upload now**: `carpi-sync.path` sees it and starts a run, which deletes it |
| `/etc/polkit-1/rules.d/50-carpi.rules` | `pi-setup/install.sh` | lets the Bluetooth service manage Wi-Fi, shut down/restart and set the time zone, nothing else ([pi-setup](../pi-setup/README.md)) |
| `/etc/udev/rules.d/60-carpi-sensors.rules` | `pi-setup/install.sh` | names the GPS `/dev/carpi-gps`; lets the logger read the PiRTC |

Everything under `~/carpi` except the code is git-ignored, so `git pull` never touches it. `/run/carpi` is created by `carpi-logger.service` or `carpi-ble.service`, whichever starts first (`RuntimeDirectory=carpi`).

## Testing

The logger is tested against a simulated engine on a `python-can` virtual bus (`tests/`): a full drive with the multi-frame boost reply, preset changes mid-drive, a bad preset file, unsupported values, the live snapshot, and the UDS read (normal, refused, "response pending", multi-frame). The Bluetooth protocol, presets, Pi readings and uploads (against a local git repo standing in for GitHub) have their own tests there too. GitHub Actions runs them on every push (`.github/workflows/tests.yml`), alongside the viewer's tests (`pages.yml`). Run them locally with `python -m pytest tests -q`.
