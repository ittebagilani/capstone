"""FastAPI + WebSocket entrypoint. Wire contract: INTERFACES.md §6.

On connect the backend sends one state_update (game_state "idle" until a game starts).

Inbound message types:
  {"type": "new_game", "human_color": "white", "difficulty": 5}  - checks the start position
  {"type": "attempt_move"}                    - human is done moving: scan + infer now
  {"type": "promotion_choice", "piece": "q"}   - resolve a pending promotion (INTERFACES.md §6)
  {"type": "recovery_confirm"}                 - board physically restored, retry the scan
  {"type": "set_difficulty", "level": 7}       - 1..10, takes effect on the next engine move
  {"type": "recalibrate"}                      - idle only, board EMPTY: redo homography + reference
  {"type": "save_lighting", "name": "lamps"}   - idle only, board EMPTY: remember this lighting
                                                 (vision/lighting.py; scan() picks the best fit)
  {"type": "debug_move", "uci": "e2e4"}        - fake vision only: "physically" play a move

The table push button (on the TFT ESP32, CXRA_TFT) sends the same messages: attempt_move
in waiting_human, recovery_confirm in recovery, new_game when idle (see button_action).

Env: CXRA_VISION=fake|real (default fake), CXRA_MOTION (see motion/factory.py),
CXRA_SCAN_LOG (default logs/scans.jsonl). Serves the built HMI from frontend/dist at /.
"""
import asyncio
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

import chess
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.staticfiles import StaticFiles

from backend import bench, placement
from backend.engine import Engine
from display import build_panel
from backend.fake_vision import FakeVision
from backend.state import GameLoop, GameState
from motion.executor import MotionExecutor
from motion.factory import build_executor

# uvicorn only configures its own loggers; without this every `cxra.*` INFO line (each
# move's G-code listing, scan confidences) is silently dropped.
logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(name)s %(levelname)s: %(message)s")
logging.getLogger("cxra").setLevel(logging.INFO)
log = logging.getLogger("cxra.app")

ROOT = Path(__file__).resolve().parent.parent
FRONTEND_DIST = ROOT / "frontend" / "dist"
SCAN_LOG = Path(os.environ.get("CXRA_SCAN_LOG", ROOT / "logs" / "scans.jsonl"))

engine = Engine()
#: sim by default; CXRA_MOTION=real drives the gantry. See motion/factory.py.
motion = build_executor()
#: table-side ST7735; mirrors every state_update. CXRA_TFT=auto|on|off (display/__init__.py).
panel = build_panel()


@asynccontextmanager
async def lifespan(app: FastAPI):
    await engine.start()
    event_loop = asyncio.get_running_loop()
    panel.on_button = lambda: event_loop.call_soon_threadsafe(_on_button)  # TFT reader thread
    panel.start()
    # Connect only; homing waits for New game (or the bench's Home button). A homing fault
    # at boot used to kill the whole server, taking the HMI and the bench page down with it.
    # A device that is off at boot is reconnected from the bench page.
    await bench.start(motion)
    await _keep_home()
    try:
        yield
    finally:
        await bench.stop()
        await engine.stop()
        panel.close()
        if isinstance(motion, MotionExecutor):
            await motion.close()


async def _keep_home() -> None:
    """CXRA_KEEP_HOME=1: a server restart with the ESP32 still powered keeps its home, so
    adopt it instead of re-homing at the next New game. Only if FluidNC reports Idle: a reset
    or reboot leaves it in Alarm. Caveat: `$X` (unlock) also gives Idle without a home —
    only set this when the machine was homed and hasn't been reset or unlocked since."""
    if os.environ.get("CXRA_KEEP_HOME") != "1" or not isinstance(motion, MotionExecutor):
        return
    log = logging.getLogger("cxra.backend")
    try:
        rep = await motion.gantry.report()
    except Exception as exc:
        log.warning("CXRA_KEEP_HOME: can't read the gantry (%s); will home at New game", exc)
        return
    if rep["state"] == "Idle":
        motion.homed = True
        log.info("CXRA_KEEP_HOME: gantry Idle, keeping its existing home (%s)", rep)
    else:
        log.warning("CXRA_KEEP_HOME: gantry is %s, not Idle; will home at New game", rep["state"])


app = FastAPI(lifespan=lifespan)
app.include_router(bench.router)  # /bench: reeds + gantry + actuator, same links as the game
app.include_router(placement.router)  # /bench/place: camera-measured drop calibration


def make_vision():
    """CXRA_VISION=fake (default) or real — the real camera scan() is the one-line swap of
    CLAUDE.md §3.3. Anything with a .scan() -> dict works; vision.live is a module.

    The fake holds its own board: it models the *physical* board, which only changes when the
    human moves a piece (debug_move) or the robot finishes a move — not when the backend's
    stored position changes."""
    if os.environ.get("CXRA_VISION", "fake").lower() == "real":
        import vision.live  # Pi only: picamera2
        return vision.live
    return FakeVision(chess.Board())


@app.websocket("/ws")
async def ws_endpoint(websocket: WebSocket):
    await websocket.accept()
    vision = make_vision()
    fake = vision if isinstance(vision, FakeVision) else None
    loop: GameLoop

    async def execute(actions):
        result = await motion.execute(actions)
        if fake is not None and (result or {}).get("status") != "error":
            fake.set_board(loop.board.copy())  # the robot moved the "physical" pieces
        return result

    # Real camera, no actuator yet (CXRA_ACTUATOR=sim): the gantry runs the robot's move and
    # the human makes it by hand. With the fake camera, execute() already "moves" the pieces.
    by_hand = fake is None and os.environ.get("CXRA_ACTUATOR", "").lower() == "sim"
    loop = GameLoop(chess.Board(), vision.scan, engine, execute_fn=execute,
                    verify_robot_moves=True, scan_log=SCAN_LOG, robot_moves_by_hand=by_hand)
    loop.state = GameState.IDLE

    async def send(update):
        panel.post(update)  # non-blocking; the TFT worker thread draws it
        await websocket.send_json(update)

    await send(loop.snapshot("Start a new game"))

    async def stream(updates):
        async for update in updates:
            await send(update)

    # HMI messages and table-button presses share one queue, so they're handled one at a
    # time exactly as before. The button drives the newest session (the HMI open last).
    inbox: asyncio.Queue = asyncio.Queue()
    target = (inbox, loop)
    _button_targets.append(target)

    async def receive():
        try:
            while True:
                inbox.put_nowait(await websocket.receive_json())
        except WebSocketDisconnect:
            inbox.put_nowait(None)
        except Exception:
            inbox.put_nowait(None)
            raise

    receiver = asyncio.create_task(receive())
    try:
        while True:
            msg = await inbox.get()
            if msg is None:
                break
            msg_type = msg.get("type")

            if msg_type == "new_game":
                if isinstance(motion, MotionExecutor) and not await _home_for_game(send, loop):
                    continue
                motion.reset()  # graveyard fills from the first slot again
                if fake is not None:
                    fake.set_board(chess.Board())  # pretend the human set the pieces up
                color = chess.BLACK if msg.get("human_color") == "black" else chess.WHITE
                await stream(loop.new_game(color, msg.get("difficulty")))
            elif msg_type == "attempt_move":
                await stream(loop.play_human_turn())
            elif msg_type == "promotion_choice":
                await stream(loop.resolve_promotion(msg["piece"]))
            elif msg_type == "recovery_confirm":
                if fake is not None:
                    fake.set_board(loop.board.copy())  # pretend the human restored it
                await stream(loop.retry_scan())
            elif msg_type == "set_difficulty":
                await loop.set_difficulty(msg["level"])
                await send(loop.snapshot(f"Difficulty set to {loop.difficulty}"))
            elif msg_type == "recalibrate":
                await send(loop.snapshot(await _recalibrate(vision, loop)))
            elif msg_type == "save_lighting":
                await send(loop.snapshot(await _save_lighting(vision, loop, msg.get("name"))))
            elif msg_type == "debug_move":
                await stream(_debug_move(fake, loop, msg.get("uci", "")))
    except WebSocketDisconnect:
        pass
    finally:
        receiver.cancel()
        _button_targets.remove(target)


#: (inbox, GameLoop) per open HMI session; the table button acts on the last one.
_button_targets: list[tuple[asyncio.Queue, GameLoop]] = []


def button_action(state: GameState) -> dict | None:
    """What the table push button means right now: the HMI's main button for that state.
    Busy states (scanning / thinking / executing) and promotion (needs a piece choice on
    the HMI) ignore it."""
    if state == GameState.WAITING_HUMAN:
        return {"type": "attempt_move"}
    if state == GameState.RECOVERY:
        return {"type": "recovery_confirm"}
    if state == GameState.IDLE:
        return {"type": "new_game"}   # white, current difficulty
    return None


BUTTON_LOCKOUT_S = 1.0   # a double press must not queue the same action twice
_last_press = 0.0


def _on_button() -> None:
    global _last_press
    now = asyncio.get_running_loop().time()
    if now - _last_press < BUTTON_LOCKOUT_S:
        return
    _last_press = now
    if not _button_targets:
        log.info("Table button pressed with no HMI open; ignored")
        return
    inbox, loop = _button_targets[-1]
    msg = button_action(loop.state)
    log.info("Table button in %s -> %s", loop.state.value, msg and msg["type"])
    if msg is not None:
        inbox.put_nowait(msg)


async def _home_for_game(send, loop: GameLoop) -> bool:
    """Home before the first game of a power-on; later games reuse it (ensure_homed)."""
    if not motion.homed:
        await send(loop.snapshot("Homing the gantry... (watch it on /bench)"))
    try:
        await motion.ensure_homed()
    except Exception as exc:
        logging.getLogger("cxra.backend").error("homing failed: %s", exc)
        await send(loop.snapshot(f"Homing failed: {exc}. Fix it on the bench page (/bench), then New game."))
        return False
    return True


async def _recalibrate(vision, loop: GameLoop) -> str:
    if loop.state != GameState.IDLE:
        return "Recalibrate only between games"
    if not hasattr(vision, "recalibrate"):
        return "Fake vision — nothing to calibrate"
    try:
        return await asyncio.to_thread(vision.recalibrate)
    except RuntimeError as e:
        return f"Recalibration failed: {e}"


async def _save_lighting(vision, loop: GameLoop, name: str | None) -> str:
    """Between games or from RECOVERY (the HMI has no way back to idle mid-game). The board
    has to be cleared for it, so a game in RECOVERY is abandoned: back to idle."""
    if loop.state not in (GameState.IDLE, GameState.RECOVERY):
        return "Save lighting between games or while restoring the board, with the board empty"
    if not hasattr(vision, "add_lighting_profile"):
        return "Fake vision — no lighting to save"
    try:
        message = await asyncio.to_thread(vision.add_lighting_profile, name)
    except RuntimeError as e:
        return f"Saving lighting failed: {e}"
    loop.state = GameState.IDLE
    return message


async def _debug_move(fake: FakeVision | None, loop: GameLoop, uci: str):
    """Stand in for a human moving a piece, so the whole loop runs with no camera or pieces."""
    if fake is None:
        yield loop.snapshot("debug_move needs CXRA_VISION=fake")
        return
    if loop.state != GameState.WAITING_HUMAN:
        yield loop.snapshot("Not your turn right now")
        return
    try:
        move = chess.Move.from_uci(uci)
    except ValueError:
        move = None
    if move is None or move not in loop.board.legal_moves:
        yield loop.snapshot(f"Not a legal move: {uci!r}")
        return
    after = loop.board.copy()
    after.push(move)
    fake.set_board(after)
    async for update in loop.play_human_turn():
        yield update


if FRONTEND_DIST.exists():
    # Last, so /ws wins. One process serves the HMI and the socket — nothing extra at boot.
    app.mount("/", StaticFiles(directory=FRONTEND_DIST, html=True), name="frontend")
