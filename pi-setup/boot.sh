#!/usr/bin/env bash
# Faster boot and fewer SD-card writes for CarPi (pi-setup/README.md, "Boot speed").
# install.sh runs "apply" then "check"; uninstall.sh runs "undo". By hand, in an SSH session:
#   sudo ~/carpi/pi-setup/boot.sh apply|undo|check
# Changes take effect at the next boot. Nothing here touches the running logger or can0.
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
  echo "Run it with sudo:  sudo $0 ${1:-check}" >&2
  exit 1
fi
here="$(cd "$(dirname "$0")" && pwd)"
repo="$(dirname "$here")"

config=/boot/firmware/config.txt
swap_conf=/etc/rpi/swap.conf.d/carpi.conf
cloud_off=/etc/cloud/cloud-init.disabled
# Started at every boot, not needed by CarPi: the wait for the network (only cloud-init wanted it),
# the bootloader-update check (run it by hand at home), and a cleanup for LVM snapshots (no LVM here).
BOOT_UNITS="NetworkManager-wait-online.service rpi-eeprom-update.service e2scrub_reap.service"
# Maintenance timers. Every power cut makes them "missed", so they ran at the next boot, mid-drive.
# OS updates are done by hand at home instead (README).
TIMERS="apt-daily.timer apt-daily-upgrade.timer man-db.timer fstrim.timer e2scrub_all.timer"

installed() { systemctl cat "$1" >/dev/null 2>&1; }

apply() {
  install -m 644 "$repo/systemd/can0.service" /etc/systemd/system/can0.service
  if [ -d /etc/cloud ]; then touch "$cloud_off"; fi      # its first-boot settings stay
  for u in $BOOT_UNITS; do if installed "$u"; then systemctl disable -q "$u"; fi; done
  for t in $TIMERS; do if installed "$t"; then systemctl disable -q --now "$t"; fi; done
  # Swap in compressed RAM only: no 1.9 GB /var/swap on the card, no daily writeback to it
  install -d -m 755 /etc/rpi/swap.conf.d
  printf '[Main]\nMechanism=zram\n' > "$swap_conf"
  if [ -f /var/swap ] && [ -z "$(/usr/sbin/losetup -j /var/swap)" ] && ! grep -q '^/var/swap ' /proc/swaps; then
    rm -f /var/swap
  fi
  python3 "$here/boot_config.py" tune "$config"         # backs config.txt up first, once
  systemctl daemon-reload
}

undo() {
  rm -f "$cloud_off" "$swap_conf"                        # the swap file is made again at the next boot
  for u in $BOOT_UNITS; do if installed "$u"; then systemctl enable -q "$u"; fi; done
  for t in $TIMERS; do if installed "$t"; then systemctl enable -q --now "$t"; fi; done
  python3 "$here/boot_config.py" untune "$config"
  systemctl daemon-reload
}

bad=0
yes_no() {   # yes_no LABEL COMMAND...: "yes" if the command succeeds
  if "${@:2}" >/dev/null 2>&1; then echo "  yes  $1"; else echo "  NO   $1"; bad=1; fi
}
cloud_init_off() { [ ! -d /etc/cloud ] || [ -e "$cloud_off" ]; }
# A boot unit that already ran this boot stays "active" until the reboot: disabled is what counts
not_at_boot() { ! installed "$1" || ! systemctl is-enabled -q "$1"; }
timer_off() { not_at_boot "$1" && ! systemctl is-active -q "$1"; }

check() {
  yes_no "can0 waits for the CAN HAT, not the network" grep -q "udevadm wait" /etc/systemd/system/can0.service
  yes_no "cloud-init off" cloud_init_off
  for u in $BOOT_UNITS; do yes_no "$u off at boot" not_at_boot "$u"; done
  for t in $TIMERS; do yes_no "$t off" timer_off "$t"; done
  yes_no "swap in RAM only" grep -qx "Mechanism=zram" "$swap_conf"
  if [ -e /var/swap ]; then
    echo "  wait /var/swap is still in use: reboot, then run install.sh again to delete it"
  else
    echo "  yes  /var/swap deleted"
  fi
  yes_no "headless firmware settings in $config" python3 "$here/boot_config.py" check "$config"
  return "$bad"
}

case "${1:-}" in
  apply) apply ;;
  undo) undo ;;
  check) check ;;
  *) echo "usage: sudo $0 apply|undo|check" >&2; exit 2 ;;
esac
