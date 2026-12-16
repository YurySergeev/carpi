"""The public route map's login: the password (printed on Yury's resume), a limit on wrong tries, and an
alert to Yury's phone (ntfy) on every successful login, to see whether anyone looks. Standard library only.

Render settings (made by deploy/route_setup.py; see config.py):
  CARPI_ROUTE_PASSWORD   pbkdf2_sha256$<iterations>$<salt>$<hash>: the password itself is never stored
  CARPI_NTFY             https://ntfy.sh/<long random topic>: where alerts go (empty: no alerts)
The login lasts until the browser is closed (a Flask session cookie signed with a secret derived from the
track key). Alerts carry the browser and the site the visitor came from: no address, no location.
"""
import base64
import binascii
import hashlib
import hmac
import os
import threading
import time
import urllib.request
from collections import defaultdict, deque
from urllib.parse import urlparse

ITERATIONS = 200_000           # ~1 s on Render's small CPU share; the password is on a resume anyway
TRIES, TRY_WINDOW_S = 5, 600   # wrong passwords per address, then wait
ALERT_TITLE = "CarPi route map opened"
TYPED = "typed or pasted the address"


def hash_password(password, salt=None, iterations=ITERATIONS):
    salt = salt or os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
    return f"pbkdf2_sha256${iterations}${base64.b64encode(salt).decode()}${base64.b64encode(digest).decode()}"


def check_password(password, stored):
    """True only for the right password and a well-formed setting."""
    if not isinstance(password, str) or not password or not isinstance(stored, str):
        return False
    parts = stored.split("$")
    if len(parts) != 4 or parts[0] != "pbkdf2_sha256":
        return False
    try:
        iterations = int(parts[1])
        salt = base64.b64decode(parts[2], validate=True)
        want = base64.b64decode(parts[3], validate=True)
    except (ValueError, binascii.Error):
        return False
    if not 1 <= iterations <= 10_000_000 or not salt or not want:
        return False
    got = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
    return hmac.compare_digest(got, want)


class Limiter:
    """Wrong tries per address: blocked after TRIES within TRY_WINDOW_S."""

    def __init__(self, tries=TRIES, window_s=TRY_WINDOW_S, now=time.monotonic):
        self.tries, self.window_s, self.now = tries, window_s, now
        self._fails = defaultdict(deque)
        self._lock = threading.Lock()

    def _prune(self, key):
        q, cutoff = self._fails[key], self.now() - self.window_s
        while q and q[0] < cutoff:
            q.popleft()
        if not q:
            del self._fails[key]
        return q

    def blocked(self, key):
        with self._lock:
            return len(self._prune(key)) >= self.tries

    def fail(self, key):
        with self._lock:
            self._fails[key].append(self.now())
            if len(self._fails) > 10_000:            # someone cycling addresses: forget the old ones
                for k in list(self._fails):
                    self._prune(k)


def client_address(headers, remote):
    """The visitor's address as Render's proxy reports it (only used for the try limit, never stored)."""
    fwd = (headers.get("X-Forwarded-For") or "") if headers else ""
    first = fwd.split(",")[0].strip()
    return first or remote or "?"


def browser(ua):
    """'Chrome on Windows', 'Safari on iPhone', 'a bot', ..."""
    ua = ua or ""
    low = ua.lower()
    if any(w in low for w in ("bot", "crawl", "spider", "slurp", "preview")):
        return "a bot"
    name = next((n for key, n in (("Edg/", "Edge"), ("OPR/", "Opera"), ("Firefox/", "Firefox"), ("FxiOS", "Firefox"),
                                  ("CriOS", "Chrome"), ("Chrome/", "Chrome"), ("Safari/", "Safari")) if key in ua), None)
    system = next((s for key, s in (("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android"), ("CrOS", "ChromeOS"),
                                    ("Windows", "Windows"), ("Macintosh", "Mac"), ("Mac OS X", "Mac"),
                                    ("Linux", "Linux")) if key in ua), None)
    if name and system:
        return f"{name} on {system}"
    if name or system:
        return name or f"a browser on {system}"
    return "an unknown browser"


def _host(url):
    try:
        host = urlparse(url or "").hostname or ""
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host


def came_from(referrer, own_host):
    host = _host(referrer)
    own = own_host[4:] if (own_host or "").startswith("www.") else (own_host or "")
    return f"came from {host}" if host and host != own else TYPED


def alert_text(ua, referrer, own_host):
    return f"{browser(ua)} · {came_from(referrer, own_host)}"


def deliver(url, text, opener=None):
    """POST the alert to the ntfy topic. True if it went; a failure is printed, never raised."""
    if not url:
        return False
    req = urllib.request.Request(url, data=text.encode(), method="POST",
                                 headers={"Title": ALERT_TITLE, "Tags": "red_car",
                                          "Content-Type": "text/plain; charset=utf-8"})
    try:
        with (opener or urllib.request.urlopen)(req, timeout=10):
            pass
    except Exception as e:                       # the visitor is already in; just note it
        print(f"carpi route: alert failed: {type(e).__name__}: {e}", flush=True)
        return False
    return True


def send_alert(url, text, opener=None):
    """deliver() in the background, so the login doesn't wait for ntfy."""
    t = threading.Thread(target=deliver, args=(url, text, opener), name="carpi-alert", daemon=True)
    t.start()
    return t


def session_secret(track_key):
    """The login cookie's signing secret: derived from the track key, so Render needs no extra setting."""
    if not track_key:
        return None
    return hmac.new(track_key.encode(), b"carpi route session", hashlib.sha256).hexdigest()
