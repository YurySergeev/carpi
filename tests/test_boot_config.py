"""pi-setup/boot_config.py: the headless firmware settings in /boot/firmware/config.txt."""
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "pi-setup"))
import boot_config as bc  # noqa: E402

# The Pi's config.txt (Raspberry Pi OS trixie + the CAN HAT lines), as read on Oct 30
PI_CONFIG = """\
# For more options and information see
# http://rptl.io/configtxt
# Some settings may impact device functionality. See link above for details

# Uncomment some or all of these to enable the optional hardware interfaces
#dtparam=i2c_arm=on
#dtparam=i2s=on
#dtparam=spi=on

# Enable audio (loads snd_bcm2835)
dtparam=audio=on

# Automatically load overlays for detected cameras
camera_auto_detect=1

# Automatically load overlays for detected DSI displays
display_auto_detect=1

# Automatically load initramfs files, if found
auto_initramfs=1

# Enable DRM VC4 V3D driver
dtoverlay=vc4-kms-v3d
max_framebuffers=2

# Don't have the firmware create an initial video= setting in cmdline.txt.
# Use the kernel's default instead.
disable_fw_kms_setup=1

# Run in 64-bit mode
arm_64bit=1

# Disable compensation for displays with overscan
disable_overscan=1

# Run as fast as firmware / board allows
arm_boost=1

[cm4]
# Enable host mode on the 2711 built-in XHCI USB controller.
otg_mode=1

[cm5]
dtoverlay=dwc2,dr_mode=host

[pi5]
dtoverlay=nospi10

[all]
dtparam=spi=on
dtoverlay=mcp2515-can0,oscillator=12000000,interrupt=25,spimaxfrequency=2000000
"""


def test_tune_turns_off_the_display_driver_and_adds_one_block():
    tuned = bc.tune(PI_CONFIG)
    assert "\n#carpi# dtoverlay=vc4-kms-v3d\n" in tuned
    assert "\ndtoverlay=vc4-kms-v3d" not in tuned
    block = tuned[tuned.index(bc.BEGIN):]
    assert block.splitlines() == bc.BLOCK
    assert tuned.startswith(PI_CONFIG.replace("dtoverlay=vc4-kms-v3d", "#carpi# dtoverlay=vc4-kms-v3d"))


def test_the_block_turns_on_both_i2c_buses_and_the_pirtc():
    block = bc.BLOCK
    assert "dtparam=i2c_arm=on" in block                       # bus 1, pins 3/5: the PiRTC
    assert "dtoverlay=i2c-rtc,pcf8523" in block
    assert "dtoverlay=i2c6" in block                           # bus 6, pins 15/16: the motion sensor
    assert block.index("[all]") < block.index("dtoverlay=i2c6") < block.index(bc.END)


def test_an_older_block_is_replaced_by_the_new_one():
    new_lines = "dtparam=i2c_arm=on\ndtoverlay=i2c-rtc,pcf8523\ndtoverlay=i2c6\n"
    old = bc.tune(PI_CONFIG).replace("boot_delay=0\n" + new_lines, "boot_delay=0\n")   # the block before sensors
    assert "#dtparam=i2c_arm=on" in old                        # the Pi's own commented-out line stays as it was
    assert not bc.is_tuned(old)
    assert bc.tune(old) == bc.tune(PI_CONFIG)


def test_tune_is_idempotent_and_untune_restores_the_file_exactly():
    once = bc.tune(PI_CONFIG)
    assert bc.tune(once) == once
    assert bc.untune(once) == PI_CONFIG
    assert bc.untune(PI_CONFIG) == PI_CONFIG
    assert bc.is_tuned(once) and not bc.is_tuned(PI_CONFIG)


def test_a_file_without_a_final_newline_still_gets_the_block_on_its_own_lines():
    tuned = bc.tune(PI_CONFIG.rstrip("\n"))
    assert "spimaxfrequency=2000000\n" + bc.BEGIN in tuned


@pytest.mark.parametrize("broken", [
    PI_CONFIG.replace("\ndtparam=spi=on\n", "\n"),                        # SPI off: no CAN HAT
    PI_CONFIG.replace("dtoverlay=mcp2515-can0", "#dtoverlay=mcp2515-can0"),  # overlay commented out
    "",
])
def test_refuses_a_file_without_the_can_hat_lines(broken):
    with pytest.raises(ValueError, match="CAN"):
        bc.tune(broken)


def test_cli_backs_up_once_and_round_trips(tmp_path):
    cfg = tmp_path / "config.txt"
    cfg.write_bytes(PI_CONFIG.encode())
    assert bc.main(["check", str(cfg)]) == 1                 # not tuned yet
    assert bc.main(["tune", str(cfg)]) == 0
    backup = tmp_path / "config.txt.carpi-backup"
    assert backup.read_bytes() == PI_CONFIG.encode()
    assert bc.main(["check", str(cfg)]) == 0
    assert bc.main(["tune", str(cfg)]) == 0                  # again: nothing changes, backup kept
    assert backup.read_bytes() == PI_CONFIG.encode()
    assert bc.main(["untune", str(cfg)]) == 0
    assert cfg.read_bytes() == PI_CONFIG.encode()
    assert not list(tmp_path.glob("*.tmp"))


def test_cli_leaves_a_file_it_refuses_untouched(tmp_path):
    cfg = tmp_path / "config.txt"
    cfg.write_bytes(b"arm_64bit=1\n")
    assert bc.main(["tune", str(cfg)]) == 2
    assert cfg.read_bytes() == b"arm_64bit=1\n"
    assert not (tmp_path / "config.txt.carpi-backup").exists()
