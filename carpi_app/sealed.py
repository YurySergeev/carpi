"""The shared GPS tracks, encrypted for the trip through the public carpi-live repo.

deploy/publish.py seals the trimmed tracks (deploy/share_tracks.py) with CARPI_TRACK_KEY, a GitHub secret
of the carpi-data repo; the hosted analyzer has the same key in its Render settings and unseals them into
memory (data.py). Format: MAGIC + 12-byte nonce + AES-256-GCM(gzip(JSON)). The key is 32 random bytes,
base64. Needs the `cryptography` package, imported only when used, so the analyzer on your PC runs
without it.
"""
import base64
import binascii
import gzip
import json
import os

MAGIC = b"CPT1"


def _aes(key):
    try:
        raw = base64.b64decode(key or "", validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("the track key isn't base64") from None
    if len(raw) != 32:
        raise ValueError("the track key must be 32 bytes")
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    return AESGCM(raw)


def new_key():
    return base64.b64encode(os.urandom(32)).decode()


def seal(obj, key):
    nonce = os.urandom(12)
    data = gzip.compress(json.dumps(obj, separators=(",", ":")).encode(), mtime=0)
    return MAGIC + nonce + _aes(key).encrypt(nonce, data, MAGIC)


def unseal(blob, key):
    """The bundle, or ValueError for a wrong key, a damaged file or anything that isn't one."""
    if not isinstance(blob, (bytes, bytearray)) or not blob.startswith(MAGIC) or len(blob) < len(MAGIC) + 12 + 16:
        raise ValueError("not a sealed track file")
    from cryptography.exceptions import InvalidTag
    nonce, body = blob[len(MAGIC):len(MAGIC) + 12], blob[len(MAGIC) + 12:]
    try:
        return json.loads(gzip.decompress(_aes(key).decrypt(nonce, bytes(body), MAGIC)))
    except InvalidTag:
        raise ValueError("wrong track key, or the file was changed") from None
    except (OSError, EOFError, ValueError) as e:
        raise ValueError(f"unreadable track file: {e}") from None
