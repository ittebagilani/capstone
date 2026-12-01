# Actuator firmware: Z servo + electromagnet

`actuator.ino` is Akil's calibration sketch with two additions: the Pi protocol (INTERFACES.md §4)
and a WiFi socket. Every calibration key still works. It does **not** run FluidNC: the gantry needs
a G-code motion controller, but this board only needs a socket that speaks lines, and that takes
about 30 lines of `WiFiServer`.

```
Pi ── WiFi, raw TCP 172.20.10.11:23 ──┐
   └─ or USB serial 115200 ───────────┴─> actuator.ino ─> servo (pin 27) + magnet (pin 26)
```

Both inputs accept the same commands. The reply goes back on the input the command came from.

## Build and flash

1. `cp secrets.example.h secrets.h` and set the `itteba` hotspot password. `secrets.h` is
   gitignored. Without it the sketch builds USB-only and prints a warning.
2. Arduino IDE, board **ESP32 Dev Module**, arduino-esp32 core **3.x** (the sketch uses
   `ledcAttach` and `server.accept()`, which are 3.x APIs). Upload.
3. Serial Monitor at 115200, line ending **Newline**. Every key is now one line: type `F`, press Enter.
4. Boot prints `WiFi: connected`. From the Pi: `nc 172.20.10.11 23`, then type `?`.

## The servo has no position sensor

It is a continuous-rotation servo, so the sketch tracks position by timing how long it runs
(`posMs`). Each height is stored as "milliseconds of down-travel from the top". That has
three consequences:

- **Every DOWN has to start from the top.** `DOWN` while not fully up gives `FAULT:not_raised`.
  Every motion program opens with `UP`, so in normal use this never fires.
- **UP overshoots on purpose.** It runs the computed travel plus `MARGIN` ms (default 300)
  so the carriage lands on the top hard stop every cycle. That cancels drift on every cycle.
  If the servo strains noticeably at the stop, lower the margin. Up and down speeds differ
  under load, so don't set it to 0.
- **Heights are only valid at the speed and trim they were measured at.** `STORE` saves the
  speed and trim with the height. Changing `+ - [ ]` afterwards prints a warning: re-store the heights.

A top limit/reed switch removes the guesswork. Set `TOP_SWITCH_PIN` (switch to GND, internal
pull-up) and `UP` runs until it closes instead of timing. If it doesn't close in time you get
`FAULT:top_switch_timeout`. **Recommended.** It's the same kind of reed switch the gantry already uses.

## Calibrating the three heights

Height classes, as the Pi maps them (`motion/config.py` `height_classes`, provisional until the
crowns are measured):

| Class | Pieces | Stroke |
|---|---|---|
| 1 | king, queen | shortest (tallest crowns). Plain `DOWN` means this one. |
| 2 | rook, bishop, knight | middle |
| 3 | pawn | longest |

For each class:

1. `u` to run fully up onto the stop, `s`, then `0`. This is now the top.
2. Put a piece of that class under the magnet.
3. `d` / `R` (nudge down) / `F` (nudge up) until the magnet just touches the crown.
   `m` then `u`/`s` checks that it actually picks up.
4. `STORE 1` (or 2, 3). It's saved to flash and survives reboot.
5. `u`, `s`, `0` to go back to the top before doing the next class.

`HEIGHTS` (or `p`) shows what's stored. Then test the real protocol: `UP`, `DOWN 2`, `MAG_ON`,
`UP`, `DOWN 2`, `MAG_OFF`, `UP`. Each should answer `OK` when the motion **finishes**.

If two classes come out within ~50 ms of each other, merge them in `height_classes` on the Pi.
Fewer classes means less to recalibrate.

## Protocol (what the Pi sends)

| Line | Does | Replies |
|---|---|---|
| `DOWN` / `DOWN 1..3` | Lower to that stored height | `OK` when there |
| `UP` | Raise to the top (no-op if already there) | `OK` when there |
| `MAG_ON` | Magnet on, 150 ms settle | `OK` |
| `MAG_OFF` / `DROP` | Magnet off, 150 ms settle | `OK` |

Faults: `busy` (a command arrived mid-move), `bad_height`, `height_not_calibrated`,
`not_raised`, `top_switch_timeout`, `stopped` (someone pressed `s` mid-command),
`unknown_command`. The Pi passes the reason through to the HMI and goes to RECOVERY.

`s` from any input stops the servo immediately, including during a Pi command. Keep a
Serial Monitor or `nc` session open while testing.

## Running it with the gantry

```
CXRA_MOTION=real CXRA_GANTRY=172.20.10.10 CXRA_ACTUATOR=172.20.10.11 uvicorn backend.app:app --host 0.0.0.0
```

`CXRA_ACTUATOR=/dev/ttyUSB1` uses USB instead. That's the fallback if the hotspot drops.
The Pi already waits for the gantry to report `Idle` before it sends `DOWN` (motion/README.md §4).

Only one TCP client is served at a time. A new connection (the Pi reconnecting, or you running
`nc`) replaces the old one, so close `nc` before starting the backend.
