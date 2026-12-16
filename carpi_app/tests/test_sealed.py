"""carpi_app/sealed.py: the shared GPS tracks travel encrypted through the public carpi-live repo."""
import base64

import pytest

from carpi_app import sealed

BUNDLE = {"version": 1, "drives": {"2026-12-01/drive-080000": [[[120.0, 41.53412, -81.45678], [121.0, 41.5342, -81.4567]]]}}


def test_a_sealed_bundle_opens_with_its_key_only():
    key = sealed.new_key()
    assert len(base64.b64decode(key)) == 32
    blob = sealed.seal(BUNDLE, key)
    assert sealed.unseal(blob, key) == BUNDLE
    with pytest.raises(ValueError):
        sealed.unseal(blob, sealed.new_key())


def test_nothing_readable_is_left_in_the_sealed_file():
    blob = sealed.seal(BUNDLE, sealed.new_key())
    assert blob.startswith(sealed.MAGIC)
    for needle in (b"41.53", b"-81.45", b"drive-080000", b"drives", b"\x1f\x8b"):
        assert needle not in blob
    assert sealed.seal(BUNDLE, sealed.new_key()) != blob                      # a fresh nonce every time


@pytest.mark.parametrize("bad", [b"", b"nope", sealed.MAGIC + b"short"])
def test_anything_wrong_is_a_value_error(bad):
    with pytest.raises(ValueError):
        sealed.unseal(bad, sealed.new_key())


def test_a_tampered_file_or_bad_key_is_refused():
    key = sealed.new_key()
    blob = bytearray(sealed.seal(BUNDLE, key))
    blob[-1] ^= 1
    with pytest.raises(ValueError):
        sealed.unseal(bytes(blob), key)
    for key in ("", "not base64!", base64.b64encode(b"short").decode()):
        with pytest.raises(ValueError):
            sealed.seal(BUNDLE, key)
