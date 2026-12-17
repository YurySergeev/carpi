"""Finding, loading and caching drive logs."""
from __future__ import annotations
import hashlib
import io
import json
import threading
from collections import OrderedDict
from dataclasses import asdict, dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd

from . import config, dyno, filters, health
from .channels import DERIVED, add_derived

FRAME_PER_CSV_BYTE = 1.2  # a prepared frame's memory per CSV byte (1.07-1.16 measured on 86 drives)
SUMMARY_VERSION = 6      # 3: per-drive health numbers (health.py); 4: dyno pulls (dyno.py); 5: their method; 6: outside temp


@dataclass
class DriveInfo:
    id: str               # path relative to its log folder, without .csv (unique)
    path: str
    tag: str
    start: str | None     # ISO start time, corrected when the Pi clock synced mid-drive
    start_ok: bool        # False = the Pi clock was never synced; start is a guess
    duration_min: float
    distance_mi: float
    rows: int
    max_rpm: float
    peak_boost_psi: float
    mtime: int              # whole seconds (whole_s): a Docker image keeps file times only to the second
    size: int
    health: dict = field(default_factory=dict)      # health.drive_metrics: one number per metric, or None
    pulls: list = field(default_factory=list)       # dyno.pulls: a power/torque curve per qualifying pull

    @property
    def label(self):
        when = pd.Timestamp(self.start).strftime("%a %b %d  %H:%M") if self.start else self.id
        star = "" if self.start_ok else "?"
        return f"{when}{star}  ·  {self.duration_min:.0f} min  ·  {self.distance_mi:.1f} mi  ·  {self.tag}"


# ------------------------------------------------------------------ reading
def read_csv(path):
    """Tolerant read: skips bad lines, drops a half-written last row, numeric everything."""
    raw = Path(path).read_bytes()
    df = pd.read_csv(io.BytesIO(raw), on_bad_lines="skip", low_memory=False)
    if raw and not raw.endswith(b"\n") and len(df):
        df = df.iloc[:-1]
    times = pd.to_datetime(df["time"], errors="coerce") if "time" in df.columns else None
    for c in df.columns:
        if c != "time":
            df[c] = pd.to_numeric(df[c], errors="coerce")
    df = df.dropna(subset=["elapsed_s"])
    if times is not None:
        times = times.loc[df.index]
    order = df["elapsed_s"].argsort(kind="stable")
    df = df.iloc[order].reset_index(drop=True)
    if times is not None:
        times = times.iloc[order].reset_index(drop=True)
    return df, times


def start_time(df, times):
    """Same rule as analyze_drives.py: use the first clock_ok row, else the last clock jump."""
    if times is None or not times.notna().any():
        return None, False
    if "clock_ok" in df.columns and (df["clock_ok"] == 1).any():
        i = df.index[df["clock_ok"] == 1][0]
        return times[i] - pd.Timedelta(seconds=float(df["elapsed_s"][i])), True
    jump = (times.diff().dt.total_seconds() - df["elapsed_s"].diff()).abs()
    big = jump[jump > 2]
    if len(big):
        i = big.index[-1]
        return times[i] - pd.Timedelta(seconds=float(df["elapsed_s"][i])), True
    return times.dropna().iloc[0], False


def poi_file(csv_path):
    """A drive's points-of-interest file (carpi_poi.py writes <logs>/poi/<drive>.json for
    <logs>/<drive>.csv), looked for up to two folders up. None if there's none."""
    p = Path(csv_path)
    for anc in list(p.parents)[:3]:
        candidate = anc / "poi" / p.relative_to(anc).with_suffix(".json")
        if candidate.is_file():
            return candidate
    return None


def track_file(csv_path):
    """A drive's private GPS track (the logger writes <logs>/gps/<day>/track-HHMMSS.csv for
    <logs>/<day>/drive-HHMMSS.csv), looked for up to two folders up; None if there's none.
    Only the analyzer on this PC reads it: deploy/publish.py never copies tracks as they are (the public
    app gets trimmed, encrypted pieces instead: Store.shared_tracks)."""
    p = Path(csv_path)
    name = p.name.replace("drive-", "track-", 1)
    if name == p.name:
        return None
    for anc in list(p.parents)[:3]:
        candidate = anc / "gps" / p.parent.relative_to(anc) / name
        if candidate.is_file():
            return candidate
    return None


def _pieces_frame(pieces):
    """[[[t, lat, lon], ...], ...] -> a track DataFrame with a NaN position between pieces."""
    rows = []
    for k, piece in enumerate(pieces or []):
        if k and rows and piece:
            rows.append([(rows[-1][0] + piece[0][0]) / 2, np.nan, np.nan])
        rows.extend([float(t), float(la), float(lo)] for t, la, lo in piece)
    return pd.DataFrame(rows, columns=["elapsed_s", "lat", "lon"]) if rows else None


def fingerprint(path):
    p = Path(path)
    h = hashlib.md5()
    with p.open("rb") as f:
        h.update(f.read(256 * 1024))
    return f"{p.stat().st_size}-{h.hexdigest()}"


def prepare(df):
    """Forward-fill round-robin PIDs, float32 to halve memory, add derived channels."""
    df = df.drop(columns=[c for c in ("time",) if c in df.columns]).ffill()
    for c in df.columns:
        if c != "elapsed_s":
            df[c] = df[c].astype("float32")
    return add_derived(df)


# ------------------------------------------------------------------ store
def whole_s(st):
    """A file's time to the whole second. The hosted copy's build step caches every drive, and the image
    then keeps file times only to the second: a key with fractions never matched at run time, so every
    start re-parsed every drive (Dec 17, 2026: out of memory at 512 MB, every deploy failed)."""
    return int(st.st_mtime)


class Store:
    def __init__(self, dirs=None, budget_mb=None):
        self.dirs = [Path(d) for d in (dirs or config.LOG_DIRS)]
        self.budget_mb = budget_mb  # frames kept in memory, MB (None: config.FRAME_CACHE_MB)
        self.drives = {}            # id -> DriveInfo, ordered by start
        self._frames = OrderedDict()       # (path, mtime) -> prepared frame, least recently used first
        self._sizes = {}                     # same keys -> the frame's memory, bytes
        self._lock = threading.RLock()       # the hosted copy serves several requests at once
        self._cache_file = config.CACHE_DIR / "index.json"
        self._poi = {}                       # poi file -> ((mtime_ns, size), document)
        self._tracks = {}                    # track file -> ((mtime_ns, size), DataFrame)
        self._shared = None                  # public app: drive id -> visible pieces (tracks.enc)
        self.refresh()

    # ---- discovery + summaries
    def refresh(self):
        cache = {}
        if self._cache_file.exists():
            try:
                cache = json.loads(self._cache_file.read_text())
                if cache.get("_v") != SUMMARY_VERSION:
                    cache = {}
            except json.JSONDecodeError:
                cache = {}
        seen, found = set(), {}
        for root in self.dirs:
            if not root.is_dir():
                continue
            for p in sorted(root.rglob("drive-*.csv")):
                fp = fingerprint(p)
                if fp in seen:          # identical copy in another folder
                    continue
                seen.add(fp)
                did = p.relative_to(root).with_suffix("").as_posix()
                if did in found:
                    did = p.relative_to(root.parent).with_suffix("").as_posix()
                st = p.stat()
                hit = cache.get(str(p))
                if hit and hit["mtime"] == whole_s(st) and hit["size"] == st.st_size:
                    info = DriveInfo(**{**hit, "id": did})
                else:
                    try:
                        info = self._summarize(p, did)
                    except Exception as ex:
                        print(f"  skipped {p.name}: {type(ex).__name__}: {ex}")
                        continue
                found[did] = info
        self.drives = dict(sorted(found.items(), key=lambda kv: (kv[1].start or "", kv[0])))
        try:
            config.CACHE_DIR.mkdir(parents=True, exist_ok=True)
            out = {"_v": SUMMARY_VERSION}
            out.update({i.path: asdict(i) for i in self.drives.values()})
            self._cache_file.write_text(json.dumps(out, indent=1))
        except OSError as ex:      # read-only disk: fine, we just re-summarize next start
            print(f"  summary cache not written: {ex}")
        return self.drives

    def _summarize(self, p, did):
        df, times = read_csv(p)
        start, ok = start_time(df, times)
        meta = {}
        side = p.with_suffix(".json")
        if side.exists():
            try:
                meta = json.loads(side.read_text())
            except json.JSONDecodeError:
                pass
        f = prepare(df)
        dt = f["elapsed_s"].diff().fillna(0).clip(0, 1.0)
        st = p.stat()
        return DriveInfo(
            id=did, path=str(p), tag=meta.get("tag") or "untagged",
            start=start.isoformat(timespec="seconds") if start is not None else None, start_ok=ok,
            duration_min=round(float(f["elapsed_s"].max() or 0) / 60, 1),
            distance_mi=round(float((f["speed_kph"].fillna(0) * dt).sum() / 3600 * 0.621371), 1)
            if "speed_kph" in f else 0.0,
            rows=len(f), max_rpm=float(np.nan_to_num(f["rpm"].max())) if "rpm" in f else 0.0,
            peak_boost_psi=round(float(np.nan_to_num(f["boost_psi"].max())), 1),
            mtime=whole_s(st), size=st.st_size, health=health.drive_metrics(f, meta), pulls=dyno.pulls(f))

    # ---- points of interest (carpi_poi.py)
    def poi(self, drive_id):
        """The drive's points-of-interest document, or None (no file, or an unreadable one)."""
        info = self.drives.get(drive_id)
        f = poi_file(info.path) if info else None
        if f is None:
            return None
        try:
            st = f.stat()
            stamp = (st.st_mtime_ns, st.st_size)       # size too: a rewrite can land in the same tick
            hit = self._poi.get(f)
            if hit and hit[0] == stamp:
                return hit[1]
            doc = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        doc = doc if isinstance(doc, dict) else None
        self._poi[f] = (stamp, doc)
        return doc

    # ---- frames
    def shared_tracks(self):
        """Public app: {drive id: [[[t, lat, lon], ...], ...]}, the visible pieces of the tracks
        deploy/publish.py trimmed and sealed into tracks.enc; {} when it's missing or won't open."""
        with self._lock:
            if self._shared is None:
                self._shared = {}
                if config.TRACK_KEY and config.SHARED_TRACKS.is_file():
                    from . import sealed
                    try:
                        doc = sealed.unseal(config.SHARED_TRACKS.read_bytes(), config.TRACK_KEY)
                        drives = doc.get("drives") if isinstance(doc, dict) else None
                        self._shared = drives if isinstance(drives, dict) else {}
                    except (OSError, ValueError, ImportError) as e:
                        print(f"Route map off: {e}", flush=True)
            return self._shared

    def track(self, drive_id):
        """The drive's GPS track (elapsed_s, lat, lon, alt_m, kph, ...) as a DataFrame, or None.
        In the public app: only the shared pieces (shared_tracks), with an empty row between pieces
        so the route's line breaks there; never the private gps/ files."""
        if config.PUBLIC:
            return _pieces_frame(self.shared_tracks().get(drive_id))
        info = self.drives.get(drive_id)
        f = track_file(info.path) if info else None
        if f is None:
            return None
        try:
            st = f.stat()
            stamp = (st.st_mtime_ns, st.st_size)
            hit = self._tracks.get(f)
            if hit and hit[0] == stamp:
                return hit[1]
            df = pd.read_csv(f)
        except (OSError, ValueError):
            return None
        if not {"elapsed_s", "lat", "lon"} <= set(df.columns):
            return None
        df = df.apply(pd.to_numeric, errors="coerce").dropna(subset=["elapsed_s", "lat", "lon"])
        df = df[(df["lat"].abs() <= 90) & (df["lon"].abs() <= 180)].sort_values("elapsed_s").reset_index(drop=True)
        self._tracks[f] = (stamp, df)
        return df

    def frame(self, drive_id):
        info = self.drives[drive_id]
        key = (info.path, info.mtime)
        with self._lock:
            if key in self._frames:
                self._frames.move_to_end(key)
                return self._frames[key]
            df = self._load_prepared(info)
            self._frames[key] = df
            self._sizes[key] = int(df.memory_usage(deep=True).sum())
            budget = self._budget_mb() * 1e6
            while len(self._frames) > 1 and sum(self._sizes.values()) > budget:
                old = next(k for k in self._frames if k != key)        # least recently used, never this one
                del self._frames[old]
                self._sizes.pop(old, None)
            return df

    def _budget_mb(self):
        return config.FRAME_CACHE_MB if self.budget_mb is None else self.budget_mb

    def in_memory(self):
        """Drive ids whose frames are in memory, least recently used first."""
        ids = {(info.path, info.mtime): did for did, info in self.drives.items()}
        with self._lock:
            return [ids[k] for k in self._frames if k in ids]

    def cached_mb(self):
        with self._lock:
            return sum(self._sizes.values()) / 1e6

    def _disk_key(self, info):
        """Prepared-frame cache file. Changes when the CSV, the derived channels or the format change."""
        # the path too: drives on different days share names (drive-120000.csv), and a fresh clone
        # gives every file the same second
        sig = f"{SUMMARY_VERSION}|{info.path}|{info.size}|{info.mtime}|{','.join(DERIVED)}|{pd.__version__}"
        return config.CACHE_DIR / "frames" / f"{Path(info.path).stem}-{hashlib.md5(sig.encode()).hexdigest()[:10]}.pkl"

    def _load_prepared(self, info):
        f = self._disk_key(info)
        if f.exists():
            try:
                return pd.read_pickle(f)       # our own cache file, written below
            except Exception:
                pass
        df, _ = read_csv(info.path)
        df = prepare(df)
        try:
            f.parent.mkdir(parents=True, exist_ok=True)
            df.to_pickle(f)
        except OSError:
            pass
        return df

    def preload(self):
        """Parse the newest drives into memory, as many as config.FRAME_CACHE_MB holds by their CSV size
        (the hosted copy does this in the background at startup); older ones load when opened. Loaded
        oldest first, so the newest end up most recently used and an eviction drops the oldest."""
        budget, pick = self._budget_mb() * 1e6, []
        for did in reversed(list(self.drives)):                  # newest first
            pick.append(did)
            if sum(self.drives[d].size for d in pick) * FRAME_PER_CSV_BYTE > budget:
                pick.pop()
                break
        for did in reversed(pick):
            try:
                self.frame(did)
            except Exception as ex:
                print(f"  preload failed for {did}: {ex}")

    def frames(self, ids, filter_keys=(), query=None, columns=None):
        """All selected drives stacked, after filters + query, plus three columns:
        order (position of the drive in `ids`, an int that's cheap to send to the browser),
        drive and tag (categoricals, so grouping 28 drives costs nothing).
        Returns (df, total_rows_before_filtering, error_message_or_None)."""
        parts, total, err = [], 0, None
        ids = [d for d in (ids or []) if d in self.drives]
        for i, did in enumerate(ids):
            f = self.frame(did)
            total += len(f)
            m, err = filters.mask(f, filter_keys, query)
            if columns is None:
                g = f[m].copy()
            else:
                keep = list(dict.fromkeys([c for c in columns if c in f.columns] + ["elapsed_s"]))
                g = f.loc[m, keep].copy()
            g["order"] = np.int16(i)
            parts.append(g)
        if not parts:
            return pd.DataFrame(), total, err
        df = pd.concat(parts, ignore_index=True)
        codes = df["order"].to_numpy()
        df["drive"] = pd.Categorical.from_codes(codes, categories=ids)
        tags = [self.drives[d].tag for d in ids]
        df["tag"] = pd.Categorical(np.asarray(tags, dtype=object)[codes], categories=list(dict.fromkeys(tags)))
        return df, total, err

    def drive_at(self, ids, order):
        """Inverse of the `order` column from frames(): the drive id at that position."""
        ids = [d for d in (ids or []) if d in self.drives]
        try:
            return ids[int(order)]
        except (IndexError, TypeError, ValueError):
            return None

    def columns(self):
        """Columns that have data in at least one loaded/known drive (uses the newest drive)."""
        if not self.drives:
            return []
        f = self.frame(list(self.drives)[-1])
        return [c for c in f.columns if f[c].notna().any()]

    def options(self):
        return [{"label": i.label, "value": i.id} for i in reversed(list(self.drives.values()))]

    def tags(self):
        return list(dict.fromkeys(i.tag for i in self.drives.values()))
