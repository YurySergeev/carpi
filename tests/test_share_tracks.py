"""deploy/share_tracks.py: which parts of the GPS tracks the public route map may show (password on
Yury's resume, so treat it as public), and blanking the columns that would give the hidden parts away."""
import math
import random
import sys
from datetime import date
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "deploy"))
import share_tracks as st  # noqa: E402

HOME = (41.5, -81.5)
MILE = 1609.344


def miles(a, b):
    """Great-circle distance in miles."""
    (la1, lo1), (la2, lo2) = [(math.radians(x), math.radians(y)) for x, y in (a, b)]
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 2 * 6371008.8 * math.asin(math.sqrt(h)) / MILE


def drive(start=HOME, seconds=600, mps=20.0, east=True, t0=0.0):
    """A straight drive at a steady speed, one fix a second: [(t, lat, lon)]."""
    lat, lon = start
    out = []
    for s in range(seconds + 1):
        d = s * mps
        if east:
            out.append((t0 + s, lat, lon + d / (111_320 * math.cos(math.radians(lat)))))
        else:
            out.append((t0 + s, lat + d / 111_320, lon))
    return out


def write_track(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("elapsed_s,lat,lon,alt_m,kph,heading_deg,sats,hdop\n" + "".join(
        f"{t:.2f},{la:.6f},{lo:.6f},300,72,90,9,0.8\n" for t, la, lo in rows))
    return path


# ---------- the grid ----------

def test_a_square_is_a_little_over_a_mile():
    assert 1.0 <= miles((41.5, 0.0), (41.5 + st.LAT_STEP, 0.0)) <= 1.02
    assert 1.0 <= miles((50.0, 0.0), (50.0, st.LON_STEP)) <= 1.02                  # a mile wide at 50° N
    assert miles((41.5, 0.0), (41.5, st.LON_STEP)) > 1.15                          # wider in Ohio
    assert st.square(0.0, 0.0) == (0, 0) and st.square(-1e-9, -1e-9) == (-1, -1)    # floor, not round


@pytest.mark.parametrize("lat", [25.0, 41.5, 49.9])
def test_nothing_within_2_miles_of_a_start_or_end_shows(lat):
    home = (lat, -81.5)
    hidden = st.hidden_squares([drive(home, seconds=30)])
    rnd = random.Random(7)
    for _ in range(4000):
        r, a = rnd.uniform(0, 2.0) * MILE, rnd.uniform(0, 2 * math.pi)
        p = (home[0] + r * math.sin(a) / 111_320, home[1] + r * math.cos(a) / (111_320 * math.cos(math.radians(lat))))
        if miles(home, p) < 2.0:
            assert st.square(*p) in hidden


def test_starts_and_ends_are_the_first_and_last_minute_of_fixes():
    rows = drive(seconds=600)
    pts = st.endpoints(rows)
    assert len(pts) == 61 + 61
    assert (rows[60][1], rows[60][2]) in pts and (rows[61][1], rows[61][2]) not in pts
    assert (rows[540][1], rows[540][2]) in pts and st.endpoints([]) == []


def test_the_hidden_area_follows_the_grid_not_the_house():
    hidden = st.hidden_squares([drive(seconds=10)])
    r, c = st.square(*HOME)
    assert hidden == {(r + dr, c + dc) for dr in range(-2, 3) for dc in range(-2, 3)}


# ---------- what's left of a track ----------

def test_a_drive_from_home_shows_only_past_the_hidden_squares():
    rows = drive(seconds=900)                                       # 18 km east of home, ~11 mi
    hidden = st.hidden_squares([rows])
    pieces = st.segments(rows, hidden)
    assert len(pieces) == 1
    shown = pieces[0]
    assert all(st.square(la, lo) not in hidden for _, la, lo in shown)
    assert all(miles(HOME, (la, lo)) >= 2.0 for _, la, lo in shown)
    assert all(miles((rows[-1][1], rows[-1][2]), (la, lo)) >= 2.0 for _, la, lo in shown)
    assert shown[0] == [shown[0][0], round(shown[0][1], 5), round(shown[0][2], 5)]   # ~1 m is plenty


def test_a_drive_is_cut_where_it_crosses_hidden_squares_and_fix_gaps():
    rows = drive(seconds=1500)
    middle = rows[750]
    hidden = st.hidden_squares([rows, [(0, middle[1], middle[2])]])   # another drive started mid-way
    pieces = st.segments(rows, hidden)
    assert len(pieces) == 2
    gap = [r for r in rows if not 400 <= r[0] <= 420]                  # no fix for 21 s, ~5 mi out
    assert len(st.segments(gap, hidden)) == 3
    assert st.segments(drive(seconds=60), st.hidden_squares([drive(seconds=60)])) == []


def test_visible_spans_are_the_pieces_times():
    pieces = [[[100.0, 1, 2], [130.0, 1, 2]], [[200.0, 1, 2], [260.0, 1, 2]]]
    assert st.spans(pieces) == [(100.0, 130.0), (200.0, 260.0)]


def test_without_a_track_the_first_and_last_4_miles_count_as_hidden():
    t = [s * 1.0 for s in range(1201)]                                 # 20 min at 48 mph = 16 mi
    kph = [48 * 1.609344] * len(t)
    [(a, b)] = st.distance_spans(t, kph)
    assert a == pytest.approx(300, abs=1) and b == pytest.approx(900, abs=1)     # 4 mi = 5 min each end
    assert st.distance_spans(t[:500], kph[:500]) == []                            # under 8 mi: none of it
    assert st.distance_spans([], []) == [] and st.distance_spans(t, [None] * len(t)) == []


def test_only_drives_at_least_3_days_old():
    today = date(2026, 12, 16)
    assert st.eligible(date(2026, 12, 13), today) and not st.eligible(date(2026, 12, 14), today)


def test_reading_a_track_skips_bad_rows(tmp_path):
    p = write_track(tmp_path / "gps" / "2026-12-01" / "track-080000.csv", drive(seconds=3))
    with p.open("a") as f:
        f.write("x,y,z\n5.0,,\n4.5,41.6,-81.4,1,1,1,1,1\n")
    rows = st.read_track(p)
    assert [r[0] for r in rows] == [0.0, 1.0, 2.0, 3.0, 4.5]
    assert st.read_track(tmp_path / "missing.csv") == []


def test_every_track_in_the_folders_is_found(tmp_path):
    a = write_track(tmp_path / "drives" / "gps" / "2026-12-01" / "track-080000.csv", drive(seconds=3))
    b = write_track(tmp_path / "drives" / "gps" / "2026-12-02" / "track-090000-1.csv", drive(seconds=3))
    (tmp_path / "drives" / "2026-12-01").mkdir()
    (tmp_path / "drives" / "2026-12-01" / "track-080000.csv").write_text("not in gps/")
    assert sorted(st.find_tracks([tmp_path / "drives"])) == [a, b]


# ---------- the public drive files ----------

HEADER = "time,elapsed_s,clock_ok,speed_kph,gps_heading_deg,gps_alt_m,yaw_dps,accel_fwd_g,accel_side_g"


def test_telltale_columns_are_blanked_outside_the_visible_spans(tmp_path):
    src = tmp_path / "drive-080000.csv"
    rows = [f"2026-12-01T08:00:{i:02d}.000,{i}.0,1,50,90.5,300.1,2.5,0.10,-0.20" for i in range(10)]
    src.write_bytes(("\r\n".join([HEADER] + rows) + "\r\n").encode())
    dst = tmp_path / "out" / "drive-080000.csv"
    assert st.blank_csv(src, dst, [(3.0, 5.0)]) == 7
    lines = dst.read_bytes().decode().split("\r\n")
    assert lines[0] == HEADER and lines[-1] == ""
    assert lines[1] == "2026-12-01T08:00:00.000,0.0,1,50,,,,0.10,"            # hidden: direction gone
    assert lines[5] == rows[3 + 1]                                              # visible: untouched
    assert lines[4] == rows[3] and lines[6] == rows[5]


def test_drives_without_telltale_columns_are_copied_unchanged(tmp_path):
    src = tmp_path / "drive-080000.csv"
    src.write_bytes(b"time,elapsed_s,speed_kph\n2026-12-01T08:00:00.000,0.0,50\n")
    dst = tmp_path / "out" / "drive-080000.csv"
    assert st.blank_csv(src, dst, []) == 0 and dst.read_bytes() == src.read_bytes()


def test_a_row_without_a_time_is_blanked(tmp_path):
    src = tmp_path / "d.csv"
    src.write_text(HEADER + "\n" + "x,,1,50,90,300,2,0.1,0.2\n")
    st.blank_csv(src, tmp_path / "o.csv", [(0.0, 1e9)])
    assert (tmp_path / "o.csv").read_text().splitlines()[1] == "x,,1,50,,,,0.1,"


def test_the_telltale_list():
    assert {"gps_heading_deg", "yaw_dps", "accel_side_g", "gps_alt_m", "accel_peak_g", "imu_x_g", "imu_y_g",
            "imu_z_g", "imu_gx_dps", "imu_gy_dps", "imu_gz_dps"} == set(st.TELLTALE)
    assert not {"speed_kph", "accel_fwd_g", "gps_speed_kph", "rpm"} & set(st.TELLTALE)
