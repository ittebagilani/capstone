# gantry_tools

Bench tools for the XY gantry (ESP32 + FluidNC), run on the Pi. The code the backend imports
to drive the gantry during a game lives in `motion/` (`motion/fluidnc.py`: homing, `ok`/`Idle`
waits); the FluidNC config is `firmware/gantry/config.yaml`. These scripts sit beside both.

Each tool owns the FluidNC link while it runs: stop the backend and the other tools first.

| Script | What it does |
| --- | --- |
| `gantry.py` | FluidNC from the Pi: `ports`, `flash`, `upload` (config.yaml), `send`, `log`, `term`. `--host 172.20.10.10` for WiFi. |
| `homing_ui.py` | Web page :8002. **Home (verified)** button = the backend's homing (`motion/homing.py`). Live reed lamps, hold-to-jog **without homing**, FluidNC's raw `$H` / `$HY` / `$HX`, map of where each reed turns on/off, TMC driver check at connect. |
| `calibrate_ui.py` | Web page :8001. Jog onto corner squares and graveyard slots, mark, write `firmware/coordinates.json`. |
| `make_coordinates.py` | Regenerate `firmware/coordinates.json` from measured corners (CLI). |
| `show_gcode.py` | Print the exact machine program for one chess move, no hardware needed. |

```bash
python gantry_tools/homing_ui.py --host 172.20.10.10
python gantry_tools/gantry.py --host 172.20.10.10 send '?'
```

## Known gantry faults (2026-12-01)

- **Motors don't move but FluidNC reports motion:** the ESP32 booted before motor power, so
  `$SS` shows `TMC driver not detected`. Power the motors first, or reboot FluidNC after.
  `homing_ui.py` checks this on every connect.
- **X reed reads closed with no magnet near it** (seen during `$HY`, and once while stationary):
  FluidNC latches it until reboot, then `$HX` backs off first and fails `ALARM:8`. Likely noise
  on the weak internal pull-up. Fix: 4.7 kΩ external pull-up + 100 nF to GND at the ESP32 pin.

## Homing (2026-12-01)

The backend no longer uses plain `$H`. `motion/homing.py` runs Alex's sketch logic from the Pi:
step in, stop and re-read the switch, back off until it opens, re-approach to prove the trigger
is real, then FluidNC's `$H<axis>` from 2 mm outside it, then check the switch closes at 0.
False triggers are skipped, a stuck reading triggers one FluidNC reboot, anything unverifiable
raises. Not a guarantee: the Pi reads FluidNC's report of the pin, not the pin. The RC filter
above is still the root fix.
