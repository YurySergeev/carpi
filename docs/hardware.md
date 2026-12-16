# Building CarPi

Everything plugs in: no soldering. The CAN HAT is all the car needs. The clock, the motion sensor, the
buzzer and the GPS are optional, and each one is used as soon as it's plugged in.

![Wiring map: the Raspberry Pi 4 with the CAN HAT, the OBD-II pins, the PiRTC on pins 1–10, the motion sensor's four sockets, the buzzer and the GPS](images/carpi-wiring.svg)

How the whole system fits together, from the car to the public analyzer: [the system map](images/carpi-system.svg).

## Parts

| Part | What it does | Where it goes |
| --- | --- | --- |
| Raspberry Pi 4 (2 GB) | Runs the logger, the Bluetooth service and the uploads | In the car, powered from the car's USB port |
| CAN HAT: MCP2515 + SIT65HVD230, 12 MHz crystal | Talks to the car over CAN (SPI0, interrupt on GPIO 25) | Pressed onto all 40 pins; its pins pass through on top |
| OBD-II pigtail | The car's diagnostic CAN bus | OBD-II pin 6 → the HAT's **H** screw, pin 14 → **L** |
| Adafruit PiRTC (PCF8523) + CR1220 cell | Keeps the time while the car is off | Pins 1–10, on top of the HAT (I2C bus 1, 0x68) |
| Adafruit MPU-6050 (STEMMA QT) | g-forces: launch, braking, cornering; a dyno that corrects for hills | Cable with sockets (Adafruit 4397, 150 mm) on pins 15, 16, 17, 20 (I2C bus 6, 0x68) |
| Arduino Modulino Buzzer | Beeps for ready, recording, sensors ready and problems | Chained off the motion sensor's second socket with a 200 mm STEMMA QT cable (Adafruit 4401); bus 6, 0x1E |
| Adafruit Ultimate GPS with USB | Position, true speed, altitude and the time, 10 times a second | A USB-C to USB-A cable into any USB port; the board on the dash |

**Why two I2C buses:** the PiRTC and the MPU-6050 both answer at address 0x68, so the motion sensor gets
its own bus (bus 6, on GPIO 22 and 23).

**Extras:** loose header strips aren't needed. A 50 mm STEMMA QT cable can replace the 200 mm one if the
buzzer sits right next to the sensor.

## Once, before the parts go in

On the Pi, from the repo:

```bash
sudo ~/carpi/pi-setup/install.sh
```

This turns on the I2C buses and the clock chip, names the GPS `/dev/carpi-gps`, and lets the logger set
the clock. The boot changes apply at the next boot. Details: [pi-setup](../pi-setup/README.md).

## Build

Do it with the power off. Count pins from pin 1: the end of the header away from the USB ports. Odd pins
are the row on the inside of the board, even pins the row on its edge.

1. **Shut down and unplug.** Use the phone page (Settings → Power) or `sudo shutdown -h now`. Wait until
   the green light stops flickering.
2. **Battery.** Press the CR1220 into the PiRTC, + side up. Without it the clock forgets the time at
   every power cut.
3. **CAN HAT.** If it came off, press it onto all 40 pins, lined up end to end.
4. **PiRTC.** Press it onto pins 1–10 on top of the HAT, its board lying over the HAT rather than hanging
   off the edge.
5. **Motion sensor.** The cable with sockets goes on four pins: **blue → 15**, **yellow → 16**,
   **red → 17** (3.3 V), **black → 20** (ground). The PiRTC covers the first five rows, so after it
   leave two rows empty: blue (inside) and yellow (edge) go on the next row, red on the inside pin of the
   row after that, and black on the edge pin of the one after that. Plug the other end into either socket
   on the MPU-6050; its green light shows it has power. Stick the sensor down firmly, at any angle: CarPi
   works out which way is forward.
6. **Buzzer.** Connect the 200 mm cable from the sensor's other socket to the buzzer.
7. **GPS.** USB-C to USB-A cable into any USB port; the board goes on the dash, with a view of the sky.
8. **Power on.**

## Check

| You should hear | It means |
| --- | --- |
| 1 short beep | Ready: the logger is running and the CAN link is up |
| 2 short | Recording a drive |
| 5 quick, higher | GPS fix and motion sensor aligned (once a drive) |
| 1 long, low, every 2 minutes | A problem: no CAN HAT or the CAN link down for 30 s, the logger not running for 60 s, or under 1 GB free |

On the phone page, the Dashboard shows a **GPS and motion sensor** card, and **Settings → Beeps → Test**
plays all four sounds.

On the Pi:

```bash
sudo apt install -y i2c-tools
sudo i2cdetect -y 1          # UU at 68: the PiRTC, in use by the kernel
sudo i2cdetect -y 6          # 1e: the buzzer, 68: the motion sensor
ls -l /dev/carpi-gps /dev/rtc0
```

If something's missing:

- **A long beep at power-on:** the CAN HAT isn't seated, or the pigtail is off. `dmesg | grep mcp251`
  should say `successfully initialized`.
- **No beeps and nothing on bus 6:** the buzzer hangs off the motion sensor, so both go missing together.
  Shut down, then check the four sockets (15, 16, 17, 20) row by row. No green light on the MPU-6050
  means red and black aren't on 17 and 20. If `/dev/i2c-6` doesn't exist, `install.sh` hasn't run or the
  Pi hasn't rebooted since.
- **A date years off after the first boot:** a brand-new PiRTC holds a random time until it's first set,
  and the kernel reads it at boot. The Pi corrects itself, and the PiRTC, as soon as it syncs over the
  internet.
- **No `UU` at 0x68 on bus 1:** the PiRTC isn't seated on pins 1–10.
- **No GPS fix:** a fresh start can take a minute or more outdoors. Indoors it may never get one.
