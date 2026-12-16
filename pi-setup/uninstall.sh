#!/usr/bin/env bash
# Undo pi-setup/install.sh: the Settings tab then can't change Wi-Fi, power, the clock or the
# time zone (the phone shows the setup message), and the logger can't set the clock from the PiRTC
# or the GPS. Presets, the Live tab and logging are unaffected.
# The boot changes are undone too (boot.sh undo); can0.service stays the repo's version.
#   sudo ~/carpi/pi-setup/uninstall.sh
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
  echo "Run it with sudo:  sudo $0" >&2
  exit 1
fi
here="$(cd "$(dirname "$0")" && pwd)"

rm -f /etc/polkit-1/rules.d/50-carpi.rules
echo "Removed the permission rules."

bash "$here/boot.sh" undo
echo "Boot changes undone: cloud-init, the maintenance timers, the swap file and the display driver come back at the next boot."

rm -f /etc/udev/rules.d/60-carpi-sensors.rules /etc/modules-load.d/carpi-i2c.conf
udevadm control --reload || true
# The repo's carpi-logger.service grants CAP_SYS_TIME (clock from the PiRTC / GPS): a drop-in takes
# it away; install.sh deletes the drop-in. Applies at the logger's next start (it may be logging now).
install -d -m 755 /etc/systemd/system/carpi-logger.service.d
printf '[Service]\nAmbientCapabilities=\n' > /etc/systemd/system/carpi-logger.service.d/carpi-no-clock.conf
echo "Removed the GPS / clock chip rules; the logger can't set the clock after its next start."

systemctl disable --now carpi-clock-save.timer >/dev/null 2>&1 || true
rm -f /etc/systemd/system/carpi-clock-save.service /etc/systemd/system/carpi-clock-save.timer
echo "Removed the clock-save timer."

# The repo's carpi-ble.service grants CAP_SYS_TIME; take it away again with a drop-in, so
# re-running install.sh (which deletes this drop-in) is the only way to bring it back.
install -d -m 755 /etc/systemd/system/carpi-ble.service.d
printf '[Service]\nAmbientCapabilities=\nAmbientCapabilities=CAP_NET_ADMIN\n' \
  > /etc/systemd/system/carpi-ble.service.d/carpi-no-clock.conf
systemctl daemon-reload
systemctl restart carpi-ble
echo "carpi-ble can no longer set the clock. Done."
