#!/usr/bin/env python3
"""
carpi_imu.py - the motion sensor (an MPU-6050 on the Pi's second I2C bus, /dev/i2c-6), and its
alignment to the car's directions, for the logger.

Standard library only: I2C goes through the kernel's i2c-dev with fcntl. The chip is set to +-4 g,
+-500 deg/s, a ~21 Hz low-pass filter and 100 samples a second; Reader collects them in a thread and
the logger takes them once per CSV row.

Alignment (the sensor can be mounted any way round). The car's frame is ISO 8855: x forward, y left,
z up. "Up" is the average acceleration over 3 s stopped (the accelerometer reads gravity as 1 g
upward); "forward" is the direction of the horizontal acceleration that follows the car's own speed
changes (OBD dv/dt), from 3 s of clear speeding up or braking while driving straight. Saved to
~/carpi/imu_alignment.json and checked again each drive: the forward acceleration it measures,
against the speed changes, should have a slope near 1 (near 0 if the sensor was turned sideways,
-1 if turned round). Under 0.5, or "up" moving by more than 10 degrees, means the sensor was moved,
and it is aligned again.
"""
import json
import math
import os
import struct
import threading
import time
from pathlib import Path

ADDRESS = 0x68
WHO_AM_I = 0x75
DATA = 0x3B                         # ACCEL_XOUT_H: accel x/y/z, temperature, gyro x/y/z, big-endian
ACCEL_LSB, GYRO_LSB = 8192.0, 65.5  # per g at +-4 g, per deg/s at +-500 deg/s
SETUP = [(0x6B, 0x01),              # PWR_MGMT_1: awake, clocked from the X gyro
         (0x1A, 0x04),              # CONFIG: low-pass ~21 Hz
         (0x19, 9),                 # SMPLRT_DIV: 1 kHz / (1 + 9) = 100 Hz
         (0x1B, 0x08),              # GYRO_CONFIG: +-500 deg/s
         (0x1C, 0x08)]              # ACCEL_CONFIG: +-4 g
I2C_SLAVE = 0x0703
ALIGNMENT = Path("~/carpi/imu_alignment.json").expanduser()
G = 9.80665

STOP_S, MOVE_S = 3.0, 3.0           # stopped / clear speed change needed, seconds
STILL_STD = 0.05                    # g: steadier than this while stopped (idle vibration averages out)
MIN_DVDT = 1.0                      # m/s^2 of speeding up or braking that teaches "forward"
MIN_KPH = 5.0
MAX_YAW = 3.0                       # deg/s: straight enough
RECHECK_SLOPE = 0.5      # measured forward accel / the car's speed change: ~1 when the alignment holds
MOVED_DEG = 10.0


def decode(block):
    """14 bytes from DATA -> (ax, ay, az in g, gx, gy, gz in deg/s)."""
    ax, ay, az, _temp, gx, gy, gz = struct.unpack(">7h", block)
    return (ax / ACCEL_LSB, ay / ACCEL_LSB, az / ACCEL_LSB, gx / GYRO_LSB, gy / GYRO_LSB, gz / GYRO_LSB)


class I2C:
    """One device on a Linux I2C bus (/dev/i2c-N)."""

    def __init__(self, bus, address=ADDRESS):
        import fcntl                                    # Linux only: imported here so tests run anywhere
        self.fd = os.open(f"/dev/i2c-{bus}", os.O_RDWR)
        fcntl.ioctl(self.fd, I2C_SLAVE, address)

    def write(self, reg, value):
        os.write(self.fd, bytes([reg, value]))

    def read(self, reg, n):
        os.write(self.fd, bytes([reg]))
        return os.read(self.fd, n)

    def send(self, data):
        """Write raw bytes in one transaction (no register): the Modulino Buzzer (carpi_beep.py)."""
        os.write(self.fd, bytes(data))

    def close(self):
        os.close(self.fd)


class MPU6050:
    def __init__(self, bus):
        self.bus = bus
        who = bus.read(WHO_AM_I, 1)[0]
        if who != ADDRESS:
            raise OSError(f"not an MPU-6050 (WHO_AM_I 0x{who:02X})")

    def setup(self):
        for reg, value in SETUP:
            self.bus.write(reg, value)

    def read(self):
        return decode(self.bus.read(DATA, 14))

    def close(self):
        self.bus.close()


class Reader(threading.Thread):
    """Samples the sensor `hz` times a second; take() returns the samples since the last call."""

    def __init__(self, bus=6, make=None, hz=100, retry_s=5.0):
        super().__init__(name="carpi-imu", daemon=True)
        self.make = make or (lambda: MPU6050(I2C(bus)))
        self.hz, self.retry_s = hz, retry_s
        self._buf, self._lock, self._halt = [], threading.Lock(), threading.Event()
        self.last_read = None                            # monotonic time of the last good sample

    def run(self):
        while not self._halt.is_set():
            dev = None
            try:
                dev = self.make()
                dev.setup()
                tick = time.monotonic()
                while not self._halt.is_set():
                    sample = dev.read()
                    now = time.monotonic()
                    with self._lock:
                        self._buf.append(sample)
                        del self._buf[:-500]             # nobody took them: keep the last 5 s
                    self.last_read = now
                    tick += 1 / self.hz
                    time.sleep(max(0.0, tick - time.monotonic()))
            except OSError:
                pass
            finally:
                if dev is not None:
                    try:
                        dev.close()
                    except OSError:
                        pass
            self._halt.wait(self.retry_s)

    def take(self):
        with self._lock:
            out, self._buf = self._buf, []
        return out

    def peek(self):
        with self._lock:
            return list(self._buf)

    def ok(self, now=None):
        now = time.monotonic() if now is None else now
        return self.last_read is not None and now - self.last_read < 1.0

    def stop(self):
        self._halt.set()
        self.join(timeout=3)


# ---------- vectors ----------

def dot(a, b):
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def cross(a, b):
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def scale(a, k):
    return (a[0] * k, a[1] * k, a[2] * k)


def sub(a, b):
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def norm(a):
    return math.sqrt(dot(a, a))


def unit(a):
    n = norm(a)
    return scale(a, 1 / n) if n > 0 else None


def mean(vs):
    n = len(vs)
    return (sum(v[0] for v in vs) / n, sum(v[1] for v in vs) / n, sum(v[2] for v in vs) / n)


def _slope(pairs):
    """Least-squares slope through the origin of x against y, for (x, y) pairs: works even when
    every pair has the same sign (a correlation wouldn't)."""
    syy = sum(y * y for _, y in pairs)
    return sum(x * y for x, y in pairs) / syy if syy > 0 else 0.0


class Aligner:
    """The sensor's mounting, learned and kept up to date (see the module docstring)."""

    def __init__(self, path=ALIGNMENT):
        self.path = Path(path) if path else None
        self.up = self.forward = None
        self.bias, self.g0 = (0.0, 0.0, 0.0), 1.0
        self.source, self.aligned_at = None, None
        self._still, self._still_s = [], 0.0
        self._sum, self._sum_s = (0.0, 0.0, 0.0), 0.0
        self._pairs, self._pairs_s = [], 0.0
        self._verified = False
        self._load()

    def _load(self):
        try:
            d = json.loads(self.path.read_text())
            up, fwd = unit(tuple(d["up"])), unit(tuple(d["forward"]))
            bias, g0 = tuple(float(x) for x in d["bias"]), float(d["g0"])
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            return
        if up and fwd and len(bias) == 3 and 0.5 < g0 < 1.5:
            self.up, self.forward, self.bias, self.g0, self.source = up, fwd, bias, g0, "saved"

    def save(self):
        if not self.path:
            return
        tmp = self.path.with_name(self.path.name + ".tmp")
        try:
            tmp.write_text(json.dumps({"up": [round(x, 5) for x in self.up],
                                       "forward": [round(x, 5) for x in self.forward],
                                       "bias": [round(x, 3) for x in self.bias], "g0": round(self.g0, 4)}))
            os.replace(tmp, self.path)
        except OSError:
            pass

    @property
    def aligned(self):
        return self.up is not None and self.forward is not None

    def feed(self, acc, gyro, kph, dvdt, dt, t=None):
        """One row's average acceleration (g) and rotation (deg/s), the car's speed (km/h), how fast
        that speed is changing (m/s^2, None if unknown) and the row's length (s)."""
        if kph == 0:
            self._still.append((acc, gyro))
            self._still_s += dt
            if self._still_s >= STOP_S:
                accs = [a for a, _ in self._still]
                mags = [norm(a) for a in accs]
                m = sum(mags) / len(mags)
                if math.sqrt(sum((x - m) ** 2 for x in mags) / len(mags)) < STILL_STD:
                    self._set_up(unit(mean(accs)), mean([g for _, g in self._still]), m)
        else:
            self._still, self._still_s = [], 0.0
        if (self.up is None or kph is None or kph < MIN_KPH or dvdt is None or abs(dvdt) < MIN_DVDT
                or abs(self.yaw(gyro)) > MAX_YAW):
            return
        h = sub(acc, scale(self.up, dot(acc, self.up)))           # the horizontal part
        if self.forward is None:
            self._sum = (self._sum[0] + h[0] * dvdt, self._sum[1] + h[1] * dvdt, self._sum[2] + h[2] * dvdt)
            self._sum_s += dt
            if self._sum_s >= MOVE_S:
                f = unit(sub(self._sum, scale(self.up, dot(self._sum, self.up))))
                if f:
                    self.forward, self.source, self.aligned_at, self._verified = f, "this drive", t, True
                    self.save()
        elif not self._verified:
            self._pairs.append((dot(h, self.forward) * G, dvdt))
            self._pairs_s += dt
            if self._pairs_s >= MOVE_S:
                if _slope(self._pairs) < RECHECK_SLOPE:
                    self._forget_forward()                     # the sensor was moved: learn it again
                else:
                    self._verified = True

    def _set_up(self, up, gyro_mean, g0):
        if up is None:
            return
        if self.up is not None and math.degrees(math.acos(max(-1.0, min(1.0, dot(up, self.up))))) > MOVED_DEG:
            self._forget_forward()
        self.up, self.bias, self.g0 = up, gyro_mean, g0
        if self.forward is not None:                              # keep it level with the new "up"
            self.forward = unit(sub(self.forward, scale(up, dot(self.forward, up)))) or self.forward

    def _forget_forward(self):
        self.forward, self.source, self.aligned_at = None, None, None
        self._sum, self._sum_s, self._pairs, self._pairs_s, self._verified = (0.0, 0.0, 0.0), 0.0, [], 0.0, False

    def to_car(self, acc):
        """(forward, left, up without gravity) in g, or None until aligned."""
        if not self.aligned:
            return None
        left = cross(self.up, self.forward)
        return (dot(acc, self.forward), dot(acc, left), dot(acc, self.up) - self.g0)

    def yaw(self, gyro):
        """Turning rate in deg/s, positive turning left (0 until "up" is known)."""
        return dot(sub(gyro, self.bias), self.up) if self.up is not None else 0.0

    def meta(self):
        r = lambda v: [round(x, 4) for x in v] if v else None
        return {"aligned": self.aligned, "aligned_at_s": self.aligned_at, "up": r(self.up),
                "forward": r(self.forward), "source": self.source}
