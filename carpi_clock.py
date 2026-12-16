#!/usr/bin/env python3
"""
carpi_clock.py - where the Pi's time came from, the PiRTC clock chip, and setting the time from the
GPS. Used by the logger (which has CAP_SYS_TIME); standard library only.

The source, best first:
    ntp    systemd-timesyncd synced over the internet (/run/systemd/timesync/synchronized)
    gps    the logger set or confirmed the time from a GPS fix (/run/carpi/clock_from_gps)
    phone  the phone page set it (carpi_admin.py, /run/carpi/clock_from_phone)
    rtc    the logger set it from the PiRTC at start-up (/run/carpi/clock_from_rtc)
    none   only the time saved at the last shutdown: drives may be named for the wrong time

The PiRTC's driver loads as a module, so Linux doesn't take the time from it at boot; the logger
does, in Clock.at_start(). It trusts the chip only when CarPi itself last set it from a trusted
source (~/carpi/rtc.json records when), its time isn't behind that, nor behind the time saved at
shutdown, and the year is 2026 or later (a dead cell restarts at 2000). keep_rtc() writes the chip
whenever the time is good (internet, GPS or phone), once per source per logger run.

from_gps() runs once per boot, from the first good fix: if the time didn't come from the internet
or the phone, it steps the clock when it is more than a second off, then writes the chip. A fix
dated before 2026 is ignored (old receivers can roll back 19.6 years).
"""
import calendar
import json
import os
import struct
import time
from pathlib import Path

SYNCED = Path("/run/systemd/timesync/synchronized")
FROM_GPS = Path("/run/carpi/clock_from_gps")
FROM_PHONE = Path("/run/carpi/clock_from_phone")      # written by carpi_admin.py
FROM_RTC = Path("/run/carpi/clock_from_rtc")
RECORD = Path("~/carpi/rtc.json").expanduser()
RTC_DEV = Path("/dev/rtc0")
MIN_YEAR = 2026
STEP_S = 1.0

# struct rtc_time: nine ints (sec, min, hour, mday, mon 0-11, year-1900, wday Sun=0, yday 0-365, isdst)
RTC_TIME = struct.Struct("9i")
RTC_RD_TIME = (2 << 30) | (RTC_TIME.size << 16) | (ord("p") << 8) | 0x09    # _IOR('p', 0x09, rtc_time)
RTC_SET_TIME = (1 << 30) | (RTC_TIME.size << 16) | (ord("p") << 8) | 0x0A   # _IOW('p', 0x0a, rtc_time)


def source(synced=SYNCED, gps=FROM_GPS, phone=FROM_PHONE, rtc=FROM_RTC):
    for name, path in (("ntp", synced), ("gps", gps), ("phone", phone), ("rtc", rtc)):
        if Path(path).exists():
            return name
    return "none"


def pack_rtc(t):
    g = time.gmtime(round(t))
    return RTC_TIME.pack(g.tm_sec, g.tm_min, g.tm_hour, g.tm_mday, g.tm_mon - 1, g.tm_year - 1900,
                         (g.tm_wday + 1) % 7, g.tm_yday - 1, 0)


def unpack_rtc(raw):
    sec, mins, hour, mday, mon, year, *_ = RTC_TIME.unpack(bytes(raw))
    return calendar.timegm((year + 1900, mon + 1, mday, hour, mins, sec))


def read_rtc(dev=RTC_DEV):
    """The chip's time (UTC epoch seconds). OSError if there's no chip or its time is invalid
    (the driver refuses to read a clock whose oscillator stopped)."""
    fd = os.open(dev, os.O_RDONLY)                    # no chip (or a PC): OSError here
    try:
        import fcntl                                  # Linux only: imported here so tests run anywhere
        buf = bytearray(RTC_TIME.size)
        fcntl.ioctl(fd, RTC_RD_TIME, buf, True)
        return unpack_rtc(buf)
    finally:
        os.close(fd)


def write_rtc(dev, t):
    """Set the chip to t (UTC). Needs CAP_SYS_TIME."""
    fd = os.open(dev, os.O_RDONLY)
    try:
        import fcntl
        fcntl.ioctl(fd, RTC_SET_TIME, pack_rtc(t))
    finally:
        os.close(fd)


def _settime(t):
    time.clock_settime(time.CLOCK_REALTIME, t)


def _year(t):
    return time.gmtime(t).tm_year


class Clock:
    def __init__(self, rtc_dev=RTC_DEV, record=RECORD, synced=SYNCED, gps=FROM_GPS, phone=FROM_PHONE,
                 rtc=FROM_RTC, now=time.time, set_time=_settime, read_rtc=read_rtc, write_rtc=write_rtc,
                 log=print):
        self.rtc_dev, self.record = Path(rtc_dev), Path(record)
        self.markers = (Path(synced), Path(gps), Path(phone), Path(rtc))
        self.now, self.set_time, self.read_rtc, self.write_rtc, self.log = now, set_time, read_rtc, write_rtc, log
        self._kept = None              # the source last written to the chip
        self._gps_done = False

    def source(self):
        return source(*self.markers)

    def _mark(self, path, t):
        try:
            path.write_text(f"{t:.0f}\n")
        except OSError:
            pass

    def trusted_rtc(self):
        """The chip's time if it can be trusted (see the module docstring), else None."""
        try:
            t = self.read_rtc(self.rtc_dev)
            rec = json.loads(self.record.read_text())
            set_at = float(rec["set_at"])
        except (OSError, ValueError, TypeError, KeyError):
            return None
        if _year(t) < MIN_YEAR or t < set_at - 1 or t < self.now() - 2:
            return None
        return t

    def at_start(self):
        """Take the time from the chip if nothing better has set it; returns the source."""
        if self.source() == "none":
            t = self.trusted_rtc()
            if t is not None:
                try:
                    if t > self.now() + STEP_S:
                        self.set_time(t)
                    self._mark(self.markers[3], t)
                except OSError as e:
                    self.log(f"can't set the clock from the RTC ({e}): no permission? run sudo ~/carpi/pi-setup/install.sh")
        self.keep_rtc()
        return self.source()

    def _write_chip(self, src):
        t = self.now()
        try:
            self.write_rtc(self.rtc_dev, t)
        except OSError:
            return False                   # no chip fitted (or no permission): nothing to keep
        tmp = self.record.with_name(self.record.name + ".tmp")
        try:
            tmp.write_text(json.dumps({"set_at": round(t, 3), "source": src}))
            os.replace(tmp, self.record)
        except OSError:
            return False
        self._kept = src
        return True

    def keep_rtc(self):
        """Write the chip from a trusted clock, once per source."""
        src = self.source()
        if src in ("ntp", "gps", "phone") and self._kept != src:
            self._write_chip(src)

    def from_gps(self, gps_now):
        """A good fix's time (UTC epoch seconds, as of now). True if it set or confirmed the clock."""
        if self._gps_done or _year(gps_now) < MIN_YEAR:
            return False
        if self.source() not in ("none", "rtc"):
            return False
        self._gps_done = True
        try:
            if abs(gps_now - self.now()) > STEP_S:
                self.set_time(gps_now)
        except OSError as e:
            self.log(f"can't set the clock from the GPS ({e}): no permission? run sudo ~/carpi/pi-setup/install.sh")
            return False
        self._mark(self.markers[1], gps_now)
        self._write_chip("gps")
        return True
