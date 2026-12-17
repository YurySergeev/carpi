"""probe_rate.py: how fast rows can go (the gap between reply frames, and request packing)."""
import uuid

import can
import pytest

import carpi_logger as cl
import probe_rate as pr
from test_logger import FakeEcu


@pytest.fixture
def car():
    made = []

    def make():
        channel = f"rate-{uuid.uuid4().hex}"
        fake = FakeEcu(channel)
        bus = can.Bus(interface="virtual", channel=channel)
        fake.start()
        made.append((fake, bus))
        return fake, cl.Engine(bus)

    yield make
    for fake, bus in made:
        fake.stop = True
        fake.join(1)
        bus.shutdown()


def test_each_gap_is_timed_and_only_mode_01_is_sent(car):
    fake, engine = car()
    result = pr.check(engine, rounds=3, counters=lambda: None)
    assert list(result["gaps"]) == ["5", "2", "1", "0"]
    assert all(g["complete"] == g["rounds"] == 3 and g["overruns"] is None for g in result["gaps"].values())
    assert {fc[2] for fc in fake.fc} >= {5, 2, 1, 0}
    assert fake.services == {0x01}                              # nothing but Mode 01, ever
    assert result["best_gap_ms"] == 0 and engine.separation == cl.FC_SEPARATION_MS   # put back after
    # the simulated engine answers in well under a millisecond, so timings here are noise: compare
    # speeds on the car, check the shape here
    assert result["packed"]["gap_ms"] == 0 and result["packed"]["rows_per_s"] > 0
    assert result["verdict"].startswith("gap 0 ms")


def test_a_gap_that_overruns_the_can_chip_is_not_recommended(car):
    _, engine = car()
    state = {"n": 0}

    def counters():                       # the chip starts dropping frames once the gap goes under 2 ms
        if engine.separation < 2:
            state["n"] += 5
        return {"rx_over_errors": state["n"]}
    result = pr.check(engine, rounds=2, counters=counters)
    assert result["gaps"]["1"]["overruns"] > 0 and result["gaps"]["2"]["overruns"] == 0
    assert result["best_gap_ms"] == 2


def test_it_refuses_while_the_logger_is_running(monkeypatch):
    monkeypatch.setattr(pr, "logger_running", lambda: True)
    with pytest.raises(SystemExit, match="carpi-logger is running"):
        pr.main(["--channel", "nowhere"])
