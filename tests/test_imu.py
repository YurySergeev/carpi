"""carpi_imu.py: the MPU-6050 (over a fake I2C bus) and the alignment to the car's directions."""
import json
import math
import random
import struct
import time

import pytest

import carpi_imu as imu

DT = 0.13
G = 9.80665


def raw(ax, ay, az, gx=0.0, gy=0.0, gz=0.0, temp=0):
    return struct.pack(">7h", round(ax * 8192), round(ay * 8192), round(az * 8192), temp,
                       round(gx * 65.5), round(gy * 65.5), round(gz * 65.5))


def test_decoding_scales_to_g_and_degrees_a_second():
    assert imu.decode(raw(1.0, 0.0, -1.0, 10.0, 0.0, -10.0)) == pytest.approx((1.0, 0.0, -1.0, 10.0, 0.0, -10.0), abs=0.01)


class FakeI2C:
    def __init__(self, who=0x68, samples=()):
        self.who, self.samples, self.writes = who, list(samples), []

    def write(self, reg, value):
        self.writes.append((reg, value))

    def read(self, reg, n):
        if reg == 0x75:
            return bytes([self.who])
        assert reg == 0x3B and n == 14
        return self.samples.pop(0) if self.samples else raw(0, 0, 1)

    def close(self):
        pass


def test_setup_wakes_the_chip_and_sets_its_ranges_and_filter():
    bus = FakeI2C()
    dev = imu.MPU6050(bus)
    dev.setup()
    assert bus.writes == [(0x6B, 0x01), (0x1A, 0x04), (0x19, 9), (0x1B, 0x08), (0x1C, 0x08)]
    assert dev.read() == pytest.approx((0, 0, 1, 0, 0, 0))


def test_another_chip_at_that_address_is_refused():
    with pytest.raises(OSError, match="not an MPU-6050"):
        imu.MPU6050(FakeI2C(who=0x12))


def test_the_reader_collects_samples_until_taken():
    bus = FakeI2C(samples=[raw(0.1, 0, 1)] * 5)
    r = imu.Reader(make=lambda: imu.MPU6050(bus), hz=200)
    r.start()
    end = time.monotonic() + 2
    while time.monotonic() < end and len(r.peek()) < 10:
        time.sleep(0.01)
    got = r.take()
    r.stop()
    assert len(got) >= 10 and got[0] == pytest.approx((0.1, 0, 1, 0, 0, 0), abs=0.001)
    assert len(r.take()) < len(got)                     # taken samples are gone


# ---------- alignment ----------

def rotation(seed):
    """A random mounting: the sensor's axes in the car's frame (x forward, y left, z up)."""
    rng = random.Random(seed)
    ax = [rng.gauss(0, 1) for _ in range(3)]
    n = math.sqrt(sum(a * a for a in ax))
    x, y, z = (a / n for a in ax)
    th = rng.uniform(0, 2 * math.pi)
    c, s, C = math.cos(th), math.sin(th), 1 - math.cos(th)
    return [[c + x * x * C, x * y * C - z * s, x * z * C + y * s],
            [y * x * C + z * s, c + y * y * C, y * z * C - x * s],
            [z * x * C - y * s, z * y * C + x * s, c + z * z * C]]


def to_sensor(m, v):
    """A car-frame vector as the sensor reads it (the transpose of the mounting)."""
    return tuple(sum(m[r][c] * v[r] for r in range(3)) for c in range(3))


def drive(aligner, m, seed=1, noise=0.01):
    """A stop, then speeding up and braking in a straight line."""
    rng = random.Random(seed)
    jitter = lambda v: tuple(x + rng.gauss(0, noise) for x in v)
    for _ in range(40):                                                   # 5 s stopped, idling
        aligner.feed(jitter(to_sensor(m, (0, 0, 1))), (0, 0, 0), 0, 0.0, DT)
    kph = 10.0
    for k in range(80):                                                   # speeding up, then braking
        dvdt = 2.0 if k < 40 else -3.0
        kph += dvdt * DT * 3.6
        aligner.feed(jitter(to_sensor(m, (dvdt / G, 0, 1))), (0, 0, 0), kph, dvdt, DT)


@pytest.mark.parametrize("seed", range(6))
def test_any_mounting_is_aligned_from_a_stop_and_a_few_speed_changes(seed, tmp_path):
    m = rotation(seed)
    a = imu.Aligner(tmp_path / "align.json")
    assert not a.aligned and a.to_car(to_sensor(m, (0, 0, 1))) is None
    drive(a, m, seed)
    assert a.aligned and a.meta()["source"] == "this drive"
    long_, left, vert = a.to_car(to_sensor(m, (0.30, -0.20, 1.0)))
    assert (long_, left, vert) == pytest.approx((0.30, -0.20, 0.0), abs=0.02)
    assert a.yaw(to_sensor(m, (0, 0, 10.0))) == pytest.approx(10.0, abs=0.3)     # turning left is positive


def test_an_alignment_is_saved_and_used_next_time(tmp_path):
    m = rotation(7)
    drive(imu.Aligner(tmp_path / "align.json"), m)
    saved = json.loads((tmp_path / "align.json").read_text())
    assert set(saved) == {"up", "forward", "bias", "g0"}
    b = imu.Aligner(tmp_path / "align.json")
    assert b.aligned and b.meta()["source"] == "saved"
    assert b.to_car(to_sensor(m, (0.25, 0.0, 1.0)))[0] == pytest.approx(0.25, abs=0.02)


def test_a_moved_sensor_is_noticed_and_aligned_again(tmp_path):
    drive(imu.Aligner(tmp_path / "align.json"), rotation(3))
    b = imu.Aligner(tmp_path / "align.json")
    m2 = rotation(11)                                    # re-mounted another way
    drive(b, m2, seed=5)
    drive(b, m2, seed=6)
    assert b.meta()["source"] == "this drive"
    assert b.to_car(to_sensor(m2, (0.3, 0.1, 1.0))) == pytest.approx((0.3, 0.1, 0.0), abs=0.03)


def test_a_drive_that_only_speeds_up_keeps_a_good_alignment(tmp_path):
    m = rotation(4)
    drive(imu.Aligner(tmp_path / "align.json"), m)
    b = imu.Aligner(tmp_path / "align.json")
    rng = random.Random(9)
    for _ in range(60):                                                   # 8 s of steady speeding up only
        dvdt = 1.6 + rng.uniform(-0.1, 0.1)
        b.feed(to_sensor(m, (dvdt / G + rng.gauss(0, 0.01), 0, 1)), (0, 0, 0), 40, dvdt, DT)
    assert b.aligned and b.meta()["source"] == "saved" and b._verified


def test_turning_or_crawling_doesnt_teach_it_forward(tmp_path):
    m = rotation(2)
    a = imu.Aligner(tmp_path / "align.json")
    for _ in range(40):
        a.feed(to_sensor(m, (0, 0, 1)), (0, 0, 0), 0, 0.0, DT)
    for _ in range(100):                                                  # slow, or turning hard
        a.feed(to_sensor(m, (0.2, 0.3, 1)), to_sensor(m, (0, 0, 20)), 30, 2.0, DT)
        a.feed(to_sensor(m, (0.2, 0, 1)), (0, 0, 0), 3, 2.0, DT)
    assert a.up is not None and not a.aligned


def test_a_garbled_saved_file_starts_over(tmp_path):
    (tmp_path / "align.json").write_text("{nope")
    assert not imu.Aligner(tmp_path / "align.json").aligned
