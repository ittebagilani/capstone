# Display ESP32: table-side TFT

ST7735 1.8" (160×128) wired to its own ESP32 under the board. The Pi decides which screen to
show (`display/planner.py`, using the same `state_update`s the HMI gets) and sends one line
over WiFi. This sketch only draws.

## Wiring (same pins as the original demo sketch)

| TFT        | ESP32  |
|------------|--------|
| VCC, LED   | 3V3    |
| GND        | GND    |
| SCK        | GPIO18 |
| SDA / MOSI | GPIO23 |
| CS         | GPIO5  |
| A0 / DC    | GPIO2  |
| RST        | GPIO4  |

## Flash

```bash
cp firmware/actuator/secrets.h firmware/display/   # same hotspot credentials (gitignored)
arduino-cli lib install "Adafruit ST7735 and ST7789 Library" "Adafruit GFX Library"
arduino-cli compile --fqbn esp32:esp32:esp32 firmware/display
arduino-cli upload  --fqbn esp32:esp32:esp32 -p /dev/ttyUSB0 firmware/display
```

Fixed IP **172.20.10.12** on hotspot `itteba`, raw TCP port 23 (gantry is .10, actuator .11).
Without `secrets.h` it builds USB-serial only.

## Protocol

```
SCREEN <NAME>[|field|field|field]   -> OK   (ERR:unknown_screen / ERR:unknown_command)
PING                                -> OK
```

| Screen       | Fields                         |
|--------------|--------------------------------|
| `START`      |                                |
| `HUMAN_TURN` | human colour                   |
| `SCANNING`   | `PLAYER`/`ROBOT`, subtitle     |
| `HUMAN_MOVE` | move, piece                    |
| `THINKING`   | robot colour                   |
| `CAUTION`    |                                |
| `ROBOT_MOVE` | move, piece                    |
| `HAND_MOVE`  | move, piece                    |
| `PROMOTION`  |                                |
| `FAULT`      | header, title, subtitle        |
| `SETUP`      | title, subtitle                |
| `GAME_END`   | title, result                  |

Field order is fixed by `FIELDS` in `display/screens.py`, so a change there is a firmware
change too. The Pi re-sends the current screen every 3 s as a heartbeat. An identical line is
ACKed without a redraw, and after the ESP32 reboots the right screen is back within 3 s.

## Test it

```bash
nc 172.20.10.12 23                                   # then type: SCREEN ROBOT_MOVE|D8 > H4|Black queen
PYTHONPATH=. python scripts/tft_demo.py 172.20.10.12 # cycles every screen
CXRA_TFT=172.20.10.12 uvicorn backend.app:app --host 0.0.0.0   # live, follows the game
```
