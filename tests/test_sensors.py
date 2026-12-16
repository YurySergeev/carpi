"""carpi_sensors.py: one row's GPS and motion values, the private track, and the drive's records."""
import calendar
import csv
from pathlib import Path

import pytest

import carpi_gps
import carpi_imu
import carpi_sensors as cs

DEC16 = calendar.timegm((2026, 12, 16, 15, 0, 0))


def test_no_column_holds_a_position():
    assert not any(cs.is_position(c) for c in cs.COLUMNS)
    assert all(cs.is_position(c) for c in ("lat", "lon", "gps_lat", "Latitude", "gps-longitude", "location"))
    assert not any(cs.is_position(c) for c in ("accel_side_g", "boost_act_kpa", "elapsed_s", "relative_load_pct"))
    assert cs.COLUMNS == cs.GPS_COLUMNS + cs.IMU_COLUMNS and len(set(cs.COLUMNS)) == len(cs.COLUMNS)
    assert cs.TRACK_COLUMNS == ["elapsed_s", "lat", "lon", "alt_m", "kph", "heading_deg", "sats", "hdop"]


def test_the_track_lives_under_gps_next_to_nothing_else():
    logs = Path("/home/carpi/carpi/logs")
    assert cs.track_path(logs, logs / "2026-12-16" / "drive-150000-2.csv") == \
        logs / "gps" / "2026-12-16" / "track-150000-2.csv"


def nmea(t_utc, lat=41.5, kph=36.0, sats=9, hdop=0.8, alt=300.0):
    hhmmss = "%02d%02d%05.2f" % time_parts(t_utc)
    g = __import__("time").gmtime(t_utc)
    lat_s = "%02d%07.4f" % (int(lat), (lat - int(lat)) * 60)
    rmc = f"GPRMC,{hhmmss},A,{lat_s},N,08130.0000,W,{kph / 1.852:.2f},90.0,{g.tm_mday:02d}{g.tm_mon:02d}{g.tm_year % 100:02d},,,A"
    gga = f"GPGGA,{hhmmss},{lat_s},N,08130.0000,W,1,{sats:02d},{hdop},{alt},M,-34.0,M,,"
    return [f"${b}*{carpi_gps.checksum(b)}" for b in (rmc, gga)]


def time_parts(t):
    g = __import__("time").gmtime(t)
    return g.tm_hour, g.tm_min, g.tm_sec + (t - int(t))


class FakeGPS:
    def __init__(self):
        self.tracker = carpi_gps.Tracker()
        self.stopped = False

    def fix_at(self, mono, utc, **kw):
        for line in nmea(utc, **kw):
            self.tracker.feed(line, mono)

    def stop(self):
        self.stopped = True


class FakeIMU:
    def __init__(self):
        self.samples, self.alive, self.stopped = [], True, False

    def take(self):
        out, self.samples = self.samples, []
        return out

    def ok(self, now=None):
        return self.alive

    def stop(self):
        self.stopped = True


class FakeClock:
    def __init__(self):
        self.gps_times, self.src = [], "none"

    def source(self):
        return self.src

    def from_gps(self, t):
        self.gps_times.append(t)
        self.src = "gps"
        return True

    def keep_rtc(self):
        pass


def aligned(tmp_path):
    a = carpi_imu.Aligner(tmp_path / "align.json")
    a.up, a.forward, a.g0, a.source = (0, 0, 1), (1, 0, 0), 1.0, "saved"
    return a


@pytest.fixture
def rig(tmp_path):
    gps, imu, clock = FakeGPS(), FakeIMU(), FakeClock()
    s = cs.Sensors(gps=gps, imu=imu, clock=clock, aligner=aligned(tmp_path))
    track = tmp_path / "logs" / "gps" / "2026-12-16" / "track-150000.csv"
    s.start_drive(track)
    return gps, imu, clock, s, track


def test_with_nothing_fitted_there_are_no_columns_and_no_values(tmp_path):
    s = cs.Sensors(gps=None, imu=None, clock=None, aligner=carpi_imu.Aligner(tmp_path / "a.json"))
    s.start_drive(tmp_path / "t.csv")
    assert s.columns() == [] and s.row(1.0, 1.0, 30) == {}
    s.end_drive()
    assert not (tmp_path / "t.csv").exists()
    assert s.summary() == {"gps": {"state": "none"}, "imu": {"state": "none"}, "clock": "none"}


def test_a_dead_motion_sensor_adds_no_columns(rig):
    gps, imu, clock, s, _ = rig
    imu.alive = False
    assert s.columns() == cs.GPS_COLUMNS


def test_gps_values_come_from_a_fresh_fix_only(rig):
    gps, imu, clock, s, _ = rig
    assert s.row(10.0, 1.0, 30) == {}                        # no fix yet: nothing (and no motion samples)
    gps.fix_at(10.0, DEC16, kph=36.0, sats=9, hdop=0.8, alt=300.0)
    r = s.row(10.1, 1.1, 30)
    assert r == {"gps_speed_kph": 36.0, "gps_alt_m": 300.0, "gps_heading_deg": 90.0, "gps_sats": 9, "gps_hdop": 0.8}
    assert "gps_speed_kph" not in s.row(11.0, 2.0, 30)       # 1 s old: stale


def test_the_track_gets_one_row_a_second_and_only_with_a_fix(rig):
    gps, imu, clock, s, track = rig
    s.row(9.0, 0.5, 0)
    assert not track.exists()                                 # created at the first fix
    for k in range(25):                                       # 2.5 s of 10 Hz fixes
        gps.fix_at(10.0 + k / 10, DEC16 + k / 10, lat=41.5 + k * 1e-5)
        s.row(10.0 + k / 10 + 0.01, 1.0 + k / 10, 36)
    s.end_drive()
    rows = list(csv.DictReader(open(track, newline="")))
    assert [float(r["elapsed_s"]) for r in rows] == [1.0, 2.0, 3.0]
    assert float(rows[0]["lat"]) == pytest.approx(41.5) and float(rows[0]["lon"]) == pytest.approx(-81.5)
    assert list(rows[0]) == cs.TRACK_COLUMNS
    meta = s.gps_meta()
    assert meta["first_fix_s"] == 1.0 and meta["sats_max"] == 9 and meta["hdop_median"] == 0.8
    assert meta["fix_pct"] == pytest.approx(100 * 25 / 26, abs=0.1)


def test_the_first_fix_sets_the_clock_once_a_second_at_most(rig):
    gps, imu, clock, s, _ = rig
    gps.fix_at(10.0, DEC16)
    s.row(10.2, 1.0, 0)
    assert clock.gps_times == [pytest.approx(DEC16 + 0.2)]    # the fix's time, carried forward to now
    gps.fix_at(10.3, DEC16 + 0.3)
    s.row(10.35, 1.1, 0)
    assert len(clock.gps_times) == 1


def test_motion_values_are_the_rows_average_and_peak(rig):
    gps, imu, clock, s, _ = rig
    imu.samples = [(0.10, 0.00, 1.0, 0, 0, 5.0), (0.30, 0.40, 1.0, 0, 0, 5.0)]
    r = s.row(10.0, 1.0, 30)
    assert r["accel_fwd_g"] == 0.2 and r["accel_side_g"] == 0.2 and r["accel_up_g"] == 0.0
    assert r["accel_peak_g"] == 0.5 and r["yaw_dps"] == 5.0
    assert (r["imu_x_g"], r["imu_y_g"], r["imu_z_g"], r["imu_gz_dps"]) == (0.2, 0.2, 1.0, 5.0)


def test_before_alignment_only_the_raw_motion_columns_are_filled(tmp_path):
    imu = FakeIMU()
    s = cs.Sensors(gps=None, imu=imu, clock=None, aligner=carpi_imu.Aligner(tmp_path / "a.json"))
    s.start_drive(tmp_path / "t.csv")
    imu.samples = [(0.1, 0.2, 0.97, 1, 2, 3)]
    r = s.row(1.0, 1.0, 0)
    assert set(r) == {"imu_x_g", "imu_y_g", "imu_z_g", "imu_gx_dps", "imu_gy_dps", "imu_gz_dps"}


def test_the_aligner_is_fed_a_second_of_speed_change(tmp_path):
    imu = FakeIMU()
    a = carpi_imu.Aligner(tmp_path / "a.json")
    s = cs.Sensors(gps=None, imu=imu, clock=None, aligner=a)
    s.start_drive(tmp_path / "t.csv")
    t, kph = 0.0, 0.0
    for _ in range(40):                                       # stopped: learns up
        imu.samples = [(0.0, 0.0, 1.0, 0, 0, 0)] * 13
        s.row(t, t, 0)
        t += 0.13
    for _ in range(60):                                       # +2 m/s^2 along the sensor's y axis
        kph += 2.0 * 0.13 * 3.6
        imu.samples = [(0.0, 2.0 / 9.80665, 1.0, 0, 0, 0)] * 13
        s.row(t, t, int(kph))                                 # whole km/h, like the car
        t += 0.13
    assert a.aligned and a.forward == pytest.approx((0, 1, 0), abs=0.02)
    assert s.imu_meta()["aligned"] and s.imu_meta()["aligned_at_s"] is not None


def test_summary_states(rig):
    gps, imu, clock, s, _ = rig
    assert s.summary(5.0) == {"gps": {"state": "none"}, "imu": {"state": "aligned"}, "clock": "none"}
    gps.fix_at(5.0, DEC16, sats=7, hdop=1.1)
    assert s.summary(5.1)["gps"] == {"state": "fix", "sats": 7, "hdop": 1.1}


def test_close_stops_the_readers(rig):
    gps, imu, clock, s, _ = rig
    s.close()
    assert gps.stopped and imu.stopped
