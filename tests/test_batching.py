"""Several OBD-II values per request: split_reply, Engine.request_many and RowReader."""
import uuid

import can
import pytest

import carpi_logger as cl
from test_logger import FakeEcu, VALUES


def test_a_reply_with_several_values_is_split_by_their_lengths():
    assert cl.split_reply(bytes([0x41, 0x0C, 0x1A, 0xF8, 0x05, 130]), {0x0C: 2, 0x05: 1}) == \
        {0x0C: b"\x1a\xf8", 0x05: b"\x82"}
    for bad in (bytes([0x41, 0x0C, 0x1A]), bytes([0x41, 0x99, 1]), bytes([0x7F, 0x01, 0x12]), b""):
        with pytest.raises(ValueError):
            cl.split_reply(bad, {0x0C: 2, 0x05: 1})


@pytest.fixture
def ecu():
    made = []

    def make(many):
        channel = f"batch-{uuid.uuid4().hex}"
        fake = FakeEcu(channel)
        fake.many = many
        bus = can.Bus(interface="virtual", channel=channel)
        fake.start()
        made.append((fake, bus))
        return fake, cl.Engine(bus)

    yield make
    for fake, bus in made:
        fake.stop = True
        fake.join(1)
        bus.shutdown()


LENGTHS = {0x0C: 2, 0x05: 1, 0x70: 9, 0x34: 4, 0x44: 2, 0x23: 2}


def test_request_many_returns_every_value_from_one_reply(ecu):
    fake, engine = ecu("all")
    got = engine.request_many(list(LENGTHS), LENGTHS)          # 0x70 makes it a multi-frame reply
    assert got[0x0C] == bytes(VALUES[0x0C]) and got[0x05] == bytes(VALUES[0x05]) and len(got[0x70]) == 9
    assert fake.multi == [6]


@pytest.mark.parametrize("many", ["silent", "first", "refuse"])
def test_request_many_is_none_unless_every_value_came_back(ecu, many):
    _, engine = ecu(many)
    assert engine.request_many([0x0C, 0x05], LENGTHS) is None


def test_request_many_takes_two_to_six():
    engine = cl.Engine(bus=None)
    for pids in ([0x0C], list(range(1, 8))):
        with pytest.raises(ValueError):
            engine.request_many(pids, {})


class Scripted:
    """An engine whose batched answers follow a script: True = every value, False = no reply."""

    def __init__(self, script, silent=()):
        self.script, self.silent = list(script), set(silent)
        self.singles, self.batches = [], []

    def request(self, pid):
        self.singles.append(pid)
        return None if pid in self.silent else bytes([pid] * (2 if pid == 0x0C else 1))

    def request_many(self, pids, lengths):
        self.batches.append(list(pids))
        ok = self.script.pop(0) if self.script else True
        return {p: bytes([p] * lengths[p]) for p in pids} if ok else None


ROW = [0x0C, 0x0B, 0x04, 0x0E, 0x06, 0x11, 0x0D, 0x05]          # 8 values: a 6 and a 2


def test_reply_lengths_are_learned_once_and_silent_values_stay_alone():
    engine = Scripted([], silent={0x05})
    reader = cl.RowReader(engine, ROW)
    assert reader.lengths[0x0C] == 2 and reader.lengths[0x0B] == 1 and 0x05 not in reader.lengths
    engine.singles.clear()
    got = reader.read(ROW, 1.0)
    assert engine.batches == [ROW[:6]] and engine.singles == [0x05, 0x0D]   # a lone leftover goes alone too
    assert set(got) == set(ROW) - {0x05}                                     # 0x05 asked, no answer
    assert reader.per_request == 6 and reader.fallback_s is None


def test_a_failed_batch_is_reread_one_value_at_a_time():
    engine = Scripted([False, True])
    reader = cl.RowReader(engine, ROW)
    engine.singles.clear()
    got = reader.read(ROW, 2.0)
    assert set(got) == set(ROW) and engine.singles[:6] == ROW[:6]
    assert reader.failures == 0 and reader.per_request == 6       # the next batch worked


def test_three_failed_batches_in_a_row_send_the_drive_one_at_a_time():
    engine = Scripted([False, False, False])
    reader = cl.RowReader(engine, ROW[:6])
    for t in (1.0, 2.0, 3.04):
        assert set(reader.read(ROW[:6], t)) == set(ROW[:6])
    assert reader.per_request == 1 and reader.fallback_s == 3.0
    engine.batches.clear()
    reader.read(ROW[:6], 4.0)
    assert engine.batches == []                                    # no more batches this drive


def test_the_flow_control_asks_for_the_engines_separation(ecu):
    fake, engine = ecu("all")
    assert engine.separation == cl.FC_SEPARATION_MS == 5
    engine.request_many(list(LENGTHS), LENGTHS)                 # multi-frame: one flow control
    engine.separation = 0
    engine.request_many(list(LENGTHS), LENGTHS)
    assert fake.fc == [[0x30, 0x00, 5], [0x30, 0x00, 0]]
