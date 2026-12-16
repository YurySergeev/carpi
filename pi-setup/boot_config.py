#!/usr/bin/env python3
"""
boot_config.py - the headless firmware settings in /boot/firmware/config.txt (pi-setup/boot.sh).

    python3 boot_config.py tune   /boot/firmware/config.txt   # back up once, then apply
    python3 boot_config.py untune /boot/firmware/config.txt   # take it all out again
    python3 boot_config.py check  /boot/firmware/config.txt   # exit 0 if applied

tune: comments out the display driver (dtoverlay=vc4-kms-v3d) as "#carpi# ..." and appends one
marked block (audio, camera and display auto-detect off, no splash screen, no boot delay; the two
I2C buses and the PiRTC clock chip, harmless when nothing is plugged in). Nothing
else in the file changes, and untune restores it exactly. Before writing, it checks that the CAN
HAT's lines (dtparam=spi=on, the mcp2515-can0 overlay) are active and stay active; if not, it
writes nothing. A bad config.txt can stop the Pi from booting: the first tune keeps the original
as config.txt.carpi-backup, to copy back from the PC if ever needed.
"""
import os
import shutil
import sys
from pathlib import Path

MARK = "#carpi# "
BEGIN = "# >>> carpi boot tuning (pi-setup/boot.sh adds this; pi-setup/uninstall.sh removes it)"
END = "# <<< carpi boot tuning"
BLOCK = [BEGIN, "[all]", "dtparam=audio=off", "camera_auto_detect=0", "display_auto_detect=0",
         "disable_splash=1", "boot_delay=0",
         "dtparam=i2c_arm=on",              # I2C bus 1 (pins 3/5): the PiRTC clock chip
         "dtoverlay=i2c-rtc,pcf8523",       # the PiRTC as /dev/rtc0 (carpi_clock.py)
         "dtoverlay=i2c6",                  # I2C bus 6 (pins 15/16): the motion sensor (carpi_imu.py)
         END]
DISPLAY_DRIVER = "dtoverlay=vc4-kms-v3d"
CAN_LINES = ("dtparam=spi=on", "dtoverlay=mcp2515-can0")     # exact line / line prefix


def untune(text):
    """The file without the block and with the commented-out lines restored."""
    out, inside = [], False
    for line in text.splitlines(keepends=True):
        bare = line.rstrip("\r\n")
        if bare == BEGIN:
            inside = True
        elif inside:
            inside = bare != END
        else:
            out.append(line[len(MARK):] if line.startswith(MARK) else line)
    return "".join(out)


def tune(text):
    base = untune(text)
    _check_can(base)
    body = "".join(MARK + line if line.startswith(DISPLAY_DRIVER) else line
                   for line in base.splitlines(keepends=True))
    if body and not body.endswith("\n"):
        body += "\n"
    tuned = body + "\n".join(BLOCK) + "\n"
    _check_can(tuned)
    return tuned


def is_tuned(text):
    return text == tune(text)


def _check_can(text):
    active = [line.strip() for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]
    if CAN_LINES[0] not in active or not any(line.startswith(CAN_LINES[1]) for line in active):
        raise ValueError("the CAN HAT's lines (dtparam=spi=on, dtoverlay=mcp2515-can0) aren't active "
                         "in this file; refusing to change it")


def _write(path, text):
    """Write, flush to the card, then rename: a power cut leaves the old file or the new one."""
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def main(argv):
    if len(argv) != 2 or argv[0] not in ("tune", "untune", "check"):
        print("usage: boot_config.py tune|untune|check CONFIG_TXT", file=sys.stderr)
        return 2
    action, path = argv[0], Path(argv[1])
    text = path.read_text(encoding="utf-8")
    try:
        if action == "check":
            return 0 if is_tuned(text) else 1
        new = tune(text) if action == "tune" else untune(text)
    except ValueError as e:
        print(f"{path}: {e}", file=sys.stderr)
        return 2
    if new != text:
        backup = path.with_name(path.name + ".carpi-backup")
        if action == "tune" and not backup.exists():
            shutil.copy2(path, backup)
        _write(path, new)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
