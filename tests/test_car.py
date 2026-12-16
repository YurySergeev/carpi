"""The car's own health in each drive: Mode 01 status values and Mode 06 misfire counts."""
import pytest

import carpi_logger as cl


# ---------- decoders (SAE J1979 byte layouts) ----------

def test_light_and_stored_code_count():
    assert cl.mil_and_codes(bytes([0x82, 0, 0, 0])) == (True, 2)
    assert cl.mil_and_codes(bytes([0x00, 0x07, 0x65, 0x04])) == (False, 0)
    assert cl.mil_and_codes(None) == (None, None)


def test_readiness_monitors():
    # B 0x07: misfire, fuel system, components available, none incomplete
    # C 0x65: catalyst, evap, O2 sensor, O2 heater available; D 0x04: evap not complete yet
    assert cl.monitors(bytes([0x00, 0x07, 0x65, 0x04])) == {
        "misfire": True, "fuel_system": True, "components": True,
        "catalyst": True, "evap": False, "o2_sensor": True, "o2_heater": True}


def test_readiness_with_an_incomplete_continuous_monitor():
    assert cl.monitors(bytes([0x00, 0x17, 0x00, 0x00])) == {
        "misfire": False, "fuel_system": True, "components": True}


def test_readiness_of_a_diesel_reports_only_the_continuous_monitors():
    assert cl.monitors(bytes([0x00, 0x0F, 0xFF, 0x00])) == {
        "misfire": True, "fuel_system": True, "components": True}


@pytest.mark.parametrize("data", [None, b"", bytes([0, 7, 0x65])])
def test_short_readiness_data_is_none(data):
    assert cl.monitors(data) is None


def test_counts_and_distances():
    assert cl.u16_or_none(bytes([0x07, 0x2A])) == 1834
    assert cl.u16_or_none(bytes([7])) is None and cl.u16_or_none(None) is None
    assert cl.u8_or_none(bytes([41])) == 41 and cl.u8_or_none(b"") is None


def test_misfire_tests_the_engine_supports():
    assert cl.supported_mids(bytes([0x78, 0, 0, 0])) == {0xA2, 0xA3, 0xA4, 0xA5}
    assert cl.supported_mids(bytes([0x80, 0, 0, 1])) == {0xA1, 0xC0}
    assert cl.supported_mids(None) == set() and cl.supported_mids(bytes([1])) == set()


def _records(mid, avg_10, this_cycle):
    """The reply after '46 MID': each 9-byte record repeats the MID (TID, unit 0x24 = counts,
    value, min, max). Engine.request strips the first MID, so it starts at the TID."""
    recs = bytes([mid, 0x0B, 0x24, 0, avg_10, 0, 0, 0xFF, 0xFF, mid, 0x0C, 0x24, 0, this_cycle, 0, 0, 0xFF, 0xFF])
    return recs[1:]


def test_misfire_counts_for_one_cylinder():
    assert cl.misfire_counts(0xA2, _records(0xA2, avg_10=2, this_cycle=5)) == (5, 2)


@pytest.mark.parametrize("data", [None, b"", bytes([0x0B, 0x24, 0, 2]), _records(0xA3, 2, 5)])
def test_an_unexpected_misfire_reply_records_nothing(data):
    assert cl.misfire_counts(0xA2, data) == (None, None)       # truncated, or another MID's records


# ---------- trouble codes (Mode 03 stored, Mode 07 pending) ----------

@pytest.mark.parametrize("data, codes", [
    (bytes([1, 0x01, 0x71]), ["P0171"]),                                   # CAN: count, then codes
    (bytes([2, 0x21, 0x87, 0x22, 0x79]), ["P2187", "P2279"]),
    (bytes([4, 0x40, 0x35, 0x9A, 0x00, 0xC1, 0x00, 0x00, 0x00]), ["C0035", "B1A00", "U0100"]),
    (bytes([0]), []),                                                      # no codes
    (bytes([0x01, 0x71, 0x03, 0x00]), ["P0171", "P0300"]),                 # no count byte
])
def test_trouble_codes_decode(data, codes):
    assert cl.decode_dtcs(data) == codes


@pytest.mark.parametrize("data", [None, b"", bytes([2, 0x01, 0x71])])
def test_a_garbled_code_reply_is_none(data):
    assert cl.decode_dtcs(data) is None


# ---------- CarHealth ----------

class FakeEngine:
    """Answers (service, pid) from a dict, and (service, None) for the code reads; counts every request."""

    def __init__(self, answers, broken=False):
        self.answers, self.broken, self.asked = answers, broken, []

    def request(self, pid, service=0x01):
        self.asked.append((service, pid))
        if self.broken:
            raise OSError("bus gone")
        return self.answers.get((service, pid))

    def read_codes(self, service):
        self.asked.append((service, None))
        if self.broken:
            raise OSError("bus gone")
        return self.answers.get((service, None))


HEALTHY = {
    (1, 0x01): bytes([0x00, 0x07, 0x65, 0x04]), (1, 0x41): bytes([0x00, 0x07, 0x65, 0x05]),
    (1, 0x21): bytes([0, 0]), (1, 0x30): bytes([41]), (1, 0x31): bytes([0x07, 0x2A]),
    (6, 0xA0): bytes([0x78, 0, 0, 0]),
    (6, 0xA2): _records(0xA2, 0, 0), (6, 0xA3): _records(0xA3, 0, 0),
    (6, 0xA4): _records(0xA4, 1, 3), (6, 0xA5): _records(0xA5, 0, 0),
    (3, None): [], (7, None): ["P2187"],
}
SUPPORTED = {0x01, 0x21, 0x30, 0x31, 0x41}


def test_a_drive_start_reads_everything_once():
    car = cl.CarHealth(FakeEngine(HEALTHY), SUPPORTED)
    car.start(now=0)
    assert car.block == {
        "mil": False, "dtc_count": 0,
        "ready": {"misfire": True, "fuel_system": True, "components": True, "catalyst": True, "evap": False,
                  "o2_sensor": True, "o2_heater": True},
        "this_drive": {"misfire": True, "fuel_system": True, "components": True, "catalyst": False,
                       "evap": False, "o2_sensor": True, "o2_heater": True},
        "km_since_cleared": 1834, "warmups_since_cleared": 41, "km_with_mil": 0,
        "misfires": {"this_cycle": [0, 0, 3, 0], "avg_10": [0, 0, 1, 0]},
        "codes": [], "pending": ["P2187"]}


def test_updates_come_every_minute_and_skip_the_once_per_drive_values():
    engine = FakeEngine(HEALTHY)
    car = cl.CarHealth(engine, SUPPORTED)
    car.start(now=0)
    engine.asked.clear()
    assert not car.update(now=30)
    assert engine.asked == []
    assert car.update(now=61)
    assert engine.asked == [(1, 0x01), (1, 0x41), (6, 0xA2), (6, 0xA3), (6, 0xA4), (6, 0xA5)]   # no code reads


def test_codes_are_read_again_when_the_count_changes_and_every_5_minutes():
    answers = dict(HEALTHY)
    engine = FakeEngine(answers)
    car = cl.CarHealth(engine, SUPPORTED)
    car.start(now=0)
    reads = lambda: [a for a in engine.asked if a[1] is None]
    assert reads() == [(3, None), (7, None)]
    engine.asked.clear()
    answers[(1, 0x01)] = bytes([0x81, 0x07, 0x65, 0x04])     # light on, 1 code stored
    answers[(3, None)] = ["P0171"]
    car.update(now=61)
    assert reads() == [(3, None), (7, None)] and car.block["codes"] == ["P0171"] and car.block["mil"] is True
    engine.asked.clear()
    car.update(now=122)                                         # same count, under 5 minutes: no reads
    assert reads() == []
    car.update(now=362)                                         # 5 minutes since the reads at 61 s
    assert reads() == [(3, None), (7, None)]


def test_the_logger_never_clears_codes():
    engine = FakeEngine(HEALTHY)
    car = cl.CarHealth(engine, SUPPORTED)
    car.start(now=0)
    for t in range(61, 1000, 61):
        car.update(now=t)
    assert not [a for a in engine.asked if a[0] == 0x04]


def test_unsupported_mode_01_values_are_never_asked():
    engine = FakeEngine(HEALTHY)
    car = cl.CarHealth(engine, {0x01})
    car.start(now=0)
    assert not {(1, 0x21), (1, 0x30), (1, 0x31), (1, 0x41)} & set(engine.asked)
    assert car.block["km_since_cleared"] is None and car.block["this_drive"] is None


def test_no_mode_06_support_means_no_misfire_requests():
    answers = {k: v for k, v in HEALTHY.items() if k != (6, 0xA0)}
    engine = FakeEngine(answers)
    car = cl.CarHealth(engine, SUPPORTED)
    car.start(now=0)
    car.update(now=61)
    assert [a for a in engine.asked if a[0] == 6] == [(6, 0xA0)]       # asked once, then never again
    assert car.block["misfires"] is None


def test_mode_06_stops_for_the_drive_when_no_cylinder_answers():
    answers = {k: v for k, v in HEALTHY.items() if k[0] != 6 or k[1] == 0xA0}
    engine = FakeEngine(answers)
    car = cl.CarHealth(engine, SUPPORTED)
    car.start(now=0)
    car.update(now=61)
    assert [a for a in engine.asked if a[0] == 6] == [(6, 0xA0), (6, 0xA2), (6, 0xA3), (6, 0xA4), (6, 0xA5)]
    assert car.block["misfires"] is None


def test_the_summary_for_the_phone_is_compact():
    car = cl.CarHealth(FakeEngine(HEALTHY), SUPPORTED)
    car.start(now=0)
    assert car.summary() == {"mil": False, "codes": 0, "ready": 6, "monitors": 7, "not_ready": ["evap"],
                             "km_cleared": 1834, "warmups": 41, "misfires": [0, 0, 3, 0],
                             "misfires_avg": [0, 0, 1, 0], "dtcs": [], "pending": ["P2187"]}


def test_a_failing_bus_leaves_nulls_and_never_raises():
    car = cl.CarHealth(FakeEngine(HEALTHY, broken=True), SUPPORTED)
    car.start(now=0)
    assert set(car.block.values()) == {None}
    assert car.summary()["monitors"] == 0
