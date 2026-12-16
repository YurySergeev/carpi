#!/usr/bin/env python3
"""
carpi_gps.py - the USB GPS (Adafruit Ultimate GPS with USB: an MTK3339 receiver behind a CP2102N
USB-serial chip): its NMEA sentences, the latest fix, and a reader thread for the logger.

Standard library only. The receiver starts at 9600 baud and 1 fix a second; connect() moves it to
115,200 baud, 10 fixes a second, and only the two sentences used here: RMC (time, date, position,
speed, heading) and GGA (fix quality, satellites, HDOP, altitude). A fix needs a valid RMC and a GGA
with quality >= 1 for the same fix time (to the hundredth of a second). Every sentence's checksum is checked.

    r = Reader(find_port()); r.start()
    r.tracker.latest(time.monotonic())   # {"t", "utc", "lat", "lon", "kph", "heading", "alt_m", "sats", "hdop"}
    r.tracker.state(time.monotonic())    # ("fix" | "searching" | "none", sats, hdop)

The position never leaves this process except into the drive's private track file (carpi_sensors).
"""
import calendar
import glob
import os
import threading
import time
from pathlib import Path

UDEV_NAME = Path("/dev/carpi-gps")          # pi-setup/60-carpi-sensors.rules
BY_ID = Path("/dev/serial/by-id")
KNOTS_TO_KPH = 1.852
BAUDS = (115200, 9600)
SILENCE_S = 3.0                              # no sentence for this long: reconnect
STALE_S = 5.0                                # no sentence at all for this long: state "none"


def checksum(body):
    """The NMEA checksum of the text between $ and *: XOR of its bytes, as two hex digits."""
    x = 0
    for b in body.encode("ascii"):
        x ^= b
    return f"{x:02X}"


def command(body):
    return f"${body}*{checksum(body)}\r\n"


BAUD_COMMAND = command("PMTK251,115200")
SETUP = [command("PMTK314,0,1,0,1,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0"),     # RMC and GGA only
         command("PMTK220,100")]                                       # a fix every 100 ms


def _body(line):
    line = line.strip()
    if not line.startswith("$") or "*" not in line:
        return None
    body, _, given = line[1:].partition("*")
    try:
        body.encode("ascii")
    except UnicodeEncodeError:
        return None
    return body if given[:2].upper() == checksum(body) else None


def _num(s):
    return float(s) if s else None


def _coord(value, hemi, degree_digits):
    """ddmm.mmmm / dddmm.mmmm + N/S/E/W -> signed degrees."""
    if not value or not hemi:
        return None
    d = float(value[:degree_digits]) + float(value[degree_digits:]) / 60
    return -d if hemi in "SW" else d


def _utc(hhmmss, ddmmyy):
    if len(hhmmss) < 6 or len(ddmmyy) != 6:
        return None
    sec = float(hhmmss[4:])
    yy = int(ddmmyy[4:])
    year = 1900 + yy if yy >= 80 else 2000 + yy       # NMEA years have two digits
    t = calendar.timegm((year, int(ddmmyy[2:4]), int(ddmmyy[:2]), int(hhmmss[:2]), int(hhmmss[2:4]), int(sec)))
    return t + (sec - int(sec))


def parse(line):
    """("RMC" | "GGA", fields) for a good sentence; None for anything else (bad checksum, other
    sentences, garbage, broken numbers)."""
    body = _body(line)
    if body is None:
        return None
    f = body.split(",")
    kind = f[0][2:]
    try:
        if kind == "RMC" and len(f) >= 10:
            valid = f[2] == "A"
            return "RMC", {"hhmmss": f[1], "valid": valid,
                           "lat": _coord(f[3], f[4], 2) if valid else None,
                           "lon": _coord(f[5], f[6], 3) if valid else None,
                           "kph": _num(f[7]) * KNOTS_TO_KPH if f[7] else None,
                           "heading": _num(f[8]), "utc": _utc(f[1], f[9])}
        if kind == "GGA" and len(f) >= 10:
            return "GGA", {"hhmmss": f[1], "quality": int(f[6] or 0),
                           "sats": int(f[7]) if f[7] else None, "hdop": _num(f[8]), "alt_m": _num(f[9])}
    except (ValueError, IndexError):
        return None
    return None


class Tracker:
    """The latest fix from RMC + GGA pairs, and the receiver's state. Thread-safe."""

    def __init__(self):
        self._lock = threading.Lock()
        self._rmc = self._gga = self._fix = None
        self._heard = None                    # monotonic time of the last good sentence

    def feed(self, line, t):
        p = parse(line)
        if p is None:
            return False
        kind, f = p
        with self._lock:
            self._heard = t
            if kind == "RMC":
                self._rmc = (t, f)
            else:
                self._gga = (t, f)
            if self._rmc and self._gga and self._rmc[1]["hhmmss"] == self._gga[1]["hhmmss"]:
                (t1, r), (t2, g) = self._rmc, self._gga
                if r["valid"] and g["quality"] >= 1 and r["lat"] is not None:
                    self._fix = {"t": max(t1, t2), "utc": r["utc"], "lat": r["lat"], "lon": r["lon"],
                                 "kph": r["kph"], "heading": r["heading"], "alt_m": g["alt_m"],
                                 "sats": g["sats"], "hdop": g["hdop"]}
        return True

    def latest(self, now, max_age=0.5):
        with self._lock:
            fix = self._fix
        return dict(fix) if fix and now - fix["t"] <= max_age else None

    def state(self, now):
        """("fix" | "searching" | "none", satellites, HDOP)."""
        with self._lock:
            heard, gga = self._heard, self._gga
        if heard is None or now - heard > STALE_S:
            return ("none", None, None)
        fix = self.latest(now, max_age=2.0)
        if fix:
            return ("fix", fix["sats"], fix["hdop"])
        return ("searching", gga[1]["sats"] if gga else None, None)


# ---------- the serial port ----------

class Serial:
    """A raw serial port (termios), read a line at a time."""

    def __init__(self, path, baud):
        import termios                                  # Linux only: imported here so tests run anywhere
        import tty
        self.baud = baud
        self.fd = os.open(path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        tty.setraw(self.fd)
        attrs = termios.tcgetattr(self.fd)
        speed = getattr(termios, f"B{baud}")
        attrs[4] = attrs[5] = speed
        attrs[2] |= termios.CLOCAL | termios.CREAD
        termios.tcsetattr(self.fd, termios.TCSANOW, attrs)
        termios.tcflush(self.fd, termios.TCIOFLUSH)
        self._buf = b""

    def read_line(self, timeout):
        import select
        end = time.monotonic() + timeout
        while b"\n" not in self._buf:
            left = end - time.monotonic()
            if left <= 0 or not select.select([self.fd], [], [], left)[0]:
                return None
            chunk = os.read(self.fd, 512)
            if not chunk:
                raise OSError("the GPS went away")
            self._buf += chunk
        line, _, self._buf = self._buf.partition(b"\n")
        return line.decode("ascii", errors="replace")

    def write(self, text):
        os.write(self.fd, text.encode("ascii"))

    def close(self):
        try:
            os.close(self.fd)
        except OSError:
            pass


def _speaks(port, listen_s):
    end = time.monotonic() + listen_s
    while time.monotonic() < end:
        line = port.read_line(max(0.01, end - time.monotonic()))
        if line is not None and parse(line):
            return True
    return False


def connect(path, opener=Serial, listen_s=2.5):
    """An open port at 115,200 baud, set to RMC + GGA at 10 Hz. Finds the receiver at either rate
    (it forgets 115,200 when it loses power); OSError if it says nothing either way."""
    for baud in BAUDS:
        port = opener(path, baud)
        if not _speaks(port, listen_s):
            port.close()
            continue
        if baud != 115200:
            port.write(BAUD_COMMAND)
            time.sleep(0.1)
            port.close()
            port = opener(path, 115200)
            if not _speaks(port, listen_s):
                port.close()
                raise OSError("the GPS didn't come back at 115200 baud")
        for line in SETUP:
            port.write(line)
        return port
    raise OSError("no GPS sentences at 115200 or 9600 baud")


def find_port(udev=UDEV_NAME, by_id=BY_ID):
    """The GPS's serial port: the udev name, else a CP210x under /dev/serial/by-id; None if neither."""
    if Path(udev).exists():
        return str(udev)
    hits = sorted(glob.glob(str(Path(by_id) / "*CP210*")))
    return hits[0] if hits else None


class Reader(threading.Thread):
    """Reads the GPS forever, feeding a Tracker; reconnects after silence or an unplug."""

    def __init__(self, path, opener=Serial, retry_s=5.0, listen_s=2.5):
        super().__init__(name="carpi-gps", daemon=True)
        self.path, self.opener, self.retry_s, self.listen_s = path, opener, retry_s, listen_s
        self.tracker = Tracker()
        self._halt = threading.Event()

    def run(self):
        while not self._halt.is_set():
            port = None
            try:
                port = connect(self.path, self.opener, self.listen_s)
                quiet_since = time.monotonic()
                while not self._halt.is_set():
                    line = port.read_line(0.5)
                    now = time.monotonic()
                    if line is not None and self.tracker.feed(line, now):
                        quiet_since = now
                    elif now - quiet_since > SILENCE_S:
                        break
            except OSError:
                pass
            finally:
                if port is not None:
                    port.close()
            self._halt.wait(self.retry_s)

    def stop(self):
        self._halt.set()
        self.join(timeout=3)
