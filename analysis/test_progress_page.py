"""The progress page (web/progress/index.html): its entries, labels, links and privacy.

Upkeep: every working day gets an entry, newest first, in the same change as the work (see
CarPi_HANDOFF.md). These checks keep the hand-written page honest."""
import re
from html.parser import HTMLParser
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
PAGE = REPO / "web" / "progress" / "index.html"
DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
CLOCK_TIME = re.compile(r"(?<!\d)\d{1,2}:\d{2}(?!\d)")
COORDINATE = re.compile(r"-?\d{1,3}\.\d{4,}")
CODE_LINK = re.compile(r"^https://github\.com/YurySergeev/carpi/"
                       r"(compare/[0-9a-f]{7,40}\.\.\.(?:[0-9a-f]{7,40}|main)|commits/[0-9a-f]{7,40})$")


class _Page(HTMLParser):
    """Entries (id, data-days, Day label, code links), ids, links with their text, all text, footer text."""

    def __init__(self):
        super().__init__()
        self.entries, self.ids, self.links, self.text, self.footer = [], set(), [], [], []
        self._entry = self._in = None
        self._footer = self._a = False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if a.get("id"):
            self.ids.add(a["id"])
        classes = (a.get("class") or "").split()
        if tag == "article" and "entry" in classes:
            self._entry = {"id": a.get("id"), "days": (a.get("data-days") or "").split(), "label": "", "code": []}
            self.entries.append(self._entry)
        if tag == "footer":
            self._footer = True
        if tag == "a":
            self._a = True
            self.links.append([a.get("href", ""), ""])
            if self._entry is not None and "code-link" in classes:
                self._entry["code"].append(a.get("href", ""))
        self._in = "label" if "day-n" in classes else None

    def handle_endtag(self, tag):
        if tag == "article":
            self._entry = None
        if tag == "footer":
            self._footer = False
        if tag == "a":
            self._a = False
        if tag == "span":
            self._in = None

    def handle_data(self, data):
        self.text.append(data)
        if self._a:
            self.links[-1][1] += data
        if self._footer:
            self.footer.append(data)
        if self._in == "label" and self._entry is not None:
            self._entry["label"] += data


@pytest.fixture(scope="module")
def page():
    p = _Page()
    p.feed(PAGE.read_text(encoding="utf-8"))
    return p


def test_entries_have_dates_and_run_newest_first(page):
    assert len(page.entries) >= 9
    for e in page.entries:
        assert e["days"] and all(DAY.match(d) for d in e["days"]), e
        assert e["days"] == sorted(set(e["days"])), e
        assert e["id"] == e["days"][0], e
    for newer, older in zip(page.entries, page.entries[1:]):
        assert newer["days"][0] > older["days"][-1], (newer["id"], older["id"])


def test_day_labels_count_working_days(page):
    work = sorted({d for e in page.entries for d in e["days"]})
    for e in page.entries:
        a, b = work.index(e["days"][0]) + 1, work.index(e["days"][-1]) + 1
        want = f"Day {a}" if a == b else f"Days {a}–{b}"
        assert " ".join(e["label"].split()) == want, e


def test_every_entry_links_its_commits(page):
    for i, e in enumerate(page.entries):
        assert len(e["code"]) == 1 and CODE_LINK.match(e["code"][0]), e
        if i:                                    # only the newest entry may still run to main
            assert not e["code"][0].endswith("...main"), e


def test_no_time_of_day_or_place(page):
    html = PAGE.read_text(encoding="utf-8")
    body = html[html.index("<body"):]
    assert not CLOCK_TIME.findall(body)
    assert not COORDINATE.findall(" ".join(page.text))


def test_footer_credits_claude(page):
    assert "Developed with help from Claude" in " ".join(" ".join(page.footer).split())


def test_links_to_next_and_day_one_resolve(page):
    assert "next" in page.ids
    oldest = page.entries[-1]["id"]
    day_one = [href for href, text in page.links if "Day 1" in " ".join(text.split())]
    assert day_one and all(href == f"#{oldest}" for href in day_one)
    anchors = {href[1:] for href, _ in page.links if href.startswith("#") and len(href) > 1}
    assert anchors <= page.ids, anchors - page.ids


def _shifter(html):
    start = html.index('<button class="shifter"')
    return html[start:html.index("</button>", start)]


def test_top_bar_shifter_matches_the_main_page():
    main = (REPO / "web" / "index.html").read_text(encoding="utf-8")
    assert _shifter(PAGE.read_text(encoding="utf-8")) == _shifter(main)
