#!/usr/bin/env python3
"""
carpi_ble.py - Bluetooth LE service that lets the phone pick what the logger records.

Runs next to carpi-logger as its own systemd service. It never touches the CAN bus: it reads and
writes small files in ~/carpi (presets, active_preset.json, tag.txt), reads the logger's
/run/carpi/status.json and live.json, and reads the Pi's own health and can0 counters for the
dashboard (carpi_system.py, sampled every SAMPLE_EVERY_S). From the Settings tab it also manages
Wi-Fi (carpi_net.py, through NetworkManager), shuts down or restarts the Pi and sets its clock
and time zone (carpi_admin.py); pi-setup/install.sh grants exactly those permissions. Its Uploads
card switches automatic uploads and publishing (~/carpi/upload.json) and starts Upload now
(carpi_sync.py). For the Analysis tab, a low-priority thread follows the drive being recorded and
opens saved drives (carpi_drives.py, carpi_stats.py); it only reads. Once a second it checks
whether the optional buzzer should beep (carpi_beep.py: ready, recording, sensors ready, problems);
it runs here because this service keeps going even when the logger can't. The protocol is in
carpi_control.py; the phone page is web/config/.

BlueZ over D-Bus, standard Raspberry Pi OS packages only:
  sudo apt install -y python3-dbus python3-gi
  sudo usermod -aG bluetooth carpi        # D-Bus access to BlueZ without root

Advertising: BlueZ's own advertising API is tried first. On Raspberry Pi OS 13 it is refused for
every advertisement (bluetoothd: "Failed to add advertisement: Invalid Parameters (0x0d)", even
for 'bluetoothctl advertise on'), so the service falls back to adding it straight to the kernel
over the management socket (carpi_mgmt.py, what btmgmt does), which works. That needs
CAP_NET_ADMIN (AmbientCapabilities in systemd/carpi-ble.service). BlueZ still handles connections, pairing and the GATT service.

Security: both characteristics need an encrypted (paired) link, and the Pi only accepts new
pairings during a short window you open yourself over SSH:
  python3 ~/carpi/carpi_ble.py --pair      # 120 s to pair from the phone
Phones paired before keep working after the window closes.
"""
import argparse
import json
import signal
import sys
import time
from pathlib import Path

import dbus
import dbus.exceptions
import dbus.mainloop.glib
import dbus.service
from gi.repository import GLib

import carpi_admin
import carpi_beep
import carpi_control
import carpi_drives
import carpi_mgmt
import carpi_net
import carpi_presets
import carpi_sync
import carpi_system

BLUEZ = "org.bluez"
OBJECT_MANAGER = "org.freedesktop.DBus.ObjectManager"
PROPERTIES = "org.freedesktop.DBus.Properties"
ADAPTER = "org.bluez.Adapter1"
GATT_MANAGER = "org.bluez.GattManager1"
AD_MANAGER = "org.bluez.LEAdvertisingManager1"
AGENT_MANAGER = "org.bluez.AgentManager1"
GATT_SERVICE = "org.bluez.GattService1"
GATT_CHRC = "org.bluez.GattCharacteristic1"
AD = "org.bluez.LEAdvertisement1"
AGENT = "org.bluez.Agent1"

ROOT = "/org/carpi"
DEFAULT_MTU = 23
MGMT_INSTANCE = 1                 # advertising slot used when going through the kernel
SAMPLE_EVERY_S = 2                # Pi health + can0 readings for the dashboard
BEEP_EVERY_S = 1                  # carpi_beep: is there something to beep about?
NOTIFY_GAP_MS = 15                # pause between reply notifications (see TxCharacteristic)


def log(msg):
    print(msg, flush=True)


class NotSupported(dbus.exceptions.DBusException):
    _dbus_error_name = "org.bluez.Error.NotSupported"


class InvalidArgs(dbus.exceptions.DBusException):
    _dbus_error_name = "org.freedesktop.DBus.Error.InvalidArgs"


class Rejected(dbus.exceptions.DBusException):
    _dbus_error_name = "org.bluez.Error.Rejected"


# ---------- GATT objects (the shape BlueZ's example-gatt-server uses) ----------

class Application(dbus.service.Object):
    def __init__(self, bus):
        self.path = ROOT
        self.services = []
        super().__init__(bus, self.path)

    def get_path(self):
        return dbus.ObjectPath(self.path)

    @dbus.service.method(OBJECT_MANAGER, out_signature="a{oa{sa{sv}}}")
    def GetManagedObjects(self):
        out = {}
        for s in self.services:
            out[s.get_path()] = s.get_properties()
            for c in s.characteristics:
                out[c.get_path()] = c.get_properties()
        return out


class Service(dbus.service.Object):
    def __init__(self, bus, index, uuid):
        self.path = f"{ROOT}/service{index}"
        self.uuid = uuid
        self.characteristics = []
        super().__init__(bus, self.path)

    def get_path(self):
        return dbus.ObjectPath(self.path)

    def get_properties(self):
        return {GATT_SERVICE: {
            "UUID": self.uuid, "Primary": True,
            "Characteristics": dbus.Array([c.get_path() for c in self.characteristics],
                                          signature="o")}}

    @dbus.service.method(PROPERTIES, in_signature="s", out_signature="a{sv}")
    def GetAll(self, interface):
        if interface != GATT_SERVICE:
            raise InvalidArgs()
        return self.get_properties()[GATT_SERVICE]


class Characteristic(dbus.service.Object):
    def __init__(self, bus, index, uuid, flags, service):
        self.path = f"{service.path}/char{index}"
        self.uuid = uuid
        self.flags = flags
        self.service = service
        super().__init__(bus, self.path)

    def get_path(self):
        return dbus.ObjectPath(self.path)

    def get_properties(self):
        return {GATT_CHRC: {"Service": self.service.get_path(), "UUID": self.uuid,
                            "Flags": dbus.Array(self.flags, signature="s")}}

    @dbus.service.method(PROPERTIES, in_signature="s", out_signature="a{sv}")
    def GetAll(self, interface):
        if interface != GATT_CHRC:
            raise InvalidArgs()
        return self.get_properties()[GATT_CHRC]

    @dbus.service.method(GATT_CHRC, in_signature="a{sv}", out_signature="ay")
    def ReadValue(self, options):
        raise NotSupported()

    @dbus.service.method(GATT_CHRC, in_signature="aya{sv}")
    def WriteValue(self, value, options):
        raise NotSupported()

    @dbus.service.method(GATT_CHRC)
    def StartNotify(self):
        raise NotSupported()

    @dbus.service.method(GATT_CHRC)
    def StopNotify(self):
        raise NotSupported()

    @dbus.service.signal(PROPERTIES, signature="sa{sv}as")
    def PropertiesChanged(self, interface, changed, invalidated):
        pass


class TxCharacteristic(Characteristic):
    """Pi -> phone: reply lines as notifications.

    Replies go out through one queue, NOTIFY_GAP_MS apart, in pieces of at most
    carpi_control.NOTIFY_MAX bytes. Sending a 4 KB reply as one burst of MTU-sized (514-byte)
    notifications reached the Pi's log as sent but never arrived whole on the phone, and
    notifications are fire-and-forget, so nothing reported the loss. Small paced pieces each fit
    one radio packet and leave the phone's Bluetooth stack time to deliver them. The single queue
    also keeps two replies from interleaving."""

    def __init__(self, bus, index, service):
        super().__init__(bus, index, carpi_control.TX_UUID, ["encrypt-notify"], service)
        self.notifying = False
        self.queue = []                   # pieces still to notify, oldest first
        self.pumping = False

    @dbus.service.method(GATT_CHRC)
    def StartNotify(self):
        if not self.notifying:
            log("phone subscribed to replies")
        self.notifying = True

    @dbus.service.method(GATT_CHRC)
    def StopNotify(self):
        log("phone unsubscribed from replies")
        self.notifying = False
        if self.queue:
            log(f"  {len(self.queue)} unsent reply pieces dropped")
            self.queue.clear()

    def send(self, data, mtu, label=None):
        if not self.notifying:
            log("reply dropped: no phone is subscribed to replies")
            return False
        pieces = carpi_control.chunks(data, carpi_control.notify_size(mtu))
        self.queue.extend(pieces)
        if label:
            log(f"  {label}: {len(data)} bytes in {len(pieces)} notifications")
        if not self.pumping:
            self.pumping = True
            self._pump()
        return False                      # GLib.idle_add: run once

    def _pump(self):
        """Notify one piece; reschedule while more are queued (a GLib timeout callback)."""
        if not self.notifying or not self.queue:
            self.pumping = False
            return False
        piece = self.queue.pop(0)
        self.PropertiesChanged(GATT_CHRC, {"Value": dbus.Array(piece, signature="y")}, [])
        if self.queue:
            GLib.timeout_add(NOTIFY_GAP_MS, self._pump)
        else:
            self.pumping = False
        return False


class RxCharacteristic(Characteristic):
    """Phone -> Pi: request lines, in chunks of any size (long writes arrive with an offset)."""

    def __init__(self, bus, index, service, controller, tx):
        super().__init__(bus, index, carpi_control.RX_UUID, ["encrypt-write"], service)
        self.controller = controller
        self.tx = tx
        self.buffers = {}                 # one per phone, so two phones can't garble each other

    @dbus.service.method(GATT_CHRC, in_signature="aya{sv}")
    def WriteValue(self, value, options):
        device = str(options.get("device", ""))
        mtu = int(options.get("mtu", DEFAULT_MTU))
        buf = self.buffers.setdefault(device, carpi_control.LineBuffer())
        for line in buf.feed(bytes(value)):
            reply = self.controller.handle_line(line)
            cmd = _cmd(line)
            label = None
            if cmd not in ("status", "live"):        # polled every 0.5-2 s: too chatty to log
                label = f"{cmd} from {device.rsplit('/', 1)[-1]} (mtu {mtu})"   # never the request body
            GLib.idle_add(self.tx.send, reply, mtu, label)   # after WriteValue has returned
            after = self.controller.take_after()
            if after is not None:                    # shut down / restart once the reply is out
                log(f"{cmd}: acting in {carpi_control.POWER_DELAY_S} s")
                GLib.timeout_add_seconds(carpi_control.POWER_DELAY_S, _run_once, after)


def _run_once(action):
    try:
        action()
    except Exception as e:                       # e.g. polkit refused: log it, keep serving
        log(f"power action failed: {e}")
    return False                                 # GLib: don't repeat


def _cmd(line):
    try:
        return str(json.loads(line).get("cmd"))
    except (ValueError, AttributeError):
        return "unreadable request"


class Advertisement(dbus.service.Object):
    def __init__(self, bus, name):
        self.path = f"{ROOT}/advertisement0"
        self.name = name
        super().__init__(bus, self.path)

    def get_path(self):
        return dbus.ObjectPath(self.path)

    def get_properties(self):
        return {AD: {"Type": "peripheral",
                     "ServiceUUIDs": dbus.Array([carpi_control.SERVICE_UUID], signature="s"),
                     "LocalName": dbus.String(self.name)}}

    @dbus.service.method(PROPERTIES, in_signature="s", out_signature="a{sv}")
    def GetAll(self, interface):
        if interface != AD:
            raise InvalidArgs()
        return self.get_properties()[AD]

    @dbus.service.method(AD)
    def Release(self):
        log("advertisement released")


class Agent(dbus.service.Object):
    """Accepts "Just Works" pairing. That's only possible while the adapter is pairable, which
    is off except during a --pair window, so this doesn't let strangers in."""

    def __init__(self, bus):
        self.path = f"{ROOT}/agent"
        super().__init__(bus, self.path)

    @dbus.service.method(AGENT)
    def Release(self):
        pass

    @dbus.service.method(AGENT, in_signature="os")
    def AuthorizeService(self, device, uuid):
        pass

    @dbus.service.method(AGENT, in_signature="o", out_signature="s")
    def RequestPinCode(self, device):
        raise Rejected("no PIN entry on CarPi")

    @dbus.service.method(AGENT, in_signature="o", out_signature="u")
    def RequestPasskey(self, device):
        raise Rejected("no passkey entry on CarPi")

    @dbus.service.method(AGENT, in_signature="ouq")
    def DisplayPasskey(self, device, passkey, entered):
        pass

    @dbus.service.method(AGENT, in_signature="os")
    def DisplayPinCode(self, device, pincode):
        pass

    @dbus.service.method(AGENT, in_signature="ou")
    def RequestConfirmation(self, device, passkey):
        log(f"pairing with {device}")

    @dbus.service.method(AGENT, in_signature="o")
    def RequestAuthorization(self, device):
        log(f"pairing with {device}")

    @dbus.service.method(AGENT)
    def Cancel(self):
        pass


# ---------- setup ----------

def find_adapter(bus):
    """The first adapter that can host GATT services and advertise (hci0 on the Pi 4)."""
    om = dbus.Interface(bus.get_object(BLUEZ, "/"), OBJECT_MANAGER)
    for path, ifaces in om.GetManagedObjects().items():
        if GATT_MANAGER in ifaces and AD_MANAGER in ifaces:
            return path
    return None


def set_prop(bus, path, name, value):
    props = dbus.Interface(bus.get_object(BLUEZ, path), PROPERTIES)
    props.Set(ADAPTER, name, value)


def get_prop(bus, path, name):
    return dbus.Interface(bus.get_object(BLUEZ, path), PROPERTIES).Get(ADAPTER, name)


ADAPTER_HINT = ("check 'rfkill list', 'bluetoothctl show' and "
                "'journalctl -u bluetooth -b --no-pager | tail -20'")


def step(what, fn, *fn_args, fatal=True, hint=ADAPTER_HINT):
    """Run one setup call; on a BlueZ error say which step failed instead of a bare traceback.
    Fatal steps exit (systemd retries in 5 s); the others just log a warning."""
    try:
        fn(*fn_args)
        return True
    except dbus.exceptions.DBusException as e:
        msg = f"{what} failed: {e.get_dbus_name()}: {e.get_dbus_message()}"
        if hint:
            msg += f"\n  {hint}"
        if fatal:
            sys.exit(msg)
        log(f"warning: {msg}")
        return False


def kernel_advertise(index):
    """Add CarPi's advertisement straight to the kernel: connectable, LE only, general
    discoverable, the adapter name ("CarPi") in the scan response. Returns a label for what
    worked, or None.

    "LE only" matters: the Pi's chip also does classic Bluetooth, and a phone that sees a
    dual-mode device pairs over classic, which the Pi doesn't accept, so pairing fails with
    "failed to connect". With the kernel managing the flags it leaves that bit off, so the first
    try writes the Flags field itself."""
    uuid_ad = carpi_mgmt.uuid128_ad(carpi_control.SERVICE_UUID)
    le_only = carpi_mgmt.flags_ad(carpi_mgmt.AD_GENERAL_DISCOVERABLE | carpi_mgmt.AD_NO_BREDR)
    tries = [("LE only, discoverable, name",
              carpi_mgmt.CONNECTABLE | carpi_mgmt.LOCAL_NAME, le_only + uuid_ad),
             ("connectable, discoverable, name",
              carpi_mgmt.CONNECTABLE | carpi_mgmt.GENERAL_DISCOVERABLE | carpi_mgmt.LOCAL_NAME, uuid_ad),
             ("connectable", carpi_mgmt.CONNECTABLE, uuid_ad)]
    for label, flags, adv in tries:
        try:
            carpi_mgmt.send(index, carpi_mgmt.add_advertising(MGMT_INSTANCE, flags, adv))
            return label
        except (carpi_mgmt.MgmtError, OSError) as e:
            log(f"kernel advertising ({label}) refused: {e}")
    return None


def kernel_unadvertise(index):
    try:
        carpi_mgmt.send(index, carpi_mgmt.remove_advertising(MGMT_INSTANCE))
    except (carpi_mgmt.MgmtError, OSError) as e:
        log(f"removing the advertisement: {e}")


def open_pairing_window(bus, adapter, seconds):
    step("setting PairableTimeout", set_prop, bus, adapter, "PairableTimeout", dbus.UInt32(seconds))
    step("making the adapter pairable", set_prop, bus, adapter, "Pairable", dbus.Boolean(True))
    print(f"CarPi is pairable for {seconds} s. On the phone, open the config page, tap Connect,\n"
          f"pick CarPi and accept the pairing prompt.")


def main():
    ap = argparse.ArgumentParser(description="CarPi Bluetooth config service")
    ap.add_argument("--home", default="~/carpi", help="folder with presets/ and tag.txt")
    ap.add_argument("--status-file", default="/run/carpi/status.json")
    ap.add_argument("--name", default="CarPi", help="advertised Bluetooth name")
    ap.add_argument("--can", default="can0", help="CAN interface the dashboard reports on")
    ap.add_argument("--pair", type=int, nargs="?", const=120, metavar="SECONDS",
                    help="open a pairing window (default 120 s) and exit")
    args = ap.parse_args()

    dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
    bus = dbus.SystemBus()
    adapter = find_adapter(bus)
    if adapter is None:
        sys.exit("no Bluetooth LE adapter found (is bluetooth.service running? try "
                 "'rfkill unblock bluetooth')")
    if args.pair:
        open_pairing_window(bus, adapter, args.pair)
        return

    log(f"using adapter {adapter}")
    if not get_prop(bus, adapter, "Powered"):
        step("powering on the adapter", set_prop, bus, adapter, "Powered", dbus.Boolean(True))
    if get_prop(bus, adapter, "Pairable"):    # the pairing gate: must be closed outside --pair
        step("turning pairing off", set_prop, bus, adapter, "Pairable", dbus.Boolean(False))
    if get_prop(bus, adapter, "Alias") != args.name:
        step(f"renaming the adapter to {args.name}", set_prop, bus, adapter, "Alias",
             dbus.String(args.name), fatal=False, hint=None)

    store = carpi_presets.Store(args.home)
    sampler = carpi_system.Sampler(can=args.can, disk=args.home)
    sampler.sample()                       # first reading now; CPU % and frames/s need a second
    GLib.timeout_add_seconds(SAMPLE_EVERY_S, sampler.sample)
    home, run_dir = Path(args.home).expanduser(), Path(args.status_file).parent
    uploads = carpi_sync.Uploads(settings=home / "upload.json", logs=home / "logs",
                                 sync_file=run_dir / "sync.json", trigger=run_dir / "sync-now")
    stats = carpi_drives.Drives(logs=home / "logs", status_file=args.status_file)
    stats.start()                          # its own low-priority thread: follows the drive being recorded
    beeps = carpi_beep.Beeps(home / "beep.json")
    beeps.start()                          # its own thread plays the sounds; the buzzer is optional
    controller = carpi_control.Controller(store, args.status_file, system=sampler.snapshot,
                                          net=carpi_net.Net(), admin=carpi_admin.Admin(), uploads=uploads,
                                          stats=stats, beeps=beeps)

    def beep_tick():
        try:
            beeps.tick(time.monotonic(), controller.status(), sampler.snapshot())
        except Exception as e:             # a beep must never stop the Bluetooth service
            log(f"beeps: {type(e).__name__}: {e}")
        return True
    GLib.timeout_add_seconds(BEEP_EVERY_S, beep_tick)
    app = Application(bus)
    service = Service(bus, 0, carpi_control.SERVICE_UUID)
    tx = TxCharacteristic(bus, 1, service)
    rx = RxCharacteristic(bus, 0, service, controller, tx)
    service.characteristics = [rx, tx]
    app.services.append(service)
    ad = Advertisement(bus, args.name)
    agent = Agent(bus)

    loop = GLib.MainLoop()

    def failed(what):
        def cb(error):
            log(f"{what} failed: {error}")
            loop.quit()                    # systemd restarts us
        return cb

    agents = dbus.Interface(bus.get_object(BLUEZ, "/org/bluez"), AGENT_MANAGER)
    pair_hint = "already-paired phones still work; new pairings may not"
    if step("registering the pairing agent", agents.RegisterAgent, agent.path, "NoInputNoOutput",
            fatal=False, hint=pair_hint):
        step("making it the default agent", agents.RequestDefaultAgent, agent.path,
             fatal=False, hint=pair_hint)
    adapter_obj = bus.get_object(BLUEZ, adapter)
    dbus.Interface(adapter_obj, GATT_MANAGER).RegisterApplication(
        app.get_path(), {}, reply_handler=lambda: log("GATT service registered"),
        error_handler=failed("RegisterApplication"))
    index = int(str(adapter).rsplit("hci", 1)[-1])    # /org/bluez/hci0 -> 0
    kernel_ad = []                          # set once the kernel fallback is in use

    def bluez_refused(error):
        log(f"BlueZ advertising refused ({error.get_dbus_message()}); using the kernel directly")
        how = kernel_advertise(index)
        if how is None:
            failed("advertising")("the kernel refused too (does the unit grant CAP_NET_ADMIN?)")
            return
        kernel_ad.append(how)
        log(f"advertising as {args.name} (via kernel: {how})")

    dbus.Interface(adapter_obj, AD_MANAGER).RegisterAdvertisement(
        ad.get_path(), {}, reply_handler=lambda: log(f"advertising as {args.name}"),
        error_handler=bluez_refused)

    def bluez_owner(owner):
        if not owner:                      # bluetoothd restarted: our registrations are gone
            log("bluetoothd went away")
            loop.quit()
    bus.watch_name_owner(BLUEZ, bluez_owner)
    stopping = []

    def on_sigterm():                      # systemctl stop: clean up, exit 0
        stopping.append(True)
        loop.quit()
        return GLib.SOURCE_REMOVE
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, on_sigterm)
    try:
        loop.run()
    finally:
        if kernel_ad:                      # BlueZ doesn't know about this one: remove it ourselves
            kernel_unadvertise(index)
        beeps.close()
        try:
            agents.UnregisterAgent(agent.path)
        except dbus.exceptions.DBusException:
            pass
    sys.exit(0 if stopping else 1)         # 1 = failure; systemd restarts us


if __name__ == "__main__":
    main()
