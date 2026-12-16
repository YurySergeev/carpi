"""carpi_gps.py: the USB GPS's sentences, its latest fix, and the reader thread (no hardware needed)."""
import calendar

import pytest

import carpi_gps as gps

# The classic NMEA reference sentences (correct checksums)
RMC = "$GPRMC,123519,A,4807.038,N,01131.000,E,022.4,084.4,230394,003.1,W*6A"
GGA = "$GPGGA,123519,4807.038,N,01131.000,E,1,08,0.9,545.4,M,46.9,M,,*47"


def sentence(body):
    return f"${body}*{gps.checksum(body)}"


def test_checksums_and_the_setup_commands():
    assert gps.command("PMTK220,100") == "$PMTK220,100*2F\r\n"
    assert gps.command("PMTK251,115200") == "$PMTK251,115200*1F\r\n"
    assert gps.SETUP[0] == "$PMTK314,0,1,0,1,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0*28\r\n"     # RMC + GGA only
    assert gps.SETUP[1] == "$PMTK220,100*2F\r\n"                                       # 10 fixes a second


def test_rmc():
    kind, f = gps.parse(RMC)
    assert kind == "RMC" and f["valid"] and f["hhmmss"] == "123519"
    assert f["lat"] == pytest.approx(48.1173) and f["lon"] == pytest.approx(11.516667, abs=1e-6)
    assert f["kph"] == pytest.approx(22.4 * 1.852) and f["heading"] == 84.4
    assert f["utc"] == calendar.timegm((1994, 3, 23, 12, 35, 19))


def test_gga():
    kind, f = gps.parse(GGA)
    assert kind == "GGA" and f == {"hhmmss": "123519", "quality": 1, "sats": 8, "hdop": 0.9, "alt_m": 545.4}


@pytest.mark.parametrize("line", [
    RMC[:-2] + "00",                                   # bad checksum
    RMC.replace("*6A", ""),                            # no checksum
    "garbage", "", "$GPGSV,3,1,11*00",                 # not a sentence we use
    sentence("GPRMC,123519,A,48xx.038,N,01131.000,E,022.4,084.4,230394,,"),   # a broken number
])
def test_bad_lines_are_ignored(line):
    assert gps.parse(line) is None


def test_other_talkers_south_west_and_no_fix():
    kind, f = gps.parse(sentence("GNRMC,010203.50,A,4130.000,S,08130.000,W,0.0,,010127,,,A"))
    assert kind == "RMC" and f["lat"] == pytest.approx(-41.5) and f["lon"] == pytest.approx(-81.5)
    assert f["heading"] is None and f["utc"] == pytest.approx(calendar.timegm((2027, 1, 1, 1, 2, 3)) + 0.5)
    kind, f = gps.parse(sentence("GPRMC,010203,V,,,,,,,010127,,,N"))
    assert kind == "RMC" and not f["valid"] and f["lat"] is None
    kind, f = gps.parse(sentence("GPGGA,010203,,,,,0,03,,,M,,M,,"))
    assert f["quality"] == 0 and f["sats"] == 3 and f["hdop"] is None


def test_a_fix_needs_a_valid_rmc_and_a_gga_from_the_same_second():
    t = gps.Tracker()
    t.feed(RMC, 10.0)
    assert t.latest(10.0) is None                       # no GGA yet
    t.feed(GGA, 10.05)
    fix = t.latest(10.1)
    assert fix["lat"] == pytest.approx(48.1173) and fix["sats"] == 8 and fix["alt_m"] == 545.4
    assert fix["utc"] == calendar.timegm((1994, 3, 23, 12, 35, 19)) and fix["t"] == 10.05
    assert t.latest(10.6) is None                       # older than half a second
    assert t.latest(10.6, max_age=1.0) is not None
    assert t.state(10.1) == ("fix", 8, 0.9)


def test_searching_until_the_receiver_has_a_fix():
    t = gps.Tracker()
    t.feed(sentence("GPRMC,010203,V,,,,,,,010127,,,N"), 1.0)
    t.feed(sentence("GPGGA,010203,,,,,0,03,,,M,,M,,"), 1.0)
    assert t.latest(1.0) is None and t.state(1.0) == ("searching", 3, None)
    assert gps.Tracker().state(1.0) == ("none", None, None)
    assert t.state(30.0) == ("none", None, None)        # nothing for a long time: unplugged


class FakePort:
    """A serial port that answers at one baud rate only, like the receiver."""

    def __init__(self, ports, baud, lines):
        self.ports, self.baud, self.lines, self.written = ports, baud, list(lines), []

    def read_line(self, timeout):
        if self.baud != self.ports.speaking:
            return "\x00\xff garbled"
        return self.lines.pop(0) if self.lines else None

    def write(self, text):
        self.written.append(text)
        if text.startswith("$PMTK251,115200"):
            self.ports.speaking = 115200

    def close(self):
        pass


class Ports:
    def __init__(self, speaking, lines):
        self.speaking, self.lines, self.opened = speaking, lines, []

    def open(self, path, baud):
        self.opened.append(baud)
        self.port = FakePort(self, baud, self.lines * 30)
        return self.port


def test_a_receiver_at_9600_is_switched_to_115200_and_set_up():
    ports = Ports(9600, [RMC, GGA])
    port = gps.connect("/dev/carpi-gps", ports.open, listen_s=0.2)
    assert ports.opened == [115200, 9600, 115200]
    assert port.baud == 115200 and port.written == gps.SETUP


def test_a_receiver_already_at_115200_is_only_set_up():
    ports = Ports(115200, [RMC, GGA])
    port = gps.connect("/dev/carpi-gps", ports.open, listen_s=0.2)
    assert ports.opened == [115200] and port.written == gps.SETUP


def test_a_silent_port_is_no_gps():
    ports = Ports(4800, [RMC])
    with pytest.raises(OSError, match="no GPS sentences"):
        gps.connect("/dev/carpi-gps", ports.open, listen_s=0.1)


def test_the_reader_thread_feeds_the_tracker_and_survives_an_unplug():
    lines = [RMC, GGA]
    calls = []

    def opener(path, baud):
        calls.append(baud)
        if len(calls) > 3:
            raise OSError("unplugged")
        return Ports(115200, lines).open(path, baud)

    r = gps.Reader("/dev/carpi-gps", opener=opener, retry_s=0.01, listen_s=0.05)
    r.start()
    import time
    end = time.monotonic() + 3
    while time.monotonic() < end and r.tracker.latest(time.monotonic(), max_age=5) is None:
        time.sleep(0.02)
    r.stop()
    assert r.tracker.latest(time.monotonic(), max_age=5)["sats"] == 8


def test_find_port_prefers_the_udev_name(tmp_path):
    (tmp_path / "carpi-gps").write_text("")
    by_id = tmp_path / "by-id"
    by_id.mkdir()
    (by_id / "usb-Silicon_Labs_CP2102N_USB_to_UART_Bridge_Controller_123-if00-port0").write_text("")
    assert gps.find_port(tmp_path / "carpi-gps", by_id) == str(tmp_path / "carpi-gps")
    assert gps.find_port(tmp_path / "missing", by_id).endswith("port0")
    assert gps.find_port(tmp_path / "missing", tmp_path / "nothing") is None
