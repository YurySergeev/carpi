"""probe_multipid.py: several OBD-II values in one request, against a simulated engine ECU."""
import threading
import uuid

import can
import pytest

import carpi_logger as cl
import probe_multipid as pm

# Reply lengths (data bytes after the PID), as SAE J1979 defines them for the values CarPi logs
LENGTHS = {0x03: 2, 0x04: 1, 0x05: 1, 0x06: 1, 0x07: 1, 0x0B: 1, 0x0C: 2, 0x0D: 1, 0x0E: 1, 0x0F: 1,
           0x11: 1, 0x15: 2, 0x1F: 2, 0x23: 2, 0x2E: 1, 0x2F: 1, 0x33: 1, 0x34: 4, 0x3C: 2, 0x42: 2,
           0x43: 2, 0x44: 2, 0x46: 1, 0x49: 1, 0x56: 1, 0x70: 9}
DATA = {pid: [(pid + i) & 0xFF for i in range(n)] for pid, n in LENGTHS.items()}
DATA[0x05] = [130]                       # coolant 90 C
DATA[0x42] = [0x37, 0x6E]                # 14.19 V


class FakeObdEcu(threading.Thread):
    """Answers Mode 01 like an engine ECU. many: "all" (every PID of a request in one reply),
    "first" (only the first one) or "refuse" (a negative response). Records every request."""

    def __init__(self, channel, many="all", keepalive=True):
        super().__init__(daemon=True)
        self.bus = can.Bus(interface="virtual", channel=channel)
        self.many, self.keepalive = many, keepalive
        self.seen, self.rest, self.stop = [], [], False

    def send(self, arb, data, ext=False):
        self.bus.send(can.Message(arbitration_id=arb, is_extended_id=ext, data=data + [0xAA] * (8 - len(data))))

    def reply(self, payload):
        if len(payload) <= 7:
            self.send(cl.ENGINE_RX, [len(payload)] + payload)
        else:                                                  # ISO-TP: first frame, then wait
            self.send(cl.ENGINE_RX, [0x10 | (len(payload) >> 8), len(payload) & 0xFF] + payload[:6])
            rest, self.rest = payload[6:], []
            for i in range(0, len(rest), 7):
                self.rest.append([0x20 | ((i // 7 + 1) & 0x0F)] + rest[i:i + 7])

    def bitmap(self, base):
        bits = 0
        for pid in list(LENGTHS) + [b for b in (0x20, 0x40, 0x60) if b > base]:
            if base < pid <= base + 32:
                bits |= 1 << (32 - (pid - base))
        return list(bits.to_bytes(4, "big"))

    def run(self):
        if self.keepalive:
            self.send(cl.KEEPALIVE_ID, [0x20, 0x10], ext=True)
        while not self.stop:
            rx = self.bus.recv(0.02)
            if rx is None or rx.arbitration_id not in (cl.ENGINE_TX, cl.FUNCTIONAL_ID):
                continue
            d = list(rx.data)
            if d[0] == 0x30:                                   # flow control: the rest of the reply
                for cf in self.rest:
                    self.send(cl.ENGINE_RX, cf)
                self.rest = []
                continue
            req = d[1:1 + d[0]]
            self.seen.append(req)
            if req[0] != 0x01:
                continue
            pids = req[1:]
            if len(pids) == 1 and pids[0] in (0x00, 0x20, 0x40, 0x60):
                self.reply([0x41, pids[0]] + self.bitmap(pids[0]))
            elif len(pids) > 1 and self.many == "refuse":
                self.reply([0x7F, 0x01, 0x12])
            else:
                answer = pids[:1] if self.many == "first" else pids
                payload = [0x41]
                for pid in answer:
                    if pid in DATA:
                        payload += [pid] + DATA[pid]
                if len(payload) > 1:
                    self.reply(payload)
        self.bus.shutdown()


@pytest.fixture
def car():
    made = []

    def make(many="all", keepalive=True):
        channel = f"multipid-{uuid.uuid4().hex}"
        ecu = FakeObdEcu(channel, many, keepalive)
        bus = can.Bus(interface="virtual", channel=channel)
        ecu.start()
        made.append((ecu, bus))
        return ecu, bus, cl.Engine(bus)

    yield make
    for ecu, bus in made:
        ecu.stop = True
        ecu.join(1)
        bus.shutdown()


def test_a_reply_with_several_values_is_split_by_their_lengths():
    payload = bytes([0x41, 0x0C, 0x1A, 0xF8, 0x05, 130, 0x0D, 60])
    assert pm.parse_many(payload, {0x0C: 2, 0x05: 1, 0x0D: 1}) == {0x0C: b"\x1a\xf8", 0x05: b"\x82", 0x0D: b"<"}
    for bad in (bytes([0x41, 0x0C, 0x1A]), bytes([0x41, 0x99, 1]), bytes([0x7F, 0x01, 0x12])):
        with pytest.raises(ValueError):
            pm.parse_many(bad, {0x0C: 2, 0x05: 1})


def test_requests_hold_at_most_six_values():
    assert pm.chunks(list(range(12)), 6) == [list(range(6)), list(range(6, 12))]
    assert pm.chunks([1, 2, 3, 4, 5], 2) == [[1, 2], [3, 4], [5]]
    with pytest.raises(ValueError):
        pm.chunks([1, 2, 3], 7)


def test_an_engine_that_answers_six_at_once(car):
    ecu, bus, engine = car("all")
    result = pm.check(engine, rounds=3)
    assert result["lengths"]["70"] == 9 and result["lengths"]["0C"] == 2
    one, six = result["sizes"]["1"], result["sizes"]["6"]
    assert (one["requests_per_round"], six["requests_per_round"]) == (12, 2)
    assert six["complete"] == six["rounds"] == 3 and six["errors"] == {}
    assert all(v["match"] for v in result["values"].values())
    assert result["verdict"].startswith("yes")
    assert {r[0] for r in ecu.seen} == {0x01}                 # nothing but Mode 01, ever
    assert max(len(r) for r in ecu.seen) == 7                  # service + six PIDs


def test_an_engine_that_answers_only_the_first(car):
    _, _, engine = car("first")
    result = pm.check(engine, rounds=2)
    six = result["sizes"]["6"]                                 # errors count requests: 2 a round
    assert six["complete"] == 0 and six["errors"] == {"incomplete": 4}
    assert result["verdict"].startswith("no")


def test_an_engine_that_refuses_several_at_once(car):
    _, _, engine = car("refuse")
    result = pm.check(engine, rounds=2)
    assert result["sizes"]["2"]["errors"] == {"refused 0x12": 12} and result["verdict"].startswith("no")


def test_it_sends_nothing_until_it_hears_the_car(car):
    ecu, bus, _ = car("all", keepalive=False)
    assert pm.bus_awake(bus, wait=0.3) is False
    assert ecu.seen == []


def test_it_hears_the_gateway_on_an_awake_car(car):
    _, bus, _ = car("all", keepalive=True)
    assert pm.bus_awake(bus, wait=1.0) is True


def test_it_refuses_while_the_logger_is_running(monkeypatch):
    monkeypatch.setattr(pm, "logger_running", lambda: True)
    with pytest.raises(SystemExit, match="carpi-logger is running"):
        pm.main(["--channel", "nowhere"])
