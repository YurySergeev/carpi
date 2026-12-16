"""carpi_beep.py: the Modulino Buzzer's bytes, the sound queue, and when each sound plays."""
import json
import struct

import pytest

import carpi_beep as cb

WAITING = {"state": "waiting", "hz": 10.0}
LOGGING = {"state": "logging", "drive": "2026-12-17/drive-080000.csv", "rows": 12}
TRAFFIC = {"verdict": "traffic"}


# ---------- the buzzer ----------

def test_a_tone_is_frequency_then_duration_little_endian():
    assert cb.tone_bytes(440, 500) == bytes.fromhex("b8010000f4010000")
    assert cb.tone_bytes(0, 0) == bytes(8) == cb.STOP
    assert struct.unpack("<II", cb.tone_bytes(2600, 60)) == (2600, 60)


def test_every_sound_is_distinct():
    shapes = {name: tuple(steps) for name, steps in cb.SOUNDS.items()}
    assert set(shapes) == {"ready", "recording", "sensors", "problem"}
    assert len(set(shapes.values())) == 4
    tones = lambda name: [f for f, _ in cb.SOUNDS[name] if f]
    assert len(tones("ready")) == 1 and len(tones("recording")) == 2 and len(tones("sensors")) == 5
    assert len(tones("problem")) == 1 and cb.SOUNDS["problem"][0][1] >= 1000          # one long
    assert all(f >= 180 for steps in cb.SOUNDS.values() for f, _ in steps if f)      # the Modulino's floor


class FakeBus:
    def __init__(self, fail=False):
        self.sent, self.fail, self.closed = [], fail, False

    def send(self, data):
        if self.fail:
            raise OSError(121, "Remote I/O error")          # no device at the address: NACK
        self.sent.append(bytes(data))

    def close(self):
        self.closed = True


def test_the_buzzer_opens_lazily_and_sends_tones():
    buses = []
    b = cb.Buzzer(opener=lambda: buses.append(FakeBus()) or buses[-1])
    assert b.found is None and buses == []
    assert b.tone(2000, 150) is True and b.found is True
    assert buses[0].sent == [cb.tone_bytes(2000, 150)]


def test_a_missing_buzzer_is_quiet_and_tried_again_later():
    clock = [0.0]
    opened = []

    def opener():
        opened.append(1)
        return FakeBus(fail=True)

    b = cb.Buzzer(opener=opener, now=lambda: clock[0])
    assert b.tone(2000, 150) is False and b.found is False
    assert b.tone(2000, 150) is False and len(opened) == 1          # not again straight away
    clock[0] = cb.RETRY_S + 1
    b.tone(2000, 150)
    assert len(opened) == 2


def test_no_i2c_bus_at_all_is_not_found():
    def opener():
        raise FileNotFoundError("/dev/i2c-6")
    b = cb.Buzzer(opener=opener)
    assert b.tone(800, 1000) is False and b.found is False


class FakeBuzzer:
    def __init__(self):
        self.tones, self.found = [], True

    def tone(self, freq, ms):
        self.tones.append((freq, ms))
        return True


def test_the_player_plays_sounds_in_order_with_their_silences():
    buzzer, slept = FakeBuzzer(), []
    p = cb.Player(buzzer, sleep=slept.append)
    p.play_now("recording")
    p.play_now("ready")
    assert buzzer.tones == [(2000, 120), (2000, 120), (2000, 150)]
    assert slept == [0.12, 0.12, 0.12, cb.GAP_S, 0.15, cb.GAP_S]


def test_the_player_survives_a_broken_buzzer():
    class Broken(FakeBuzzer):
        def tone(self, freq, ms):
            if not self.tones:
                self.tones.append("boom")
                raise RuntimeError("boom")
            return super().tone(freq, ms)
    buzzer = Broken()
    p = cb.Player(buzzer, sleep=lambda s: None)
    p.start()
    p.play(["ready", "ready"])
    p.stop()
    assert buzzer.tones == ["boom", (2000, 150)]


def test_the_player_thread_drains_its_queue():
    buzzer = FakeBuzzer()
    p = cb.Player(buzzer, sleep=lambda s: None)
    p.start()
    p.play(["ready", "sensors"])
    p.stop()
    assert len(buzzer.tones) == 6


# ---------- when to beep ----------

class Rig:
    def __init__(self):
        self.rules = cb.Rules()
        self.t = 0.0

    def at(self, t, status=WAITING, obd=TRAFFIC, disk=20.0):
        self.t = t
        return self.rules.update(t, status, obd, disk)


def test_ready_once_then_again_after_a_logger_restart():
    r = Rig()
    assert r.at(1, {"state": "unknown"}, {"verdict": "checking"}) == []
    assert r.at(3) == ["ready"]
    assert r.at(5) == []
    assert r.at(7, {"state": "offline"}) == []
    assert r.at(9) == ["ready"]


def test_ready_needs_a_working_can_link():
    r = Rig()
    assert r.at(2, WAITING, {"verdict": "down"}) == []
    assert r.at(4, WAITING, {"verdict": "quiet"}) == ["ready"]        # on the bench, no car: still ready


def test_recording_beeps_once_per_drive_not_on_a_preset_rollover():
    r = Rig()
    r.at(1)
    assert r.at(3, dict(LOGGING, rows=0)) == []                        # nothing saved yet
    assert r.at(5, LOGGING) == ["recording"]
    assert r.at(7, dict(LOGGING, drive="2026-12-17/drive-081500.csv")) == []   # new file, same drive
    assert r.at(9, {"state": "detecting"}) == []
    assert r.at(11, dict(LOGGING, drive="2026-12-17/drive-090000.csv")) == ["recording"]


def test_a_first_reading_already_logging_gives_ready_then_recording():
    assert Rig().at(2, LOGGING) == ["ready", "recording"]


def sensors(gps, imu):
    return dict(LOGGING, sensors={"gps": {"state": gps}, "imu": {"state": imu}, "clock": "gps"})


def test_sensors_ready_once_both_fitted_parts_are_ready():
    r = Rig()
    assert r.at(2, sensors("searching", "aligning")) == ["ready", "recording"]
    assert r.at(4, sensors("fix", "aligning")) == []
    assert r.at(6, sensors("fix", "aligned")) == ["sensors"]
    assert r.at(8, sensors("fix", "aligned")) == []
    assert r.at(10, {"state": "detecting"}) == []
    assert r.at(12, sensors("fix", "aligned")) == ["recording", "sensors"]      # the next drive: again


@pytest.mark.parametrize("gps, imu, beeps", [("fix", "none", True), ("none", "aligned", True),
                                              ("none", "none", False), ("searching", "none", False)])
def test_only_the_parts_that_are_plugged_in_count(gps, imu, beeps):
    r = Rig()
    r.at(1)
    assert ("sensors" in r.at(3, sensors(gps, imu))) is beeps


def test_an_older_logger_without_sensors_never_says_sensors_ready():
    r = Rig()
    assert r.at(2, LOGGING) == ["ready", "recording"] and r.at(4, LOGGING) == []


def test_no_can_hat_beeps_after_30_s_and_every_2_minutes():
    r = Rig()
    down = {"verdict": "no_interface"}
    assert r.at(1, {"state": "unknown"}, down) == []
    assert r.at(10, {"state": "unknown"}, down) == []
    assert r.at(31, {"state": "unknown"}, down) == ["problem"]
    assert r.at(100, {"state": "unknown"}, down) == []
    assert r.at(151, {"state": "unknown"}, down) == ["problem"]
    assert r.at(200, WAITING, TRAFFIC) == ["ready"]                    # fixed: stops
    assert r.at(400, WAITING, TRAFFIC) == []


def test_the_logger_not_running_beeps_after_60_s():
    r = Rig()
    assert r.at(1, {"state": "offline"}) == []
    assert r.at(59, {"state": "offline"}) == []
    assert r.at(61, {"state": "offline"}) == ["problem"]


def test_a_nearly_full_card_beeps_at_once_and_a_new_problem_too():
    r = Rig()
    assert r.at(2, WAITING, TRAFFIC, disk=0.8) == ["ready", "problem"]
    assert r.at(40, WAITING, {"verdict": "bus_off"}, disk=0.8) == []
    assert r.at(70, WAITING, {"verdict": "bus_off"}, disk=0.8) == ["problem"]    # a new kind: not 2 min later
    assert r.at(90, WAITING, {"verdict": "bus_off"}, disk=0.8) == []


def test_a_short_blip_mid_drive_is_quiet():
    r = Rig()
    assert r.at(1) == ["ready"]
    assert r.at(500, LOGGING, {"verdict": "bus_off"}) == ["recording"]
    assert r.at(510, LOGGING, TRAFFIC) == []                                    # no problem, no second "ready"
    assert r.at(600, {"state": "offline"}) == []                                # the logger restarting...
    assert r.at(615, WAITING) == ["ready"]                                      # ...is back: ready again


def test_a_real_can_outage_then_the_fix():
    r = Rig()
    r.at(1)
    assert r.at(200, WAITING, {"verdict": "down"}) == []
    assert r.at(231, WAITING, {"verdict": "down"}) == ["problem"]
    assert r.at(240, WAITING, TRAFFIC) == ["ready"]                             # fixed: you hear it


def test_unknown_disk_space_is_not_a_problem():
    assert Rig().at(5, WAITING, TRAFFIC, disk=None) == ["ready"]


# ---------- the phone's switch and test ----------

def test_settings_default_on_and_survive_garbage(tmp_path):
    s = cb.Settings(tmp_path / "beep.json")
    assert s.on is True
    s.set(False)
    assert json.loads((tmp_path / "beep.json").read_text()) == {"on": False}
    assert cb.Settings(tmp_path / "beep.json").on is False
    (tmp_path / "beep.json").write_text("{nope")
    assert cb.Settings(tmp_path / "beep.json").on is True


class Played:
    def __init__(self):
        self.sounds = []

    def play(self, names):
        self.sounds += list(names)


def test_beeps_off_silences_everything_but_keeps_track(tmp_path):
    played, buzzer = Played(), FakeBuzzer()
    b = cb.Beeps(tmp_path / "beep.json", player=played, buzzer=buzzer)
    b.set(False)
    b.tick(3, WAITING, {"obd": TRAFFIC, "system": {"disk_free_gb": 0.5}})
    assert played.sounds == []
    b.set(True)
    b.tick(5, WAITING, {"obd": TRAFFIC, "system": {"disk_free_gb": 20.0}})
    assert played.sounds == []                                   # ready already happened while off
    assert b.status() == {"on": True, "buzzer": "found"}


def test_test_plays_all_four_even_when_off(tmp_path):
    played = Played()
    b = cb.Beeps(tmp_path / "beep.json", player=played, buzzer=FakeBuzzer())
    b.set(False)
    b.test()
    assert played.sounds == ["ready", "recording", "sensors", "problem"]


def test_the_buzzers_state_for_the_phone(tmp_path):
    buzzer = FakeBuzzer()
    b = cb.Beeps(tmp_path / "beep.json", player=Played(), buzzer=buzzer)
    for found, word in ((None, "unknown"), (False, "not found"), (True, "found")):
        buzzer.found = found
        assert b.status()["buzzer"] == word


def test_a_snapshot_without_readings_is_handled(tmp_path):
    played = Played()
    b = cb.Beeps(tmp_path / "beep.json", player=played, buzzer=FakeBuzzer())
    b.tick(3, WAITING, {})
    b.tick(5, WAITING, None)
    assert played.sounds == []                                   # no CAN reading: not ready, not a problem
