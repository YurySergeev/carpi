# pi-setup

System changes on the Pi that the code can't make itself. Everything here is installed by one script and removed by another, so the Pi can always be rebuilt or rolled back.

```bash
sudo ~/carpi/pi-setup/install.sh     # in an SSH session on the Pi; safe to run again
sudo ~/carpi/pi-setup/uninstall.sh   # undo
```

`install.sh` ends with a self-test: it asks polkit, as the running Bluetooth service, whether each action is allowed, then checks each boot change (below), and prints `yes` / `NO` per line.

The boot changes apply at the next boot. **Run `install.sh` once more after that reboot**: it deletes the old swap file, which stays in use until then, and re-checks everything.

## What it installs, and why

| File | Installed to | What it allows |
| --- | --- | --- |
| `50-carpi.rules` | `/etc/polkit-1/rules.d/` | The user `carpi` (the Bluetooth service) may manage Wi-Fi through NetworkManager (add, change, forget, connect, scan), shut down or restart the Pi, and set its time zone to the phone's, without a password. **Only those eight actions.** `carpi` can already do all of this with `sudo` when logged in; this only lets the background service do it for the phone page's Settings tab. |
| `../systemd/carpi-ble.service` | `/etc/systemd/system/` | Adds `CAP_SYS_TIME`, so the service can set the clock from the phone, only when the Pi isn't synced over the internet and the phone's time is later. |
| `carpi-clock-save.service` + `.timer` | `/etc/systemd/system/` | Saves the time every minute. After a power cut the Pi then starts from the minute it lost power instead of its last internet sync. |
| `boot.sh` (+ `boot_config.py`, `../systemd/can0.service`) | see below | A faster boot and fewer SD-card writes. |

## Boot speed (`boot.sh`)

The Pi only gets power when the ignition turns on, so every second of boot is missed at the start of a drive. In October the logger was ready about 19 s after the kernel started. `boot.sh apply` (run by `install.sh`; `uninstall.sh` runs `boot.sh undo`) changes:

| Change | Why |
| --- | --- |
| `can0.service` waits for the CAN HAT's interface (`udevadm wait`, up to 10 s), not for the network | Waiting for `network.target` held the logger back about 8 s |
| cloud-init off (`/etc/cloud/cloud-init.disabled`) | It only applied the Imager settings at first boot; it cost about 3.4 s on every boot. Those settings stay. |
| Off at boot: `NetworkManager-wait-online`, `rpi-eeprom-update`, `e2scrub_reap` | Nothing CarPi needs; the bootloader check moves to the maintenance routine |
| Timers off: `apt-daily`, `apt-daily-upgrade`, `man-db`, `fstrim`, `e2scrub_all` | Every power cut makes them "missed", so they ran at the next boot, mid-drive (and `apt-daily` downloaded package lists over the hotspot) |
| Swap in RAM only (`/etc/rpi/swap.conf.d/carpi.conf`: `Mechanism=zram`); `/var/swap` (1.9 GB) deleted | No swap file and no daily writeback to it on the SD card |
| `/boot/firmware/config.txt`: the display driver line becomes `#carpi# dtoverlay=vc4-kms-v3d`, and one marked block at the end turns off audio, camera and display auto-detect, the splash screen and the boot delay | A headless Pi needs none of it. `boot_config.py` keeps the original as `config.txt.carpi-backup`, changes nothing else, and refuses to write if the CAN HAT's lines wouldn't stay active. |

`sudo ~/carpi/pi-setup/boot.sh check` prints `yes` / `NO` per change. Each drive's `.json` records how long after boot the logger was ready (`pi.logger_up_s`, [data-format.md](../docs/data-format.md)).

### Maintenance at home (by hand, now and then)

The automatic jobs are off, so updates happen when you choose, at home on Wi-Fi with the engine off:

```bash
sudo apt update && sudo apt full-upgrade   # OS updates
sudo rpi-eeprom-update                     # bootloader: says whether an update is available (-a to apply)
sudo fstrim -av                            # tell the SD card which blocks are free
```

### If the Pi doesn't boot after the firmware change

Put the SD card in the PC. On its boot partition, copy `config.txt.carpi-backup` over `config.txt`, put the card back, and the Pi boots as before.

## What it never allows

Nothing on the car's CAN bus, no arbitrary commands, no access to saved Wi-Fi passwords (NetworkManager keeps them root-only, and the phone can't read them back). The Bluetooth link is encrypted and only paired phones get in; pairing needs a window you open yourself over SSH.

## Checking by hand

```bash
pid=$(systemctl show -p MainPID --value carpi-ble)
pkcheck --action-id org.freedesktop.login1.reboot --process "$pid" && echo allowed
```
