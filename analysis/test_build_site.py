"""Tests for the site build: manifest validation and the JSON it writes."""
import json
import re
import shutil
from pathlib import Path

import pytest

import build_site as bs
from test_analysis import BASELINE, REPO

ENTRY = """
[[drive]]
id = "{id}"
file = "{file}"
title = "Baseline"
date = 2026-09-25
tag = "baseline"
"""


def _manifest(tmp_path, *entries):
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    shutil.copy(BASELINE, data / BASELINE.name)
    path = data / "drives.toml"
    path.write_text("".join(entries), encoding="utf-8")
    return path


PRE_PCV = ["2026-09-25-baseline", "2026-09-26-cold-start", "2026-09-26-first-pull",
           "2026-10-30-idle-warm-up", "2026-11-01-highway", "2026-11-02-second-pull"]


def test_manifest_loads_real_file():
    drives = bs.load_manifest(REPO / "data" / "drives.toml")
    assert [d["id"] for d in drives] == PRE_PCV
    assert drives[0]["date"] == "2026-09-25"
    assert {d["group"] for d in drives} == {"Before PCV repair"}
    assert all(d["csv"].exists() for d in drives)   # day-folder paths resolve


def test_build_defaults_missing_group_to_empty(tmp_path):
    out = tmp_path / "_site"
    web = tmp_path / "web"
    web.mkdir()
    (web / "index.html").write_text("<!doctype html>", encoding="utf-8")
    bs.build(_manifest(tmp_path, ENTRY.format(id="a", file=BASELINE.name)), web, out)
    site = json.loads((out / "data" / "drives.json").read_text(encoding="utf-8"))
    assert site["drives"][0]["group"] == ""


def test_manifest_rejects_duplicate_ids(tmp_path):
    e = ENTRY.format(id="a", file=BASELINE.name)
    with pytest.raises(bs.BuildError, match="duplicate id 'a'"):
        bs.load_manifest(_manifest(tmp_path, e, e))


def test_manifest_rejects_missing_csv(tmp_path):
    with pytest.raises(bs.BuildError, match="nope.csv"):
        bs.load_manifest(_manifest(tmp_path, ENTRY.format(id="a", file="nope.csv")))


def test_manifest_rejects_missing_keys(tmp_path):
    path = _manifest(tmp_path, '[[drive]]\nid = "a"\n')
    with pytest.raises(bs.BuildError, match="missing file, title, date"):
        bs.load_manifest(path)


def test_manifest_rejects_unsafe_id(tmp_path):
    with pytest.raises(bs.BuildError, match="id"):
        bs.load_manifest(_manifest(tmp_path, ENTRY.format(id="../x", file=BASELINE.name)))


def test_build_writes_index_drive_json_and_web(tmp_path):
    out = tmp_path / "_site"
    bs.build(REPO / "data" / "drives.toml", REPO / "web", out)
    site = json.loads((out / "data" / "drives.json").read_text(encoding="utf-8"))
    assert site["upcoming"] == "After PCV repair"
    index = site["drives"]
    assert [d["id"] for d in index] == PRE_PCV
    assert [d["group"] for d in index] == ["Before PCV repair"] * len(PRE_PCV)
    assert index[0]["summary"]["samples"] == 9944
    assert index[1]["summary"]["peak_boost_psi"] < index[2]["summary"]["peak_boost_psi"]
    assert len(index[0]["checks"]) == 7
    for drive_id in PRE_PCV:
        assert (out / "data" / f"{drive_id}.json").exists()
    drive = json.loads((out / "data" / "2026-09-25-baseline.json").read_text(encoding="utf-8"))
    assert set(drive) == {"trace", "bands", "dyno"}
    assert set(drive["bands"]) == {"steady", "all"}
    assert drive["dyno"]["pulls"] == [] and "3,650 lb" in drive["dyno"]["note"]
    pull = json.loads((out / "data" / "2026-11-02-second-pull.json").read_text(encoding="utf-8"))
    assert [p["gear"] for p in pull["dyno"]["pulls"]] == [2]       # 2nd gear, 1,900-3,800 rpm
    story = json.loads((out / "data" / "all.json").read_text(encoding="utf-8"))
    assert set(story) == {"totals", "groups", "points", "checks", "health", "days", "project"}
    assert story["project"]["tests"] > 500
    assert (story["totals"]["drives"], story["totals"]["skipped"]) == (len(PRE_PCV), 0)   # the curated drives
    assert (out / "index.html").exists()


CLOCK_TIME = re.compile(r"(?<!\d)\d{1,2}:\d{2}(?!\d)")   # also inside "T23:13:49"
WALL_CLOCK_KEYS = {"time", "start", "end"}


def wall_clock_leaks(text):
    """Clock times ('23:13') or wall-clock keys anywhere in a JSON document."""
    leaks = CLOCK_TIME.findall(text)

    def walk(node):
        if isinstance(node, dict):
            leaks.extend(k for k in node if k in WALL_CLOCK_KEYS)
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(json.loads(text))
    return leaks


def test_leak_check_catches_a_leaked_start_time():
    assert wall_clock_leaks('{"id": "x", "start": "2026-09-25T23:13:49"}') == ["23:13", "start"]


def test_build_output_is_strict_json_without_wall_clock(tmp_path):
    out = tmp_path / "_site"
    bs.build(REPO / "data" / "drives.toml", REPO / "web", out)
    files = list((out / "data").glob("*.json"))
    assert len(files) == len(PRE_PCV) + 2   # drives.json, all.json, one per drive
    for path in files:
        text = path.read_text(encoding="utf-8")
        assert "NaN" not in text and "Infinity" not in text
        assert wall_clock_leaks(text) == [], path.name   # when the car was driven must not leak


# ---------- the output folder is deleted and rebuilt, so guard what it can point at ----------

def _site_sources(tmp_path):
    web = tmp_path / "web"
    web.mkdir()
    (web / "index.html").write_text("<!doctype html>", encoding="utf-8")
    return _manifest(tmp_path, ENTRY.format(id="a", file=BASELINE.name)), web


@pytest.mark.parametrize("target", ["web", ".", "web/nested"])
def test_build_refuses_out_dir_overlapping_sources(tmp_path, target):
    manifest, web = _site_sources(tmp_path)
    with pytest.raises(bs.BuildError, match="--out"):
        bs.build(manifest, web, tmp_path / target)
    assert (web / "index.html").exists()
    assert manifest.exists()


def test_build_refuses_to_delete_a_folder_it_did_not_build(tmp_path):
    manifest, web = _site_sources(tmp_path)
    other = tmp_path / "Documents"
    other.mkdir()
    (other / "thesis.docx").write_text("important", encoding="utf-8")
    with pytest.raises(bs.BuildError, match="not a previous build"):
        bs.build(manifest, web, other)
    assert (other / "thesis.docx").exists()


def test_build_replaces_its_own_previous_output(tmp_path):
    manifest, web = _site_sources(tmp_path)
    out = tmp_path / "_site"
    bs.build(manifest, web, out)
    (out / "stale.txt").write_text("old", encoding="utf-8")
    bs.build(manifest, web, out)
    assert not (out / "stale.txt").exists()
    assert (out / "index.html").exists()


# ---------- the story from every published drive (--all-drives) ----------

def test_story_from_a_folder_of_published_drives(tmp_path):
    manifest, web = _site_sources(tmp_path)
    drives = tmp_path / "carpi-live" / "drives"
    (drives / "2026-09-25").mkdir(parents=True)
    shutil.copy(BASELINE, drives / BASELINE.name)                          # older file name, top level
    shutil.copy(BASELINE.with_suffix(".json"), drives / BASELINE.with_suffix(".json").name)
    shutil.copy(BASELINE, drives / "2026-09-25" / "drive-203526.csv")      # day folder, no sidecar
    (drives / "2026-09-25" / "drive-203527.csv").write_text("time,elapsed_s\n", encoding="utf-8")   # can't be analyzed
    out = tmp_path / "_site"
    bs.build(manifest, web, out, all_drives=drives)
    text = (out / "data" / "all.json").read_text(encoding="utf-8")
    story = json.loads(text)
    assert (story["totals"]["drives"], story["totals"]["skipped"]) == (2, 1)
    assert [p[0] for p in story["points"]] == ["2026-09-25", "2026-09-25"]
    assert wall_clock_leaks(text) == []


def test_story_needs_drive_files_in_the_folder(tmp_path):
    manifest, web = _site_sources(tmp_path)
    (tmp_path / "drives").mkdir()
    with pytest.raises(bs.BuildError, match="no drive-"):
        bs.build(manifest, web, tmp_path / "_site", all_drives=tmp_path / "drives")


def test_story_needs_a_drive_that_opens(tmp_path):
    manifest, web = _site_sources(tmp_path)
    drives = tmp_path / "drives"
    drives.mkdir()
    (drives / "drive-2026-09-25_000000.csv").write_text("time,elapsed_s\n", encoding="utf-8")
    with pytest.raises(bs.BuildError, match="story"):
        bs.build(manifest, web, tmp_path / "_site", all_drives=drives)


def test_build_refuses_out_dir_inside_the_drives_folder(tmp_path):
    manifest, web = _site_sources(tmp_path)
    drives = tmp_path / "drives"
    drives.mkdir()
    shutil.copy(BASELINE, drives / BASELINE.name)
    with pytest.raises(bs.BuildError, match="overlaps"):
        bs.build(manifest, web, drives / "_site", all_drives=drives)


# ---------- dates must be real calendar dates (the page formats them) ----------

@pytest.mark.parametrize("value", ['"Sept 26"', '"2026-09-26"', "2026-09-26T23:13:49"])
def test_manifest_rejects_dates_that_are_not_plain_toml_dates(tmp_path, value):
    entry = ENTRY.format(id="a", file=BASELINE.name).replace("date = 2026-09-25", f"date = {value}")
    with pytest.raises(bs.BuildError, match="date"):
        bs.load_manifest(_manifest(tmp_path, entry))


# ---------- the page itself ----------

from html.parser import HTMLParser

SECTION_IDS = {"content", "top", "finding", "built", "checks", "health", "drives"}
URL_SCHEME = re.compile(r"^[a-z][a-z0-9+.-]*:", re.I)   # https:, data:, mailto: ...


class _PageRefs(HTMLParser):
    """Collects element ids, in-page #links, and local href/src paths from a page."""

    def __init__(self):
        super().__init__()
        self.ids, self.anchors, self.local = set(), set(), set()

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if attrs.get("id"):
            self.ids.add(attrs["id"])
        for key in ("href", "src"):
            value = attrs.get(key)
            if not value:
                continue
            if value.startswith("#"):
                if len(value) > 1:
                    self.anchors.add(value[1:])
            elif not URL_SCHEME.match(value) and not value.startswith("//"):
                self.local.add(value.split("#")[0].split("?")[0])


def _page_refs(path):
    refs = _PageRefs()
    refs.feed(Path(path).read_text(encoding="utf-8"))
    return refs


def test_page_has_its_sections_and_every_anchor_resolves():
    refs = _page_refs(REPO / "web" / "index.html")
    assert SECTION_IDS <= refs.ids, f"missing section ids: {SECTION_IDS - refs.ids}"
    assert refs.anchors <= refs.ids, f"links to missing ids: {refs.anchors - refs.ids}"


def test_built_page_has_every_local_asset(tmp_path):
    out = tmp_path / "_site"
    bs.build(REPO / "data" / "drives.toml", REPO / "web", out)
    refs = _page_refs(out / "index.html")
    missing = sorted(r for r in refs.local if not (out / r).exists())
    assert not missing, f"index.html references files the build lacks: {missing}"


def test_count_tests_counts_python_and_js_tests(tmp_path):
    (tmp_path / "tests" / "js").mkdir(parents=True)
    (tmp_path / "analysis").mkdir()
    (tmp_path / "tests" / "test_a.py").write_text("def test_one():\n    pass\n\n\ndef test_two():\n    pass\n\n\ndef helper():\n    pass\n")
    (tmp_path / "analysis" / "test_b.py").write_text("class TestB:\n    def test_three(self):\n        pass\n")
    (tmp_path / "analysis" / "notes.py").write_text("def test_not_in_a_test_file():\n    pass\n")
    (tmp_path / "tests" / "js" / "x.test.mjs").write_text('test("a", () => {});\ntest("b", () => {});\n')
    assert bs.count_tests(tmp_path) == 5
    assert bs.count_tests() > 500


def test_built_progress_page_has_every_local_asset(tmp_path):
    out = tmp_path / "_site"
    bs.build(REPO / "data" / "drives.toml", REPO / "web", out)
    page = out / "progress" / "index.html"
    refs = _page_refs(page)
    missing = sorted(r for r in refs.local if not (page.parent / r).resolve().exists())
    assert not missing, f"progress/index.html references files the build lacks: {missing}"
    assert "progress/" in _page_refs(out / "index.html").local        # the main page links to it
