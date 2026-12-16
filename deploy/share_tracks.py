"""Which parts of the private GPS tracks the public route map may show, and blanking the columns of the
public drive files that would give the hidden parts away. Used by deploy/publish.py; standard library only.

The route map on the public analyzer is behind a password printed on Yury's resume, so anyone may see it.

- Hidden squares. The map is cut into fixed squares a little over a mile on each side (sized at 50° N, so
  wider further south: ~1.2 mi in Ohio). Around the first and last minute of fixes of EVERY track (published
  or not), that square and two rings of squares around it are hidden, for every drive: nothing within 2
  miles of where any drive starts or ends shows. The hidden area's edges follow the grid, not the house, so
  at best it says which square mile a place is in. (Trimming each drive by 2 miles instead would leave the
  visible starts in a ring whose middle is home.)
- A track is cut into pieces where it enters hidden squares or loses its fix for over 10 s; no line is ever
  drawn across a hidden area. Only drives at least 3 days old are shown.
- The public drive files keep speed, rpm and the rest, but the columns that record direction or height
  (TELLTALE) are blanked outside the visible pieces: replaying the turns backwards from where a visible
  track ends would otherwise rebuild the hidden part. A drive without a track keeps them only between its
  first and last 4 miles.
"""
import csv
import math
import shutil
from datetime import timedelta
from pathlib import Path

MILE_M = 1609.344
SQUARE_M = MILE_M * 1.01                              # a hair over a mile on any model of the earth
LAT_STEP = SQUARE_M / 111_320                         # degrees of latitude per square
LON_STEP = SQUARE_M / (111_320 * math.cos(math.radians(50)))   # a square wide at 50° N, wider south of it
RINGS = 2                                             # squares hidden around a start/end: >= 2 miles
ENDPOINT_S = 60.0                                     # the first and last minute of fixes count as start/end
GAP_S = 10.0                                          # a longer gap without a fix starts a new piece
DELAY_DAYS = 3
FALLBACK_MI = 4.0                                     # no track: this much of each end counts as hidden
ROUND = 5                                             # decimal places kept (~1 m)
TELLTALE = ("gps_heading_deg", "gps_alt_m", "yaw_dps", "accel_side_g", "accel_peak_g",
            "imu_x_g", "imu_y_g", "imu_z_g", "imu_gx_dps", "imu_gy_dps", "imu_gz_dps")


def square(lat, lon):
    return math.floor(lat / LAT_STEP), math.floor(lon / LON_STEP)


def _num(x):
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def read_track(path):
    """[(elapsed_s, lat, lon)] sorted by time; rows without all three are skipped. [] if unreadable."""
    rows = []
    try:
        with open(path, newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                t, lat, lon = _num(r.get("elapsed_s")), _num(r.get("lat")), _num(r.get("lon"))
                if t is not None and lat is not None and lon is not None and abs(lat) <= 90 and abs(lon) <= 180:
                    rows.append((t, lat, lon))
    except (OSError, UnicodeDecodeError, csv.Error):
        return []
    return sorted(rows)


def find_tracks(dirs):
    """Every track-*.csv under a gps/ folder in these folders."""
    return sorted(p for d in dirs for p in Path(d).rglob("track-*.csv") if "gps" in p.relative_to(d).parts[:-1])


def endpoints(rows):
    """The positions in the first and last minute of fixes."""
    if not rows:
        return []
    first, last = rows[0][0], rows[-1][0]
    return [(lat, lon) for t, lat, lon in rows if t - first <= ENDPOINT_S or last - t <= ENDPOINT_S]


def hidden_squares(tracks):
    """tracks: [[(t, lat, lon)]] -> the set of hidden squares."""
    out = set()
    for rows in tracks:
        for lat, lon in endpoints(rows):
            r, c = square(lat, lon)
            out.update((r + dr, c + dc) for dr in range(-RINGS, RINGS + 1) for dc in range(-RINGS, RINGS + 1))
    return out


def segments(rows, hidden):
    """The visible pieces of a track: [[[t, lat, lon], ...], ...], each at least two points."""
    pieces, cur, prev_t = [], [], None
    for t, lat, lon in rows:
        if square(lat, lon) in hidden:
            if cur:
                pieces.append(cur)
            cur, prev_t = [], None
            continue
        if prev_t is not None and t - prev_t > GAP_S and cur:
            pieces.append(cur)
            cur = []
        cur.append([t, round(lat, ROUND), round(lon, ROUND)])
        prev_t = t
    if cur:
        pieces.append(cur)
    return [p for p in pieces if len(p) >= 2]


def spans(pieces):
    return [(p[0][0], p[-1][0]) for p in pieces]


def distance_spans(times, kph):
    """No track: the stretch after the first and before the last FALLBACK_MI miles (from the speed)."""
    pts = [(t, v) for t, v in zip(times, kph) if t is not None and v is not None]
    if len(pts) < 2:
        return []
    dist = [0.0]
    for (t0, v0), (t1, v1) in zip(pts, pts[1:]):
        dist.append(dist[-1] + max(0.0, (v0 + v1) / 2) * max(0.0, t1 - t0) / 3600 / 1.609344)
    total = dist[-1]
    inside = [t for (t, _), d in zip(pts, dist) if d >= FALLBACK_MI and total - d >= FALLBACK_MI]
    return [(inside[0], inside[-1])] if len(inside) >= 2 else []


def csv_speed(path):
    """(elapsed_s list, speed_kph list) from a drive CSV, for distance_spans()."""
    times, kph = [], []
    try:
        with open(path, newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                times.append(_num(r.get("elapsed_s")))
                kph.append(_num(r.get("speed_kph")))
    except (OSError, UnicodeDecodeError, csv.Error):
        return [], []
    return times, kph


def eligible(day, today):
    return day <= today - timedelta(days=DELAY_DAYS)


def telltale(path):
    """True if the drive file has any column worth blanking."""
    try:
        with open(path, newline="", encoding="utf-8") as f:
            header = next(csv.reader(f), [])
    except (OSError, UnicodeDecodeError, csv.Error):
        return False
    return bool(set(header) & set(TELLTALE))


def blank_csv(src, dst, visible):
    """Copy a drive file, emptying the TELLTALE cells of rows outside the visible spans. Returns the number
    of rows changed. A file without those columns is copied byte for byte."""
    src, dst = Path(src), Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    if not telltale(src):
        shutil.copy2(src, dst)
        return 0
    raw = src.read_bytes()
    eol = "\r\n" if b"\r\n" in raw[:4096] else "\n"
    reader = csv.reader(raw.decode("utf-8").splitlines())
    header = next(reader)
    cols = [i for i, c in enumerate(header) if c in TELLTALE]
    ti = header.index("elapsed_s") if "elapsed_s" in header else None
    changed = 0
    with open(dst, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, lineterminator=eol)
        w.writerow(header)
        for row in reader:
            t = _num(row[ti]) if ti is not None and ti < len(row) else None
            if t is None or not any(a <= t <= b for a, b in visible):
                if any(i < len(row) and row[i] != "" for i in cols):
                    changed += 1
                row = [("" if i in cols else v) for i, v in enumerate(row)]
            w.writerow(row)
    shutil.copystat(src, dst)
    return changed
