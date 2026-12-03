# Running a game headless (no monitor on the Pi, everything from the MacBook)

Everything below is done from the Mac: a terminal (SSH) and a browser.
Nothing is plugged into the Pi except power and the camera.

Addresses used throughout (iPhone hotspot `itteba`, 172.20.10.x):

| Device | Address | What it is |
|---|---|---|
| Pi | `raspberrypi.local` (user `ittsy`) | backend, vision, HMI |
| Gantry ESP32 (FluidNC) | `172.20.10.10` | XY |
| Actuator ESP32 | `172.20.10.11:23` | Z + magnet |
| TFT ESP32 | `172.20.10.12:23` | table-side screen + push button |

---

## 0. One-time setup (at home, with internet)

On the **Mac**:

```bash
ssh-keygen -t ed25519                      # skip if ~/.ssh/id_ed25519 exists
ssh-copy-id ittsy@raspberrypi.local        # no more password prompts
```

Optional: VS Code → install **Remote-SSH** → connect to `ittsy@raspberrypi.local`. Gives you
the editor + terminal on the Pi.

On the **Pi** (over SSH):

```bash
sudo apt install -y tmux                   # keeps the server alive when SSH drops

# Always end up on the hotspot, even if the iPhone wasn't advertising at boot:
sudo nmcli connection modify CXRA-hotspot connection.autoconnect-retries 0   # never give up
sudo nmcli connection modify FluidNC connection.autoconnect no               # never join the gantry's fallback AP
sudo cp ~/capstone/deploy/cxra-hotspot-watchdog.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now cxra-hotspot-watchdog
```

The watchdog ([deploy/hotspot-watchdog.sh](deploy/hotspot-watchdog.sh)) checks every 15 s: if
the Pi isn't on `itteba` but can see it, it switches. NetworkManager alone only picks the
hotspot if it's visible at the moment of boot, and never leaves another network for it later.
To stay on home WiFi while your phone hotspot is on: `sudo systemctl stop cxra-hotspot-watchdog`
(comes back at the next boot; `disable` to turn it off for good).

Already true, no action needed: SSH is enabled, mDNS (avahi) is running, and the Pi prefers
the `itteba` hotspot (`CXRA-hotspot`, priority 10) over any other known WiFi.

---

## 1. Power up, in this order

1. **iPhone hotspot ON**, *Maximize Compatibility* ON. Stay on the Personal Hotspot screen
   until devices join (iPhones stop advertising otherwise).
2. **Gantry motor PSU ON first**, then the gantry ESP32. (ESP32 booted without motor power →
   "TMC driver not detected" → reboot it after the PSU is on.)
3. Actuator ESP32, TFT ESP32.
4. Pi last. Give it ~40 s.
5. **Mac joins the `itteba` hotspot** — same network or nothing below works.

---

## 2. Get in

```bash
ssh ittsy@raspberrypi.local
```

If `raspberrypi.local` doesn't resolve: on the Mac run `arp -a | grep 172.20.10` and try each
address that isn't .10/.11/.12, or `dns-sd -G v4 raspberrypi.local`.

**Pi not on the hotspot?** Check the iPhone's Personal Hotspot screen: it shows the number of
connected devices. Then, in order:

1. Leave the Personal Hotspot screen **open** on the iPhone and wait 30 s. The watchdog
   switches the Pi as soon as it can see `itteba`.
2. Toggle *Maximize Compatibility* off and on (iPhones sometimes drop to 5 GHz-only).
3. Power-cycle the Pi with the hotspot screen open.
4. **Rescue cable:** plug an Ethernet cable straight from the Pi to the Mac (USB-C Ethernet
   adapter on the Mac), then `ssh ittsy@raspberrypi.local`. Works with no WiFi at all
   (link-local). Once in: `nmcli device wifi list` (is `itteba` visible?) and
   `sudo nmcli connection up CXRA-hotspot`.

Then on the Pi:

```bash
cd ~/capstone && source .venv/bin/activate
```

---

## 3. Pre-flight checks (Pi terminal, before starting the server)

Do these **before** step 4 — the actuator only accepts one TCP client, and the camera only
one program. Once the server is running it owns both.

| # | Check | Command | Pass |
|---|---|---|---|
| 1 | Pi is on the hotspot | `nmcli -t -f NAME con show --active` | lists `CXRA-hotspot` |
| 2 | ESP32s reachable | `for h in 10 11 12; do ping -c1 -W1 172.20.10.$h >/dev/null && echo .$h up \|\| echo .$h DOWN; done` | all three `up` |
| 3 | Gantry talks | `python gantry_tools/gantry.py --host 172.20.10.10 send '?'` | `<Alarm\|...>` or `<Idle\|...>` (Alarm is normal before homing) |
| 4 | Gantry drivers | `python gantry_tools/gantry.py --host 172.20.10.10 log` | no "TMC driver not detected" |
| 5 | Actuator talks | `nc 172.20.10.11 23` → type `?` ↵ → reply → **Ctrl-C** | replies, Ctrl-C closes it |
| 6 | Camera present | `rpicam-hello --list-cameras` | one camera listed |
| 7 | Camera framing | `PYTHONPATH=. python scripts/camera_preview.py` → Mac browser `http://raspberrypi.local:8002` → **Ctrl-C** when done | whole board in view, grid lines up |
| 8 | Stockfish | `which stockfish` | `/usr/games/stockfish` |
| 9 | Code is the right version | `git status && git log -1 --oneline` | expected branch/commit |

If a device is DOWN: power-cycle it. The gantry ESP32 falls back to its own AP `FluidNC` if
it booted before the hotspot was up — reboot it with the hotspot already on.

---

## 4. Start the game server (inside tmux)

```bash
tmux new -s cxra
cd ~/capstone && source .venv/bin/activate
CXRA_VISION=real CXRA_MOTION=real \
CXRA_GANTRY=172.20.10.10 CXRA_ACTUATOR=172.20.10.11 CXRA_TFT=172.20.10.12 \
uvicorn backend.app:app --host 0.0.0.0
```

Wait for `Application startup complete`. Then **detach: `Ctrl-b` then `d`**. The server keeps
running even if you close the laptop or SSH drops.

| To… | Do |
|---|---|
| see the server log again | `ssh ittsy@raspberrypi.local` → `tmux attach -t cxra` |
| stop the server | attach, then `Ctrl-C` |
| restart without re-homing (gantry ESP32 stayed powered, not reset/unlocked) | add `CXRA_KEEP_HOME=1` to the line above |
| test without the arm | `CXRA_ACTUATOR=sim` (moves logged, actuator not driven) |

---

## 5. Status from the Mac browser

| Page | URL | What it tells you |
|---|---|---|
| **Bench** | `http://raspberrypi.local:8000/bench` | gantry connected / state / X,Y / homed / drivers, reed lamps, actuator connected + top reed, live log. Reconnect buttons for a device that was off at boot. |
| **Game (HMI)** | `http://raspberrypi.local:8000/` | board (from FEN), game state, messages, problem squares on a bad scan |

### On the bench page, confirm:

1. Gantry **connected**, drivers **ok**.
2. Actuator **connected**.
3. Press **Home** (or let Start game do it). Gantry ends **Idle**, **homed**.
4. Actuator: run one UP/DOWN sequence with no piece under it.

### On the game page, with the board EMPTY (only when needed):

- **Recalibrate camera (empty board)** — only if the camera or board moved since last time.
- **Save current lighting (empty board)** — only if the room lighting is new (different lamps, daylight).
  Saved profiles live in `vision/lighting/`.

Then set up the pieces in the start position.

---

## 6. Play

1. HMI → choose colour + difficulty → **Start game**. It homes if needed and checks the start
   position with the camera.
2. Human moves, then presses **the table button** (TFT) or **"I've made my move"** on the HMI.
3. Robot replies; the HMI and TFT follow every state change.
4. **Error / Recovery:** the HMI shows the stored position and the problem squares. Put the
   board back to match, then **"Board restored — check again"** (or the table button).
5. **Promotion:** HMI asks which piece; place it by hand.

Phone works too: open the same URLs on any phone on `itteba`.

---

## 7. Debugging from the Mac while it runs

Second SSH window (don't touch the camera or actuator from here while the server runs):

```bash
cd ~/capstone
tmux attach -t cxra                         # live server log (G-code per move, scan confidences)
tail -f logs/scans.jsonl                    # every scan: 64 squares + confidences
ls -t logs/frames | head                    # warped frame per scan_id
```

Copy a frame to the Mac to look at it (run **on the Mac**):

```bash
scp ittsy@raspberrypi.local:capstone/logs/frames/<scan_id>.png .
```

---

## 8. Shut down

```bash
sudo shutdown -h now        # wait for the green LED to stop before pulling power
```

Pulling power without this can corrupt the SD card. Then turn off the motor PSU and ESP32s.

---

## Quick card

```
hotspot on → PSU → gantry ESP → actuator ESP → TFT ESP → Pi → Mac joins itteba
ssh ittsy@raspberrypi.local
cd ~/capstone && source .venv/bin/activate
checks: ping .10 .11 .12 · gantry.py send '?' · nc .11 23 '?' · camera_preview :8002
tmux new -s cxra → CXRA_VISION=real CXRA_MOTION=real CXRA_GANTRY=172.20.10.10 \
  CXRA_ACTUATOR=172.20.10.11 CXRA_TFT=172.20.10.12 uvicorn backend.app:app --host 0.0.0.0
Ctrl-b d
Mac: :8000/bench (connected, drivers ok, Home) → :8000/ (Start game)
end: sudo shutdown -h now
```
