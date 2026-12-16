#!/usr/bin/env python3
"""
carpi_beep.py - beeps from the Arduino Modulino Buzzer, so you can hear what CarPi is doing without
looking at the phone. Run by the Bluetooth service (carpi_ble.py), which keeps running even when the
logger can't (no CAN HAT), and already reads the logger's status, the CAN link and the SD card.

    1 short             ready: the logger is running and waiting for the car, the CAN link is up
    2 short             recording: a drive started and its first rows are on the card
    5 quick, higher     sensors ready: the GPS has a fix and the motion sensor is aligned (once a drive;
                        only the parts plugged in count)
    1 long, low         a problem, repeated every 2 minutes while it lasts: no CAN HAT or the CAN link
                        down for 30 s, the logger not running for 60 s, under 1 GB free on the card.
                        A short blip (a bus-off the CAN chip recovers from, the logger restarting) is quiet

The buzzer is chained off the motion sensor's second STEMMA QT socket: I2C bus 6, address 0x1E. A
tone is one 8-byte write, the frequency and then the duration in ms, both 32-bit little-endian (the
Modulino library's tone()); 8 zero bytes stop it. A missing buzzer is just quiet (tried again every
30 s). The phone's Settings tab turns beeps off (~/carpi/beep.json) and plays all four as a test.

Standard library only.
"""
import json
import math
import os
import queue
import struct
import threading
import time
from pathlib import Path

import carpi_imu

BUS, ADDRESS = 6, 0x1E                  # the Modulino Buzzer (0x3C in its library, which halves it)
STOP = bytes(8)
RETRY_S = 30.0
GAP_S = 0.4                             # between two sounds
SETTINGS = Path("~/carpi/beep.json").expanduser()

# name -> [(Hz, ms)], 0 Hz = silence. Every sound is distinct (Yury).
SOUNDS = {
    "ready": [(2000, 150)],
    "recording": [(2000, 120), (0, 120), (2000, 120)],
    "sensors": [(2600, 60), (0, 60)] * 4 + [(2600, 60)],
    "problem": [(800, 1000)],
}
TEST = ["ready", "recording", "sensors", "problem"]

READY_STATES = {"waiting", "detecting", "ignition_off", "logging"}
CAN_OK = {"traffic", "quiet", "checking"}          # carpi_system.obd_verdict
CAN_BAD = {"no_interface", "down", "bus_off"}
GRACE_S = {"can": 30.0, "logger": 60.0, "disk": 0.0}   # how long a problem lasts before it beeps
PROBLEM_EVERY_S = 120.0
MIN_FREE_GB = 1.0


def tone_bytes(freq, ms):
    return struct.pack("<II", int(freq), int(ms))


class Buzzer:
    """The Modulino Buzzer on an I2C bus. found: None until first used, then True / False."""

    def __init__(self, bus=BUS, address=ADDRESS, opener=None, now=time.monotonic):
        self.opener = opener or (lambda: carpi_imu.I2C(bus, address))
        self.now = now
        self.found = None
        self._dev, self._tried = None, -math.inf

    def _close(self):
        if self._dev is not None:
            try:
                self._dev.close()
            except OSError:
                pass
        self._dev = None

    def tone(self, freq, ms):
        """Start a tone; True if the buzzer took it."""
        if self._dev is None:
            if self.found is False and self.now() - self._tried < RETRY_S:
                return False
            self._tried = self.now()
            try:
                self._dev = self.opener()
            except OSError:
                self.found = False
                return False
        try:
            self._dev.send(tone_bytes(freq, ms))
        except OSError:                      # nothing answers at the address (unplugged)
            self.found = False
            self._close()
            return False
        self.found = True
        return True


class Player(threading.Thread):
    """Plays queued sounds one after another, so they never overlap."""

    def __init__(self, buzzer, sleep=time.sleep):
        super().__init__(name="carpi-beep", daemon=True)
        self.buzzer, self.sleep = buzzer, sleep
        self.queue = queue.Queue()

    def play(self, names):
        for name in names:
            if name in SOUNDS:
                self.queue.put(name)

    def play_now(self, name):
        for freq, ms in SOUNDS[name]:
            if freq:
                self.buzzer.tone(freq, ms)
            self.sleep(ms / 1000)
        self.sleep(GAP_S)

    def run(self):
        while True:
            name = self.queue.get()
            if name is None:
                return
            try:
                self.play_now(name)
            except Exception as e:           # one bad sound must not silence the rest
                print(f"carpi-beep: {name}: {type(e).__name__}: {e}", flush=True)

    def stop(self):
        self.queue.put(None)
        if self.is_alive():
            self.join(timeout=10)


class Rules:
    """Which sounds a new reading calls for (see the module docstring). Pure: no clock, no files."""

    def __init__(self):
        self.ready = self.recording = self.sensors_done = False
        self.since = {}                              # problem kind -> when it was first seen
        self.problems, self.problem_at = set(), None

    def _problems(self, now, state, verdict, disk_free_gb):
        """The problems that have lasted their grace time."""
        seen = set()
        if verdict in CAN_BAD:
            seen.add("can")
        elif state in (None, "unknown", "offline"):  # (without can0 the logger can't run: that's "can")
            seen.add("logger")
        if isinstance(disk_free_gb, (int, float)) and disk_free_gb < MIN_FREE_GB:
            seen.add("disk")
        self.since = {kind: self.since.get(kind, now) for kind in seen}
        return {kind for kind in seen if now - self.since[kind] >= GRACE_S[kind]}

    def update(self, now, status, obd, disk_free_gb):
        status = status if isinstance(status, dict) else {}
        obd = obd if isinstance(obd, dict) else {}
        state, verdict = status.get("state"), obd.get("verdict")
        problems = self._problems(now, state, verdict, disk_free_gb)
        out = []
        if state in READY_STATES and verdict in CAN_OK:
            if not self.ready:
                out.append("ready")
            self.ready = True
        elif state not in READY_STATES or "can" in problems:
            self.ready = False                       # a restart or a real outage: "ready" again after

        rows = status.get("rows")
        if state != "logging":
            self.recording = False
        elif not self.recording and isinstance(rows, (int, float)) and rows > 0:
            out.append("recording")                  # a preset rollover keeps "logging": no new beep
            self.recording, self.sensors_done = True, False
        if self.recording and not self.sensors_done and _sensors_ready(status.get("sensors")):
            out.append("sensors")
            self.sensors_done = True

        if problems:
            if problems - self.problems or self.problem_at is None or now - self.problem_at >= PROBLEM_EVERY_S:
                out.append("problem")
                self.problem_at = now
        else:
            self.problem_at = None
        self.problems = problems
        return out


def _sensors_ready(sensors):
    """Every fitted part ready (GPS fix, motion sensor aligned), and at least one fitted."""
    if not isinstance(sensors, dict):
        return False
    gps = (sensors.get("gps") or {}).get("state")
    imu = (sensors.get("imu") or {}).get("state")
    fitted = [s for s in (gps, imu) if s not in (None, "none")]
    return bool(fitted) and gps in (None, "none", "fix") and imu in (None, "none", "aligned")


class Settings:
    """~/carpi/beep.json: {"on": bool}; missing or unreadable = on."""

    def __init__(self, path=SETTINGS):
        self.path = Path(path)
        try:
            self.on = json.loads(self.path.read_text()).get("on", True) is not False
        except (OSError, ValueError, AttributeError):
            self.on = True

    def set(self, on):
        if not isinstance(on, bool):
            raise ValueError("on: true or false")
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps({"on": on}))
        os.replace(tmp, self.path)
        self.on = on


class Beeps:
    """What the Bluetooth service holds: tick() once a second, and the phone's switch and test."""

    def __init__(self, settings=SETTINGS, player=None, buzzer=None):
        self.settings = Settings(settings)
        self.buzzer = buzzer if buzzer is not None else Buzzer()
        self.player = player if player is not None else Player(self.buzzer)
        self.rules = Rules()

    def start(self):
        if isinstance(self.player, threading.Thread):
            self.player.start()

    def tick(self, now, status, snapshot):
        """status: carpi_control's logger status; snapshot: carpi_system.Sampler.snapshot()."""
        snap = snapshot if isinstance(snapshot, dict) else {}
        system = snap.get("system") if isinstance(snap.get("system"), dict) else {}
        sounds = self.rules.update(now, status, snap.get("obd"), system.get("disk_free_gb"))
        if sounds and self.settings.on:
            self.player.play(sounds)
        return sounds

    def status(self):
        word = {None: "unknown", False: "not found", True: "found"}[self.buzzer.found]
        return {"on": self.settings.on, "buzzer": word}

    def set(self, on):
        self.settings.set(on)
        return self.status()

    def test(self):
        """All four sounds, even with beeps off (checking the buzzer)."""
        self.player.play(TEST)
        return self.status()

    def close(self):
        if hasattr(self.player, "stop"):
            self.player.stop()
