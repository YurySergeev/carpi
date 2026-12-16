#!/usr/bin/env bash
# CarPi system setup: the phone page's Settings tab, a faster boot with fewer SD-card writes
# (boot.sh), and the GPS, PiRTC clock chip and motion sensor. Run on the Pi, in an SSH session:
#   sudo ~/carpi/pi-setup/install.sh
# Safe to run again (after a git pull that changes pi-setup/ or systemd/). The boot changes apply
# at the next boot; run it once more after that reboot to delete the old swap file.
# Undo with  sudo ~/carpi/pi-setup/uninstall.sh
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
  echo "Run it with sudo:  sudo $0" >&2
  exit 1
fi
here="$(cd "$(dirname "$0")" && pwd)"
repo="$(dirname "$here")"

if ! command -v pkcheck >/dev/null; then
  echo "polkit isn't installed. Install it first:  sudo apt install -y polkitd" >&2
  exit 1
fi

echo "1/6 Permission rules -> /etc/polkit-1/rules.d/50-carpi.rules"
install -d -m 755 /etc/polkit-1/rules.d
install -m 644 -o root -g root "$here/50-carpi.rules" /etc/polkit-1/rules.d/50-carpi.rules

echo "2/6 Bluetooth service unit (adds CAP_SYS_TIME for setting the clock from the phone)"
install -m 644 "$repo/systemd/carpi-ble.service" /etc/systemd/system/carpi-ble.service
rm -f /etc/systemd/system/carpi-ble.service.d/carpi-no-clock.conf    # left by uninstall.sh

echo "3/6 Save the time every minute (carpi-clock-save.timer)"
install -m 644 "$here/carpi-clock-save.service" "$here/carpi-clock-save.timer" /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now carpi-clock-save.timer >/dev/null

echo "4/6 GPS, clock chip and motion sensor: device names, I2C devices, the logger may set the clock"
install -m 644 "$here/60-carpi-sensors.rules" /etc/udev/rules.d/60-carpi-sensors.rules
printf 'i2c-dev\n' > /etc/modules-load.d/carpi-i2c.conf       # /dev/i2c-N for the motion sensor
modprobe i2c-dev 2>/dev/null || true
for g in dialout i2c; do
  if getent group "$g" >/dev/null; then usermod -aG "$g" carpi; fi
done
install -m 644 "$repo/systemd/carpi-logger.service" /etc/systemd/system/carpi-logger.service
rm -f /etc/systemd/system/carpi-logger.service.d/carpi-no-clock.conf    # left by uninstall.sh
udevadm control --reload
udevadm trigger --subsystem-match=tty --subsystem-match=rtc

echo "5/6 Faster boot, fewer SD-card writes, the I2C buses and the clock chip (boot.sh; next boot)"
bash "$here/boot.sh" apply

echo "6/6 Restarting carpi-ble (the logger keeps running: its changes apply at the next boot)"
systemctl restart carpi-ble
sleep 2

# ---- self-test: ask polkit, as the running Bluetooth service, about every action ----
pid="$(systemctl show -p MainPID --value carpi-ble)"
if [ -z "$pid" ] || [ "$pid" = "0" ]; then
  echo "carpi-ble isn't running; check: journalctl -u carpi-ble -n 30" >&2
  exit 1
fi
ok=1
echo
echo "Checking what the Bluetooth service (pid $pid) is now allowed to do:"
for action in org.freedesktop.NetworkManager.settings.modify.system \
              org.freedesktop.NetworkManager.network-control \
              org.freedesktop.NetworkManager.wifi.scan \
              org.freedesktop.login1.power-off \
              org.freedesktop.login1.reboot \
              org.freedesktop.timedate1.set-timezone; do
  if pkcheck --action-id "$action" --process "$pid" >/dev/null 2>&1; then
    echo "  yes  $action"
  else
    echo "  NO   $action"
    ok=0
  fi
done
caps="$(awk '/^CapAmb/ {print $2}' "/proc/$pid/status")"
if [ $(( (16#$caps >> 25) & 1 )) -eq 1 ]; then      # CAP_SYS_TIME is capability 25
  echo "  yes  set the clock (CAP_SYS_TIME)"
else
  echo "  NO   set the clock (CAP_SYS_TIME)"
  ok=0
fi
echo
echo "Boot speed and SD-card writes:"
if ! bash "$here/boot.sh" check; then
  ok=0
fi
echo
echo "GPS, clock chip and motion sensor:"
check() {   # check LABEL COMMAND...
  if "${@:2}" >/dev/null 2>&1; then echo "  yes  $1"; else echo "  NO   $1"; ok=0; fi
}
check "GPS name rule and clock chip access (60-carpi-sensors.rules)" test -f /etc/udev/rules.d/60-carpi-sensors.rules
check "I2C devices at boot (i2c-dev)" grep -qx i2c-dev /etc/modules-load.d/carpi-i2c.conf
check "carpi may use serial ports (dialout)" sh -c 'id -nG carpi | grep -qw dialout'
check "carpi may use I2C (i2c)" sh -c 'id -nG carpi | grep -qw i2c'
check "the logger may set the clock (CAP_SYS_TIME, from its next start)" \
  sh -c 'systemctl show -p AmbientCapabilities --value carpi-logger | grep -qi cap_sys_time'
# The parts themselves are optional: report what's plugged in, never fail on it
seen() { if [ -e "$2" ]; then echo "  here $1 ($2)"; else echo "  -    $1 not found (not plugged in, or before the reboot)"; fi; }
seen "GPS" /dev/carpi-gps
seen "PiRTC clock chip" /dev/rtc0
seen "motion sensor bus" /dev/i2c-6
echo
if [ "$ok" -eq 1 ]; then
  echo "All set. Open the phone page, Settings tab. The boot changes (I2C buses, clock chip) apply at the next boot."
else
  echo "Something above wasn't granted. Send the output of this script and: journalctl -u carpi-ble -n 30" >&2
  exit 1
fi
