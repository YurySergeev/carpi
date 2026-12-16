#!/usr/bin/env python3
"""
carpi_sensors.py - the GPS and the motion sensor, as the logger sees them: one row's values, the
drive's private track, and what goes in the drive's .json and the phone's status.

Standard library only. The logger owns one Sensors for the whole run (discover() finds what's
plugged in); each drive it calls start_drive() for the sensor columns, row() once per CSV row,
fsync() with the CSV, and end_drive(). Anything not fitted, unplugged or failing just leaves its
columns out (or empty): the drive is otherwise exactly what it would be without it.

Privacy: the position (lat/lon) goes only into the track file, logs/gps/<day>/track-HHMMSS.csv,
one row a second while there's a fix. COLUMNS, which the drive CSV and the upload check use, never
holds a position; deploy/check_drives.py refuses lat/lon anywhere but a track, and nothing that
publishes or shows drives reads the gps/ folder.
"""
import csv
import math
import os
import statistics
import time
from pathlib import Path

import carpi_gps
import carpi_imu

GPS_COLUMNS = ["gps_speed_kph", "gps_alt_m", "gps_heading_deg", "gps_sats", "gps_hdop"]
IMU_COLUMNS = ["accel_fwd_g", "accel_side_g", "accel_up_g", "accel_peak_g", "yaw_dps",   # car frame (left +), once aligned
               "imu_x_g", "imu_y_g", "imu_z_g", "imu_gx_dps", "imu_gy_dps", "imu_gz_dps"]   # the sensor's own axes
COLUMNS = GPS_COLUMNS + IMU_COLUMNS
TRACK_FOLDER = "gps"
TRACK_COLUMNS = ["elapsed_s", "lat", "lon", "alt_m", "kph", "heading_deg", "sats", "hdop"]
POSITION_WORDS = {"lat", "lon", "lng", "latitude", "longitude", "position", "location"}
IMU_BUS = 6
FIX_MAX_AGE = 0.5        # s: an older fix leaves the row's GPS cells empty
HALF = 0.5               # s: speed change measured from half a second before a row to half after


def is_position(column):
    """True for a column name that could hold a position ("lat", "gps_lon", "Latitude"...)."""
    return bool(set(column.lower().replace("-", "_").split("_")) & POSITION_WORDS)


def track_path(logs, csv_path):
    """logs/<day>/drive-HHMMSS.csv -> logs/gps/<day>/track-HHMMSS.csv"""
    csv_path = Path(csv_path)
    return Path(logs) / TRACK_FOLDER / csv_path.parent.name / (csv_path.stem.replace("drive-", "track-", 1) + ".csv")


def _r(x, n):
    return None if x is None else round(x, n)


class Sensors:
    def __init__(self, gps=None, imu=None, clock=None, aligner=None, find_gps=None):
        self.gps, self.imu, self.clock = gps, imu, clock
        self.aligner = aligner if aligner is not None else carpi_imu.Aligner(None)
        self.find_gps = find_gps                 # () -> a started GPS reader or None (a GPS plugged in later)
        self._clock_done, self._clock_try = False, -math.inf
        self._cols, self._track_path, self._track, self._writer = [], None, None, None
        self._hist = []

    # ---- per drive ----

    def columns(self):
        cols = list(GPS_COLUMNS) if self.gps is not None else []
        if self.imu is not None and self.imu.ok():
            cols += IMU_COLUMNS
        return cols

    def start_drive(self, track):
        """Begin a drive whose track would be `track`; returns its sensor columns (fixed for the drive)."""
        if self.gps is None and self.find_gps is not None:
            self.gps = self.find_gps()
        self._cols = self.columns()
        self._track_path, self._track, self._writer = Path(track), None, None
        self._rows = self._fix_rows = 0
        self._first_fix = self._sats_max = None
        self._hdops, self._last_second, self._hist = [], None, []
        if self.imu is not None:
            self.imu.take()                      # drop what piled up between drives
        return list(self._cols)

    def row(self, now, elapsed, kph):
        """This row's sensor values (only the drive's columns); writes the track; may set the clock."""
        out = {}
        self._rows += 1
        if self.gps is not None:
            fix = self.gps.tracker.latest(now, FIX_MAX_AGE)
            if fix:
                self._gps_row(out, fix, now, elapsed)
        if self.imu is not None:
            samples = self.imu.take()
            if samples:
                self._imu_row(out, samples, now, elapsed, kph)
        return {k: v for k, v in out.items() if k in self._cols and v is not None}

    def _gps_row(self, out, fix, now, elapsed):
        self._fix_rows += 1
        if self._first_fix is None:
            self._first_fix = round(elapsed, 2)
        if fix["sats"] is not None:
            self._sats_max = max(self._sats_max or 0, fix["sats"])
        out.update(gps_speed_kph=_r(fix["kph"], 1), gps_alt_m=_r(fix["alt_m"], 1),
                   gps_heading_deg=_r(fix["heading"], 1), gps_sats=fix["sats"], gps_hdop=fix["hdop"])
        second = int(elapsed)
        if second != self._last_second:
            self._last_second = second
            if fix["hdop"] is not None:
                self._hdops.append(fix["hdop"])
            self._track_row([round(elapsed, 2), round(fix["lat"], 6), round(fix["lon"], 6), _r(fix["alt_m"], 1),
                             _r(fix["kph"], 1), _r(fix["heading"], 1), fix["sats"], fix["hdop"]])
        if (self.clock is not None and not self._clock_done and fix["utc"] is not None
                and now - self._clock_try >= 1.0):
            self._clock_try = now
            self._clock_done = bool(self.clock.from_gps(fix["utc"] + (now - fix["t"])))

    def _track_row(self, values):
        if self._writer is None:
            if self._track is False:
                return                                        # couldn't open it this drive
            try:
                self._track_path.parent.mkdir(parents=True, exist_ok=True)
                self._track = open(self._track_path, "x", newline="", buffering=1)
            except OSError:
                self._track = False
                return
            self._writer = csv.writer(self._track)
            self._writer.writerow(TRACK_COLUMNS)
        self._writer.writerow(["" if v is None else v for v in values])

    def _imu_row(self, out, samples, now, elapsed, kph):
        n = len(samples)
        acc = tuple(sum(s[i] for s in samples) / n for i in range(3))
        gyro = tuple(sum(s[i] for s in samples) / n for i in range(3, 6))
        out.update(imu_x_g=round(acc[0], 3), imu_y_g=round(acc[1], 3), imu_z_g=round(acc[2], 3),
                   imu_gx_dps=round(gyro[0], 2), imu_gy_dps=round(gyro[1], 2), imu_gz_dps=round(gyro[2], 2))
        self._align(now, elapsed, kph, acc, gyro)
        car = self.aligner.to_car(acc)
        if car is not None:
            peak = 0.0
            for s in samples:
                long_, left, _ = self.aligner.to_car(s[:3])
                peak = max(peak, math.hypot(long_, left))
            out.update(accel_fwd_g=round(car[0], 3), accel_side_g=round(car[1], 3), accel_up_g=round(car[2], 3),
                       accel_peak_g=round(peak, 3), yaw_dps=round(self.aligner.yaw(gyro), 2))

    def _align(self, now, elapsed, kph, acc, gyro):
        """Feed the aligner each row half a second late, with the speed change measured across it
        (whole km/h from the car are too coarse for one row)."""
        h = self._hist
        dt = min(now - h[-1][0], 0.5) if h else 0.13
        h.append([now, elapsed, kph, acc, gyro, dt, False])
        for c in h:
            if c[6]:
                continue
            if now - c[0] < HALF:
                break
            before = min((r for r in h if r[0] <= c[0]), key=lambda r: abs(c[0] - HALF - r[0]))
            span = now - before[0]
            dvdt = None
            if kph is not None and before[2] is not None and span >= 0.6:
                dvdt = (kph - before[2]) / 3.6 / span
            self.aligner.feed(c[3], c[4], c[2], dvdt, c[5], t=round(c[1], 1))
            c[6] = True
        while h and h[0][6] and now - h[0][0] > 3 * HALF:
            h.pop(0)

    def fsync(self):
        if self._track:
            try:
                self._track.flush()
                os.fsync(self._track.fileno())
            except OSError:
                pass

    def end_drive(self):
        if self._track:
            self.fsync()
            self._track.close()
        self._track, self._writer = None, None

    # ---- records ----

    def gps_meta(self):
        return {"first_fix_s": self._first_fix,
                "fix_pct": round(100 * self._fix_rows / self._rows, 1) if self._rows else 0.0,
                "sats_max": self._sats_max,
                "hdop_median": round(statistics.median(self._hdops), 2) if self._hdops else None}

    def imu_meta(self):
        return self.aligner.meta()

    def meta(self):
        """The drive .json's sensor blocks, for what this drive records."""
        out = {"clock": self.clock.source() if self.clock is not None else "none"}
        if any(c in GPS_COLUMNS for c in self._cols):
            out["gps"] = self.gps_meta()
        if any(c in IMU_COLUMNS for c in self._cols):
            out["imu"] = self.imu_meta()
        return out

    def summary(self, now=None):
        """For the phone's status: the GPS's fix, the motion sensor's alignment, the clock's source."""
        now = time.monotonic() if now is None else now
        gps = {"state": "none"}
        if self.gps is not None:
            state, sats, hdop = self.gps.tracker.state(now)
            gps = {"state": state}
            if sats is not None:
                gps["sats"] = sats
            if hdop is not None:
                gps["hdop"] = hdop
        imu = "none"
        if self.imu is not None and self.imu.ok(now):
            imu = "aligned" if self.aligner.aligned else "aligning"
        return {"gps": gps, "imu": {"state": imu},
                "clock": self.clock.source() if self.clock is not None else "none"}

    def close(self):
        self.end_drive()
        for r in (self.gps, self.imu):
            if r is not None:
                r.stop()


def discover(clock=None, log=print):
    """A Sensors for whatever is plugged in: the GPS by its USB chip, the motion sensor on I2C bus 6."""
    def find_gps():
        port = carpi_gps.find_port()
        if port is None:
            return None
        reader = carpi_gps.Reader(port)
        reader.start()
        log(f"GPS found at {port}")
        return reader

    imu = None
    if Path(f"/dev/i2c-{IMU_BUS}").exists():
        imu = carpi_imu.Reader(IMU_BUS)
        imu.start()
    return Sensors(gps=find_gps(), imu=imu, clock=clock, aligner=carpi_imu.Aligner(), find_gps=find_gps)
