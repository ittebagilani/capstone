// CXRA actuator ESP32: continuous-rotation servo (Z) + electromagnet.
//
// Two ways to talk to it, same commands on both:
//   - USB serial, 115200 baud (Serial Monitor: line ending = "Newline")
//   - WiFi: raw TCP on port 23, same as FluidNC on the gantry (hotspot `itteba`, fixed IP)
//
// Two kinds of commands:
//   - Pi protocol (INTERFACES.md §4): DOWN [1-3], UP, MAG_ON, MAG_OFF, DROP.
//     Each one is answered with exactly one `OK` or `FAULT:<reason>` line, sent only
//     once the motion has finished, never when it starts.
//   - Calibration keys: one character per line (F R u d s 0 + - . , [ ] m n p ?), plus
//     STORE n / HEIGHTS / MARGIN ms. Same as Akil's original calibration sketch.
//
// The servo has no encoder, so position is tracked by timing how long it runs (posMs).
// Heights are stored as milliseconds of down-travel from the top, at the stored speed.
// That only holds if every DOWN starts from the same place, so:
//   - DOWN is refused unless the actuator is known to be fully up.
//   - UP overruns by `marginMs` so the carriage lands on the top stop every time, which
//     clears timing drift on every cycle. With a top switch fitted (TOP_SWITCH_PIN) UP
//     runs until the switch closes, which is better. Fit one if you can.

#include <WiFi.h>
#include <Preferences.h>

#if __has_include("secrets.h")
#include "secrets.h"            // WIFI_SSID / WIFI_PASS. Copy secrets.example.h. Gitignored.
#define WIFI_ENABLED 1
#else
#warning "secrets.h missing: building USB-serial only. Copy secrets.example.h to secrets.h for WiFi."
#define WIFI_ENABLED 0
#endif

// ---------- pins ----------
const int SERVO_PIN = 27;
const int MAGNET_PIN = 26;
const int TOP_SWITCH_PIN = 13;            // reed at the top of travel, to GND (internal pull-up); -1 = not fitted
const unsigned long TOP_DEBOUNCE_MS = 5;   // must read closed this long before it counts (a noise blip won't stop UP)
const bool TOP_SWITCH_ACTIVE_LOW = true;  // wired switch-to-GND with INPUT_PULLUP

// ---------- network (iPhone hotspot is 172.20.10.0/28; the gantry is .10) ----------
const IPAddress LOCAL_IP(172, 20, 10, 11);
const IPAddress GATEWAY(172, 20, 10, 1);
const IPAddress SUBNET(255, 255, 255, 240);
const uint16_t TCP_PORT = 23;

// ---------- servo PWM: 50 Hz, 16-bit ----------
const int SERVO_FREQ = 50;
const int SERVO_RES = 16;

int speedUs = 300;                         // speed offset from the stop point
const int SPEED_STEP = 25;
const int MIN_SPEED = 50;
const int MAX_SPEED = 400;
int stopUs = 1500;                         // trim value that holds the servo still
unsigned long nudgeMs = 200;               // one F / R nudge
const unsigned long MAX_RUN_MS = 15000;    // safety: manual u / d auto-stop

// ---------- protocol tuning ----------
const int NUM_HEIGHTS = 3;
long heightMs[NUM_HEIGHTS + 1] = {0, 0, 0, 0};  // [1..3], ms of down-travel from the top
long marginMs = 300;                       // UP overrun past the computed travel
const unsigned long MAG_SETTLE_MS = 150;   // let the field build / collapse before the next move

// ---------- motion state ----------
int dir = 0;                               // +1 up, -1 down, 0 stopped
bool isNudge = false;
unsigned long runStart = 0;
unsigned long runMs = 0;
bool magnetOn = false;

long netNudges = 0;
long posMs = 0;                            // signed travel time from the top (up = +)
bool posKnown = false;                     // false at boot until an UP or a manual `0`

// ---------- protocol state ----------
enum Op { OP_NONE, OP_DOWN, OP_UP, OP_SETTLE };
Op op = OP_NONE;
Print* opSrc = nullptr;                    // who gets the OK / FAULT for the running op
unsigned long settleStart = 0;

Print* out = &Serial;                      // where calibration chatter goes (the sender)
Preferences prefs;

#if WIFI_ENABLED
WiFiServer server(TCP_PORT);
WiFiClient client;
String wifiBuf;
#endif
String serialBuf;

// =====================================================================================
// servo + switch

void servoWriteUs(int us) {
  us = constrain(us, 500, 2400);
  uint32_t duty = (uint32_t)((us / 20000.0) * 65535.0);
  ledcWrite(SERVO_PIN, duty);
}

bool hasTopSwitch() { return TOP_SWITCH_PIN >= 0; }

bool topRaw() {
  bool level = digitalRead(TOP_SWITCH_PIN);
  return TOP_SWITCH_ACTIVE_LOW ? !level : level;
}

// Debounced state, updated every loop(). The gantry's reeds taught us one reading can't be
// trusted (rig, 2026-12-01): a glitch here would stop UP early and zero in the wrong place.
bool topStable = false;
bool topLastRaw = false;
unsigned long topRawSince = 0;

void updateTopSwitch() {
  if (!hasTopSwitch()) return;
  bool raw = topRaw();
  if (raw != topLastRaw) { topLastRaw = raw; topRawSince = millis(); }
  if (raw != topStable && millis() - topRawSince >= TOP_DEBOUNCE_MS) {
    topStable = raw;
    out->println(topStable ? "TOP:CLOSED" : "TOP:open");   // live state for the calibration page
  }
}

bool topSwitchClosed() {
  return hasTopSwitch() && topStable;
}

void beginRun(int d, unsigned long ms, bool nudge) {
  dir = d;
  isNudge = nudge;
  runStart = millis();
  runMs = ms;
  servoWriteUs(stopUs + d * speedUs);
}

// Stop the servo and add the elapsed run to the position. Returns elapsed ms.
unsigned long endRun() {
  servoWriteUs(stopUs);
  unsigned long elapsed = 0;
  if (dir != 0) {
    elapsed = millis() - runStart;
    posMs += (long)dir * (long)elapsed;
    if (isNudge) netNudges += dir;
  }
  dir = 0;
  isNudge = false;
  return elapsed;
}

void markAtTop() {
  posMs = 0;
  posKnown = true;
}

long maxHeight() {
  long m = 0;
  for (int i = 1; i <= NUM_HEIGHTS; i++) m = max(m, heightMs[i]);
  return m;
}

// =====================================================================================
// persistence (NVS). Heights only mean something at the speed/trim they were measured at,
// so those are stored alongside them.

void loadSettings() {
  prefs.begin("cxra", true);
  for (int i = 1; i <= NUM_HEIGHTS; i++) heightMs[i] = prefs.getLong(("h" + String(i)).c_str(), 0);
  speedUs = prefs.getInt("speed", speedUs);
  stopUs = prefs.getInt("stop", stopUs);
  marginMs = prefs.getLong("margin", marginMs);
  prefs.end();
}

void saveSettings() {
  prefs.begin("cxra", false);
  for (int i = 1; i <= NUM_HEIGHTS; i++) prefs.putLong(("h" + String(i)).c_str(), heightMs[i]);
  prefs.putInt("speed", speedUs);
  prefs.putInt("stop", stopUs);
  prefs.putLong("margin", marginMs);
  prefs.end();
}

// =====================================================================================
// reporting

void printHeights() {
  out->print("Heights (ms down from top):");
  for (int i = 1; i <= NUM_HEIGHTS; i++) {
    out->print("  "); out->print(i); out->print("="); out->print(heightMs[i]);
  }
  out->print("  | UP margin: "); out->print(marginMs);
  out->print(" ms | top switch: ");
  out->println(hasTopSwitch() ? (topSwitchClosed() ? "fitted, CLOSED" : "fitted, open") : "not fitted");
}

void printStatus() {
  out->print("Speed offset: "); out->print(speedUs);
  out->print(" us | Stop point: "); out->print(stopUs);
  out->print(" us | Nudge: "); out->print(nudgeMs);
  out->print(" ms | Magnet: "); out->println(magnetOn ? "ON" : "OFF");
  out->print("TALLY  net nudges: "); out->print(netNudges);
  out->print("  |  net time from zero: "); out->print(posMs);
  out->print(" ms");
  out->println(posKnown ? "  (negative = below top)" : "  (position UNKNOWN: press 0 at the top, or send UP)");
}

void printHelp() {
  out->println();
  out->println("--- Calibration keys (one per line) ---");
  out->println("F / R    nudge UP / DOWN (counted)");
  out->println("u / d    run UP / DOWN until s (15 s max)");
  out->println("s        STOP (also aborts a running Pi command)");
  out->println("0        this is the TOP: zero the counters here");
  out->println("+ / -    speed up / slow down (when stopped)");
  out->println(". / ,    longer / shorter nudge");
  out->println("[ / ]    trim the stop point");
  out->println("m / n    magnet ON / OFF");
  out->println("p / ?    show tally / help");
  out->println("STORE n  save the current depth as height n (1-3), with speed + trim");
  out->println("CLEAR    forget all stored heights");
  out->println("HEIGHTS  show stored heights");
  out->println("MARGIN ms  UP overrun past computed travel (no top switch)");
  out->println("--- Pi protocol ---");
  out->println("DOWN [n]  UP  MAG_ON  MAG_OFF  DROP   -> OK | FAULT:<reason>");
}

// =====================================================================================
// Pi protocol

void finishOp(const char* result) {
  Print* to = opSrc;
  op = OP_NONE;
  opSrc = nullptr;
  if (to) to->println(result);
  if (to != &Serial) { Serial.print("[net] < "); Serial.println(result); }
}

void protoReply(Print* src, const char* result) {
  src->println(result);
  if (src != &Serial) { Serial.print("[net] < "); Serial.println(result); }
}

void startSettle(Print* src) {
  op = OP_SETTLE;
  opSrc = src;
  settleStart = millis();
}

// Returns true if `verb` was a protocol command (handled, replied or pending).
bool handleProtocol(const String& verb, const String& arg, Print* src) {
  bool isProto = verb == "DOWN" || verb == "UP" || verb == "MAG_ON" || verb == "MAG_OFF" || verb == "DROP";
  if (!isProto) return false;
  if (src != &Serial) { Serial.print("[net] > "); Serial.print(verb); if (arg.length()) { Serial.print(" "); Serial.print(arg); } Serial.println(); }

  // MAG_OFF / DROP are always honoured, even mid-move or mid-settle: turning the magnet off is
  // the safe action, and refusing it with FAULT:busy left the magnet energised (rig, 2026-12-01).
  // When busy, reply at once and leave the running op (and its own reply) untouched.
  if ((verb == "MAG_OFF" || verb == "DROP") && (op != OP_NONE || dir != 0)) {
    magnetOn = false;
    digitalWrite(MAGNET_PIN, LOW);
    protoReply(src, "OK");
    return true;
  }

  if (op != OP_NONE || dir != 0) { protoReply(src, "FAULT:busy"); return true; }

  if (verb == "DOWN") {
    int cls = 1;                           // plain DOWN = height 1 (shortest stroke, the safe one)
    if (arg.length()) {
      cls = arg.toInt();
      if (cls < 1 || cls > NUM_HEIGHTS || arg != String(cls)) { protoReply(src, "FAULT:bad_height"); return true; }
    }
    if (heightMs[cls] <= 0) { protoReply(src, "FAULT:height_not_calibrated"); return true; }
    if (!posKnown || posMs != 0) { protoReply(src, "FAULT:not_raised"); return true; }
    op = OP_DOWN;
    opSrc = src;
    beginRun(-1, heightMs[cls], false);
    return true;
  }

  if (verb == "UP") {
    if (hasTopSwitch()) {
      if (topSwitchClosed()) { markAtTop(); protoReply(src, "OK"); return true; }
      long expect = posKnown ? -posMs : maxHeight();
      op = OP_UP;
      opSrc = src;
      beginRun(+1, (unsigned long)max(expect, 1000L) * 2 + 1000, false);   // timeout, not target
      return true;
    }
    if (posKnown && posMs >= 0) { markAtTop(); protoReply(src, "OK"); return true; }   // already up: no-op
    long travel = posKnown ? -posMs : max(maxHeight(), 1000L);           // unknown: full stroke
    op = OP_UP;
    opSrc = src;
    beginRun(+1, travel + marginMs, false);
    return true;
  }

  if (verb == "MAG_ON") {
    magnetOn = true;
    digitalWrite(MAGNET_PIN, HIGH);
    startSettle(src);
    return true;
  }

  // MAG_OFF and DROP: DROP is the graveyard release. The gantry has already positioned,
  // so for this actuator it is the same as MAG_OFF.
  magnetOn = false;
  digitalWrite(MAGNET_PIN, LOW);
  startSettle(src);
  return true;
}

// Called from loop(): finish timed runs and settles.
void serviceMotion() {
  if (dir > 0 && topSwitchClosed()) {
    endRun();
    markAtTop();
    if (op == OP_UP) finishOp("OK");
    else { out->println("Top switch: stopped, zeroed."); printStatus(); }
    return;
  }

  if (dir != 0 && millis() - runStart >= runMs) {
    unsigned long elapsed = endRun();
    if (op == OP_DOWN) {
      finishOp("OK");
    } else if (op == OP_UP) {
      if (hasTopSwitch()) {
        posKnown = false;                  // ran the whole timeout and never saw the switch
        finishOp("FAULT:top_switch_timeout");
      } else {
        markAtTop();                       // overran onto the hard stop
        finishOp("OK");
      }
    } else {
      out->print("Stopped after "); out->print(elapsed); out->println(" ms");
      printStatus();
    }
  }

  if (op == OP_SETTLE && millis() - settleStart >= MAG_SETTLE_MS) finishOp("OK");
}

// =====================================================================================
// calibration keys

void manualMove(int d, unsigned long ms, bool nudge) {
  if (op != OP_NONE) { out->println("Busy with a Pi command (s to abort)."); return; }
  if (dir != 0 && d != dir) {              // never reverse instantly
    endRun();
    out->println("Stopped. Send the command again to change direction.");
    printStatus();
    return;
  }
  if (dir == d) return;
  if (d > 0 && topSwitchClosed()) { out->println("Already at the top switch."); return; }
  beginRun(d, ms, nudge);
  out->println(d > 0 ? "Up" : "Down");
}

void warnIfHeightsStale() {
  if (maxHeight() > 0) out->println("NOTE: stored heights were timed at the old speed/trim. Re-STORE them.");
}

void handleKey(char c) {
  switch (c) {
    case 'F': manualMove(+1, nudgeMs, true); break;
    case 'R': manualMove(-1, nudgeMs, true); break;
    case 'u': manualMove(+1, MAX_RUN_MS, false); break;
    case 'd': manualMove(-1, MAX_RUN_MS, false); break;
    case 's':
    case ' ': {
      if (dir == 0 && op == OP_NONE) out->println("Already stopped.");
      unsigned long elapsed = endRun();
      if (op != OP_NONE) {
        posKnown = posKnown && op != OP_UP;  // an aborted UP leaves us somewhere unknown
        finishOp("FAULT:stopped");
      }
      if (elapsed) { out->print("Stopped after "); out->print(elapsed); out->println(" ms"); }
      printStatus();
      break;
    }
    case '0':
      endRun();
      netNudges = 0;
      markAtTop();
      out->println("Counters zeroed. This is the top.");
      break;
    case '+':
      if (dir != 0) { out->println("Stop first (s)."); break; }
      speedUs = min(speedUs + SPEED_STEP, MAX_SPEED);
      printStatus(); warnIfHeightsStale();
      break;
    case '-':
      if (dir != 0) { out->println("Stop first (s)."); break; }
      speedUs = max(speedUs - SPEED_STEP, MIN_SPEED);
      printStatus(); warnIfHeightsStale();
      break;
    case '.': nudgeMs = min(nudgeMs + 50UL, 1000UL); printStatus(); break;
    case ',': nudgeMs = max(nudgeMs - 50UL, 50UL); printStatus(); break;
    case '[':
      stopUs -= 2;
      if (dir == 0) servoWriteUs(stopUs);
      printStatus(); warnIfHeightsStale();
      break;
    case ']':
      stopUs += 2;
      if (dir == 0) servoWriteUs(stopUs);
      printStatus(); warnIfHeightsStale();
      break;
    case 'm': magnetOn = true; digitalWrite(MAGNET_PIN, HIGH); out->println("Magnet ON"); break;
    case 'n': magnetOn = false; digitalWrite(MAGNET_PIN, LOW); out->println("Magnet OFF"); break;
    case 'p': printStatus(); printHeights(); break;
    case '?': printHelp(); printStatus(); printHeights(); break;
    default:
      endRun();
      out->println("Unknown key: servo stopped");
      break;
  }
}

void handleLine(String line, Print* src) {
  line.trim();
  if (line.length() == 0) return;
  out = src;

  if (line.length() == 1) { handleKey(line[0]); return; }

  int space = line.indexOf(' ');
  String verb = space < 0 ? line : line.substring(0, space);
  String arg = space < 0 ? "" : line.substring(space + 1);
  verb.toUpperCase();
  arg.trim();

  if (handleProtocol(verb, arg, src)) return;

  if (verb == "STORE") {
    int n = arg.toInt();
    if (n < 1 || n > NUM_HEIGHTS) { out->println("Usage: STORE 1|2|3"); return; }
    if (dir != 0) { out->println("Stop first (s)."); return; }
    if (!posKnown) { out->println("Position unknown: go to the top and press 0 first."); return; }
    if (posMs >= 0) { out->println("Not below the top. Go down to the piece first."); return; }
    heightMs[n] = -posMs;
    saveSettings();
    out->print("Stored height "); out->print(n); out->print(" = "); out->print(heightMs[n]);
    out->print(" ms at speed "); out->print(speedUs); out->print(" / stop "); out->println(stopUs);
    printHeights();
    return;
  }
  if (verb == "CLEAR") {                   // forget all stored heights (DOWN n then faults)
    if (dir != 0) { out->println("Stop first (s)."); return; }
    for (int i = 1; i <= NUM_HEIGHTS; i++) heightMs[i] = 0;
    saveSettings();
    out->println("All heights cleared.");
    printHeights();
    return;
  }
  if (verb == "HEIGHTS") { printHeights(); return; }
  if (verb == "MARGIN") {
    long ms = arg.toInt();
    if (ms < 0 || ms > 3000) { out->println("Usage: MARGIN 0..3000"); return; }
    marginMs = ms;
    saveSettings();
    printHeights();
    return;
  }
  if (verb == "HELP") { printHelp(); return; }

  // Unknown multi-character line. Stop for safety, as the original sketch did, and answer
  // in protocol form so the Pi never waits on a typo until it times out.
  endRun();
  src->println("FAULT:unknown_command");
}

// Read whole lines from a stream into its buffer; dispatch each complete one.
void pump(Stream& s, String& buf, Print* src) {
  while (s.available()) {
    char c = s.read();
    if (c == '\n' || c == '\r') {
      if (buf.length()) handleLine(buf, src);
      buf = "";
    } else if (buf.length() < 64) {
      buf += c;
    }
  }
}

// =====================================================================================
// WiFi

#if WIFI_ENABLED
void startWifi() {
  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);                    // modem sleep adds 100+ ms latency per command
  WiFi.config(LOCAL_IP, GATEWAY, SUBNET);
  WiFi.setAutoReconnect(true);
  WiFi.begin(WIFI_SSID, WIFI_PASS);
  server.begin();
  server.setNoDelay(true);
  Serial.print("WiFi: joining "); Serial.print(WIFI_SSID);
  Serial.print(" as "); Serial.print(LOCAL_IP); Serial.print(":"); Serial.println(TCP_PORT);
}

void serviceWifi() {
  static wl_status_t last = WL_IDLE_STATUS;
  static unsigned long lastTry = 0;
  wl_status_t now = WiFi.status();
  if (now != last) {
    Serial.print("WiFi: "); Serial.println(now == WL_CONNECTED ? "connected" : "disconnected");
    last = now;
  }
  // setAutoReconnect gives up after "AP not found" (hotspot off at boot). Retry ourselves, so
  // turning the hotspot on after the ESP32 still works without a power cycle.
  if (now != WL_CONNECTED && millis() - lastTry > 10000) {
    lastTry = millis();
    WiFi.disconnect();
    WiFi.begin(WIFI_SSID, WIFI_PASS);
  }

  WiFiClient incoming = server.accept();
  if (incoming) {
    // One controller at a time. A new connection (the Pi reconnecting) replaces the old.
    if (client && client.connected()) client.stop();
    client = incoming;
    client.setNoDelay(true);
    wifiBuf = "";
    Serial.print("WiFi: client "); Serial.println(client.remoteIP());
  }
  if (client && client.connected()) pump(client, wifiBuf, &client);
}
#endif

// =====================================================================================

void setup() {
  Serial.begin(115200);
  pinMode(MAGNET_PIN, OUTPUT);
  digitalWrite(MAGNET_PIN, LOW);           // magnet starts off
  if (hasTopSwitch()) {
    pinMode(TOP_SWITCH_PIN, INPUT_PULLUP);
    delay(TOP_DEBOUNCE_MS + 2);
    topLastRaw = topStable = topRaw();     // settle the debounced state before the first use
    topRawSince = millis();
  }
  loadSettings();
  ledcAttach(SERVO_PIN, SERVO_FREQ, SERVO_RES);
  servoWriteUs(stopUs);
  if (topSwitchClosed()) markAtTop();
  delay(500);
#if WIFI_ENABLED
  startWifi();
#endif
  printHelp();
  printStatus();
  printHeights();
}

void loop() {
  updateTopSwitch();
  pump(Serial, serialBuf, &Serial);
#if WIFI_ENABLED
  serviceWifi();
#endif
  serviceMotion();
}
