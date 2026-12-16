"""pi-setup/ and systemd/: the sensor setup matches what the code looks for."""
import re
from pathlib import Path

import carpi_clock
import carpi_gps
import carpi_imu
import carpi_sensors

ROOT = Path(__file__).resolve().parent.parent
RULES = (ROOT / "pi-setup" / "60-carpi-sensors.rules").read_text()
INSTALL = (ROOT / "pi-setup" / "install.sh").read_text()
UNINSTALL = (ROOT / "pi-setup" / "uninstall.sh").read_text()


def test_the_gps_gets_the_name_the_reader_opens():
    gps = next(line for line in RULES.splitlines() if "SYMLINK" in line)
    assert 'ATTRS{idVendor}=="10c4"' in gps and 'ATTRS{idProduct}=="ea60"' in gps       # CP2102N
    assert f'SYMLINK+="{carpi_gps.UDEV_NAME.name}"' in gps


def test_the_clock_chip_is_readable_by_carpi():
    rtc = next(line for line in RULES.splitlines() if 'SUBSYSTEM=="rtc"' in line)
    assert f'KERNEL=="{carpi_clock.RTC_DEV.name}"' in rtc and 'GROUP="carpi"' in rtc


def test_the_logger_may_set_the_clock():
    unit = (ROOT / "systemd" / "carpi-logger.service").read_text()
    assert re.search(r"^AmbientCapabilities=CAP_SYS_TIME$", unit, re.M)


def test_install_puts_everything_in_place_and_uninstall_takes_it_out():
    for path in ("/etc/udev/rules.d/60-carpi-sensors.rules", "/etc/modules-load.d/carpi-i2c.conf"):
        assert path in INSTALL and path in UNINSTALL
    assert '"$repo/systemd/carpi-logger.service" /etc/systemd/system/carpi-logger.service' in INSTALL
    assert "carpi-logger.service.d/carpi-no-clock.conf" in INSTALL and "carpi-logger.service.d" in UNINSTALL
    assert f"/dev/i2c-{carpi_sensors.IMU_BUS}" in INSTALL


def test_the_motion_sensor_bus_is_the_one_the_boot_block_turns_on():
    import sys
    sys.path.insert(0, str(ROOT / "pi-setup"))
    import boot_config
    assert f"dtoverlay=i2c{carpi_sensors.IMU_BUS}" in boot_config.BLOCK
    import inspect
    assert inspect.signature(carpi_imu.Reader).parameters["bus"].default == carpi_sensors.IMU_BUS
