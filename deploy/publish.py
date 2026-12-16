#!/usr/bin/env python3
"""Build the hosted copy of the CarPi Analyzer and publish it.

    python deploy/publish.py build                          # just build deploy/build/site and look at it
    python deploy/publish.py render                         # push to the GitHub repo Render deploys from
    python deploy/publish.py hf --repo NAME/carpi-analyzer  # Hugging Face Space (needs PRO since July 2026)

Render (free): the first `render` run asks for the repo URL (an EMPTY GitHub repo you created, e.g.
https://github.com/YurySergeev/carpi-live) and remembers it in deploy/build/.remote. Each run commits the
current app + drives there and pushes; Render redeploys automatically.

Every unique drive is bundled (identical copies skipped, drives under 10 rows left out, and drives
recorded with publishing switched off on the phone page left out: "publish": false in their .json).
Use --exclude "*2026-09-25*" (repeatable) to leave drives out, --include to keep only matches.
--logs DIR (repeatable) reads drives from DIR instead of logs/ and data/: the carpi-data workflow
uses it on its checkout.

GPS tracks never travel as they are. With CARPI_TRACK_KEY set (a GitHub secret of carpi-data, the
same key as in Render's settings), the visible parts of the eligible tracks (deploy/share_tracks.py:
hidden squares around every start and end, drives at least 3 days old) go into tracks.enc, encrypted
(carpi_app/sealed.py), for the password-protected route map. Without the key there's no route map.
Either way the published drive files have their direction columns blanked where the map is hidden.
"""
import argparse
import fnmatch
import json
import os
import shutil
import subprocess
import sys
from datetime import date, datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE))

import share_tracks  # noqa: E402

BUILD = HERE / "build" / "site"
REMOTE_FILE = HERE / "build" / ".remote"
TEMPLATE = HERE / "template"
SKIP = shutil.ignore_patterns("__pycache__", "*.pyc", ".cache", "tests", ".pytest_cache")


def drive_dest(path, roots):
    """logs/logs/2026-10-01/drive-120255.csv -> 2026-10-01/drive-120255.csv (no machine paths leak)."""
    p = Path(path).resolve()
    for r in roots:
        try:
            rel = p.relative_to(Path(r).resolve())
        except ValueError:
            continue
        return Path(*[x for x in rel.parts if x not in ("logs", "data")])
    return Path(p.name)


def private(meta_path):
    """A drive recorded while publishing was off on the phone page ("publish": false)."""
    try:
        meta = json.loads(Path(meta_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(meta, dict) and meta.get("publish") is False


def drive_day(info, rel):
    """The drive's date, for the 3-day delay: its start, else the folder it's in; None if neither reads."""
    for text in (info.start, rel.parts[0] if rel.parts else ""):
        try:
            return date.fromisoformat(str(text)[:10])
        except (TypeError, ValueError):
            continue
    return None


def build(include, exclude, dirs=None, today=None):
    from carpi_app import config
    from carpi_app.data import Store, poi_file, track_file

    BUILD.mkdir(parents=True, exist_ok=True)
    for child in BUILD.iterdir():            # keep .git so the Render repo history survives rebuilds
        if child.name != ".git":
            shutil.rmtree(child) if child.is_dir() else child.unlink()
    shutil.copytree(TEMPLATE, BUILD, dirs_exist_ok=True)
    shutil.copytree(ROOT / "carpi_app", BUILD / "carpi_app", ignore=SKIP)

    store = Store(dirs or config.LOG_DIRS)
    today = today or date.today()
    # every track counts for the hidden squares, published or not
    squares = share_tracks.hidden_squares(share_tracks.read_track(t) for t in share_tracks.find_tracks(store.dirs))
    shared, blanked = {}, 0
    n, size, hidden = 0, 0, 0
    for info in store.drives.values():
        rel = drive_dest(info.path, store.dirs)
        key = rel.as_posix()
        if include and not any(fnmatch.fnmatch(key, g) for g in include):
            continue
        if any(fnmatch.fnmatch(key, g) for g in exclude) or info.rows < 10:
            continue
        side = Path(info.path).with_suffix(".json")
        if private(side):
            hidden += 1
            continue
        dst = BUILD / "drives" / rel
        track = track_file(info.path)
        rows = share_tracks.read_track(track) if track else []
        pieces = share_tracks.segments(rows, squares) if rows else []
        if rows:
            visible = share_tracks.spans(pieces)
        elif share_tracks.telltale(info.path):
            visible = share_tracks.distance_spans(*share_tracks.csv_speed(info.path))
        else:
            visible = []
        blanked += share_tracks.blank_csv(info.path, dst, visible)     # a plain copy if nothing to blank
        day = drive_day(info, rel)
        if pieces and day and share_tracks.eligible(day, today):
            shared[rel.with_suffix("").as_posix()] = pieces
        if side.exists():
            shutil.copy2(side, dst.with_suffix(".json"))
        poi = poi_file(info.path)                  # its points of interest (carpi_poi.py)
        if poi:
            out = BUILD / "drives" / "poi" / rel.with_suffix(".json")
            out.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(poi, out)
        n += 1
        size += dst.stat().st_size
    note = f"; left out {hidden} private drive(s)" if hidden else ""
    print(f"Built {BUILD}  ({n} drives, {size / 1e6:.1f} MB of logs{note})")
    if blanked:
        print(f"Blanked direction columns in {blanked:,} rows near starts and ends")
    key = os.environ.get("CARPI_TRACK_KEY", "")
    if key:
        from carpi_app import sealed
        (BUILD / "tracks.enc").write_bytes(sealed.seal({"version": 1, "drives": shared}, key))
        print(f"Route map: {len(shared)} drive track(s), trimmed and encrypted")
    return n


def git(*args, check=True):
    r = subprocess.run(["git", "-C", str(BUILD), *args], text=True, capture_output=True)
    if check and r.returncode:
        sys.exit(f"git {' '.join(args)} failed:\n{(r.stderr or r.stdout).strip()}")
    return r


def publish_render(remote):
    if not remote:
        remote = REMOTE_FILE.read_text().strip() if REMOTE_FILE.exists() else ""
    if not remote:
        remote = input("GitHub repo URL to publish to (create an EMPTY repo first, e.g. "
                       "https://github.com/YurySergeev/carpi-live): ").strip()
    if not remote:
        sys.exit("No repo URL given.")
    REMOTE_FILE.write_text(remote)
    if not (BUILD / ".git").exists():
        git("init", "-b", "main")
    if git("remote", "get-url", "origin", check=False).returncode:
        git("remote", "add", "origin", remote)
    else:
        git("remote", "set-url", "origin", remote)
    git("add", "-A")
    if not git("status", "--porcelain").stdout.strip():
        print("Nothing changed since the last publish.")
        return
    git("commit", "-m", f"Publish {datetime.now():%Y-%m-%d %H:%M}")
    print(f"Pushing to {remote} ...")
    r = subprocess.run(["git", "-C", str(BUILD), "push", "-u", "origin", "main", "--force"])
    if r.returncode:
        sys.exit("Push failed (see above). Check the repo URL and that you can push to it.")
    print("\nPushed. If this is the first time: Render dashboard > New > Blueprint > pick this repo > Apply.\n"
          "After that, Render redeploys on every publish (about 3-5 minutes). Your link is shown on the\n"
          "service page, e.g. https://carpi-analyzer.onrender.com")


def publish_hf(repo):
    try:
        from huggingface_hub import HfApi, get_token, login
    except ImportError:
        sys.exit("Install the uploader first:  pip install huggingface_hub")
    if not get_token():
        print("Paste a Hugging Face token with WRITE access (huggingface.co/settings/tokens):")
        login()
    api = HfApi()
    try:
        url = api.create_repo(repo, repo_type="space", space_sdk="docker", exist_ok=True)
    except Exception as ex:
        if "402" in str(ex):
            sys.exit("Hugging Face wants a paid plan for Docker Spaces (since July 2026). Use `render` instead.")
        raise
    print(f"Uploading to {url} ...")
    api.upload_folder(folder_path=str(BUILD), repo_id=repo, repo_type="space",
                      commit_message="Publish CarPi Analyzer", delete_patterns="*", ignore_patterns=[".git/*"])
    user, name = repo.split("/", 1)
    print(f"\nDone. Live in a few minutes at https://{user.lower()}-{name.lower()}.hf.space")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("target", choices=["build", "render", "hf"])
    ap.add_argument("--remote", help="render: GitHub repo URL (remembered after the first run)")
    ap.add_argument("--repo", help="hf: Space id, e.g. yourname/carpi-analyzer")
    ap.add_argument("--include", action="append", default=[], help="only drives matching this glob (repeatable)")
    ap.add_argument("--exclude", action="append", default=[], help="skip drives matching this glob (repeatable)")
    ap.add_argument("--logs", action="append", type=Path,
                    help="read drives from this folder instead of logs/ and data/ (repeatable)")
    a = ap.parse_args()
    if a.target == "hf" and not a.repo:
        ap.error("hf needs --repo NAME/carpi-analyzer")
    if not build(a.include, a.exclude, dirs=a.logs):
        sys.exit("No drives matched; nothing to publish.")
    if a.target == "render":
        publish_render(a.remote)
    elif a.target == "hf":
        publish_hf(a.repo)


if __name__ == "__main__":
    main()
