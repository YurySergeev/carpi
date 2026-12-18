"""Link previews: each page's Open Graph tags point at its own address and at a 1200x630 card that ships with it."""
import re
import struct
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
WEB = REPO / "web"
BASE = "https://yurysergeev.github.io/carpi/"
PAGES = {"index.html": BASE, "progress/index.html": BASE + "progress/"}


def _meta(html: str) -> dict:
    return dict(re.findall(r'<meta (?:property|name)="((?:og|twitter):[\w:]+)" content="([^"]*)">', html))


def _png_size(path: Path) -> tuple:
    head = path.read_bytes()[:24]
    assert head[:8] == b"\x89PNG\r\n\x1a\n", path
    return struct.unpack(">II", head[16:24])


@pytest.mark.parametrize("page, url", PAGES.items())
def test_link_preview(page, url):
    html = (WEB / page).read_text(encoding="utf-8")
    meta = _meta(html)
    assert f'<link rel="canonical" href="{url}">' in html
    assert meta["og:url"] == url
    assert meta["og:title"] and meta["og:description"] and meta["og:image:alt"]
    assert meta["twitter:card"] == "summary_large_image"
    image = meta["og:image"]
    assert image.startswith(url), "the card lives next to its page"
    card = (WEB / page).parent / image[len(url):]
    assert card.exists(), card
    assert _png_size(card) == (1200, 630) == (int(meta["og:image:width"]), int(meta["og:image:height"]))
    assert card.stat().st_size < 300_000, "keep the card small: some apps skip large images"
