"""Compiler tests: the action list -> G-code translation, and its repeatability."""
import chess
import pytest

from backend.state import GameLoop
from motion.config import MotionConfig
from motion.coordinates import CoordinateError, CoordinateTable, GraveyardAllocator
from motion.program import ActuatorCommand, GantryMove, MotionCompileError, compile_actions

TABLE = CoordinateTable.synthetic(square_size_mm=48.0, origin_mm=(24.0, 24.0))


def commands(program):
    return [s.command for s in program.steps if isinstance(s, ActuatorCommand)]


def moves(program):
    return [s for s in program.steps if isinstance(s, GantryMove)]


def test_normal_move_is_pick_then_place():
    program = compile_actions(
        [{"action": "pick_up", "square": "e2"}, {"action": "place", "square": "e4"}], TABLE
    )
    assert commands(program) == ["UP", "DOWN", "MAG_ON", "UP", "DOWN", "MAG_OFF", "UP"]
    assert [m.target for m in moves(program)] == ["e2", "e4"]


def test_gcode_matches_the_coordinate_table():
    program = compile_actions(
        [{"action": "pick_up", "square": "a1"}, {"action": "place", "square": "h8"}], TABLE
    )
    assert program.gcode == (
        "G21",
        "G90",
        "G1 X24.000 Y24.000 F6000",
        "G1 X360.000 Y360.000 F6000",
    )


def test_feed_comes_from_config():
    slow = MotionConfig(travel_feed_mm_min=1200)
    program = compile_actions([{"action": "pick_up", "square": "a1"}, {"action": "place", "square": "a2"}], TABLE, slow)
    assert moves(program)[0].gcode() == "G1 X24.000 Y24.000 F1200"


def test_every_program_starts_by_clearing_the_board():
    """An XY move with the actuator still down rakes the magnet across the pieces."""
    program = compile_actions([{"action": "pick_up", "square": "e2"}, {"action": "place", "square": "e4"}], TABLE)
    assert isinstance(program.steps[0], ActuatorCommand)
    assert program.steps[0].command == "UP"


def test_capture_drops_into_the_graveyard_before_the_move():
    actions = [
        {"action": "pick_up", "square": "e5"},
        {"action": "move_to_graveyard", "color": "black"},
        {"action": "pick_up", "square": "d4"},
        {"action": "place", "square": "e5"},
    ]
    program = compile_actions(actions, TABLE)
    assert commands(program) == [
        "UP",
        "DOWN", "MAG_ON", "UP",      # lift the captured piece
        "DOWN", "DROP", "UP",        # file it in the graveyard
        "DOWN", "MAG_ON", "UP",      # lift the capturing piece
        "DOWN", "MAG_OFF", "UP",     # place it
    ]
    assert program.graveyard_slots == ("black_1",)


def test_graveyard_colour_hint_picks_the_matching_column():
    allocator = GraveyardAllocator(TABLE)
    white = compile_actions(
        [{"action": "pick_up", "square": "e5"}, {"action": "move_to_graveyard", "color": "white"}],
        TABLE, allocator=allocator,
    )
    black = compile_actions(
        [{"action": "pick_up", "square": "d5"}, {"action": "move_to_graveyard", "color": "black"}],
        TABLE, allocator=allocator,
    )
    assert white.graveyard_slots == ("white_1",)
    assert black.graveyard_slots == ("black_1",)


def test_graveyard_slots_never_collide_across_a_game():
    allocator = GraveyardAllocator(TABLE)
    used = []
    for _ in range(12):
        program = compile_actions(
            [{"action": "pick_up", "square": "e5"}, {"action": "move_to_graveyard"}],
            TABLE, allocator=allocator,
        )
        used.extend(program.graveyard_slots)
    assert len(set(used)) == 12


def test_graveyard_slot_order_is_numeric_not_lexical():
    """white_10 must not fill before white_2."""
    assert TABLE.graveyard_slots("white")[:3] == ("white_1", "white_2", "white_3")
    assert TABLE.graveyard_slots("white")[9] == "white_10"


def test_full_graveyard_is_an_error_not_a_collision():
    small = CoordinateTable.synthetic(graveyard_slots_per_side=1)
    allocator = GraveyardAllocator(small)
    for _ in range(2):
        compile_actions(
            [{"action": "pick_up", "square": "e5"}, {"action": "move_to_graveyard"}],
            small, allocator=allocator,
        )
    with pytest.raises(CoordinateError, match="graveyard is full"):
        compile_actions(
            [{"action": "pick_up", "square": "e5"}, {"action": "move_to_graveyard"}],
            small, allocator=allocator,
        )


# -- repeatability ---------------------------------------------------------------------


def test_same_move_compiles_to_the_same_program():
    actions = [{"action": "pick_up", "square": "g1"}, {"action": "place", "square": "f3"}]
    first = compile_actions(actions, TABLE)
    second = compile_actions(actions, TABLE)
    assert first.move_id != second.move_id  # fresh id per move
    assert first.gcode == second.gcode
    assert first.checksum == second.checksum  # and the id must not leak into the hash


def test_different_moves_have_different_checksums():
    a = compile_actions([{"action": "pick_up", "square": "e2"}, {"action": "place", "square": "e4"}], TABLE)
    b = compile_actions([{"action": "pick_up", "square": "d2"}, {"action": "place", "square": "d4"}], TABLE)
    assert a.checksum != b.checksum


def test_listing_interleaves_gantry_and_actuator_in_execution_order():
    program = compile_actions(
        [{"action": "pick_up", "square": "e2"}, {"action": "place", "square": "e4"}], TABLE
    )
    body = [line for line in program.listing().split("\n") if not line.startswith(";")]
    assert body == [
        "G21", "G90",
        ">UP  ; safety: clear the board before any XY move",
        "G1 X216.000 Y72.000 F6000  ; -> e2",
        ">DOWN  ; descend over e2",
        ">MAG_ON  ; grip e2",
        ">UP  ; lift from e2",
        "G1 X216.000 Y168.000 F6000  ; -> e4",
        ">DOWN  ; descend over e4",
        ">MAG_OFF  ; release on e4",
        ">UP  ; retract from e4",
    ]


# -- rejection of impossible action lists ----------------------------------------------


def test_place_without_pick_up_is_rejected():
    with pytest.raises(MotionCompileError, match="nothing held"):
        compile_actions([{"action": "place", "square": "e4"}], TABLE)


def test_two_pick_ups_in_a_row_are_rejected():
    with pytest.raises(MotionCompileError, match="already holding"):
        compile_actions(
            [{"action": "pick_up", "square": "e2"}, {"action": "pick_up", "square": "d2"}], TABLE
        )


def test_program_ending_mid_carry_is_rejected():
    with pytest.raises(MotionCompileError, match="still holding"):
        compile_actions([{"action": "pick_up", "square": "e2"}], TABLE)


def test_promotion_never_reaches_the_gantry():
    with pytest.raises(MotionCompileError, match="pause_for_promotion"):
        compile_actions([{"action": "pause_for_promotion"}], TABLE)


def test_unknown_square_is_caught_before_anything_moves():
    with pytest.raises(CoordinateError, match="unknown square"):
        compile_actions([{"action": "pick_up", "square": "j9"}, {"action": "place", "square": "e4"}], TABLE)


def test_unknown_action_is_rejected():
    with pytest.raises(MotionCompileError, match="unknown action"):
        compile_actions([{"action": "teleport", "square": "e4"}], TABLE)


# -- the backend's own decompositions must all compile ---------------------------------


def _loop(board: chess.Board) -> GameLoop:
    return GameLoop(board, scan_fn=lambda: None, engine=None)


@pytest.mark.parametrize(
    "fen, uci",
    [
        ("rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1", "e2e4"),          # quiet
        ("rnbqkbnr/ppp1pppp/8/3p4/4P3/8/PPPP1PPP/RNBQKBNR w KQkq d6 0 2", "e4d5"),     # capture
        ("r3k2r/8/8/8/8/8/8/R3K2R w KQkq - 0 1", "e1g1"),                              # O-O
        ("r3k2r/8/8/8/8/8/8/R3K2R w KQkq - 0 1", "e1c1"),                              # O-O-O
        ("r3k2r/8/8/8/8/8/8/R3K2R b KQkq - 0 1", "e8g8"),                              # black O-O
        ("8/8/8/3pP3/8/8/8/4K2k w - d6 0 2", "e5d6"),                                  # en passant
    ],
)
def test_backend_decompositions_compile(fen, uci):
    board = chess.Board(fen)
    loop = _loop(board)
    actions = loop._actions_for(chess.Move.from_uci(uci))
    program = compile_actions(actions, TABLE)
    assert program.steps  # compiled without raising, which is the assertion that matters
    assert not any(isinstance(s, GantryMove) and s.target.startswith("graveyard") for s in program.steps) or (
        program.graveyard_slots
    )


def test_en_passant_removes_the_pawn_from_its_actual_square():
    board = chess.Board("8/8/8/3pP3/8/8/8/4K2k w - d6 0 2")
    actions = _loop(board)._actions_for(chess.Move.from_uci("e5d6"))
    # The captured pawn is on d5, not on the destination d6.
    assert actions[0] == {"action": "pick_up", "square": "d5", "piece": "p"}
    assert actions[1]["action"] == "move_to_graveyard"
    assert actions[1]["color"] == "black"
    program = compile_actions(actions, TABLE)
    assert moves(program)[0].target == "d5"


def test_castling_is_one_program_with_both_pieces():
    board = chess.Board("r3k2r/8/8/8/8/8/8/R3K2R w KQkq - 0 1")
    actions = _loop(board)._actions_for(chess.Move.from_uci("e1g1"))
    program = compile_actions(actions, TABLE)
    assert [m.target for m in moves(program)] == ["e1", "g1", "h1", "f1"]


def test_park_appended_when_table_has_one():
    from motion.coordinates import CoordinateTable
    from motion.program import GantryMove, compile_actions

    base = CoordinateTable.synthetic()
    parked = CoordinateTable(base.square_size_mm, {s: base.square(s) for s in "a1 b1 c1 d1 e1 f1 g1 h1".split()} | base._coordinates,
                             {k: base.graveyard_slot(k) for k in base.graveyard_slots()}, park=(6.0, 11.0))
    actions = [{"action": "pick_up", "square": "e2"}, {"action": "place", "square": "e4"}]
    last = compile_actions(actions, parked).steps[-1]
    assert isinstance(last, GantryMove) and (last.x, last.y) == (6.0, 11.0)
    assert not (isinstance(compile_actions(actions, base).steps[-1], GantryMove))  # no park -> unchanged


# --- actuator heights: DOWN <n> per piece (firmware/actuator/README.md) -----------------


def test_down_carries_the_held_pieces_height_to_every_descent():
    """A captured queen descends at height 1 to grip AND at the graveyard; the capturing pawn at 3."""
    board = chess.Board("rnb1kbnr/pppppppp/8/8/3q4/4P3/PPPP1PPP/RNBQKBNR w KQkq - 0 1")
    actions = _loop(board)._actions_for(chess.Move.from_uci("e3d4"))
    assert actions[0]["piece"] == "q" and actions[2]["piece"] == "p"
    downs = [c for c in commands(compile_actions(actions, TABLE)) if c.startswith("DOWN")]
    assert downs == ["DOWN 1", "DOWN 1", "DOWN 3", "DOWN 3"]


def test_castling_uses_king_then_rook_heights():
    board = chess.Board("r3k2r/8/8/8/8/8/8/R3K2R w KQkq - 0 1")
    actions = _loop(board)._actions_for(chess.Move.from_uci("e1g1"))
    downs = [c for c in commands(compile_actions(actions, TABLE)) if c.startswith("DOWN")]
    assert downs == ["DOWN 1", "DOWN 1", "DOWN 2", "DOWN 2"]


def test_pick_up_without_piece_sends_plain_down():
    """Plain DOWN is height 1 on the ESP32, the shortest (safe) stroke."""
    actions = [{"action": "pick_up", "square": "e2"}, {"action": "place", "square": "e4"}]
    assert [c for c in commands(compile_actions(actions, TABLE)) if c.startswith("DOWN")] == ["DOWN", "DOWN"]


def test_unknown_piece_is_rejected_before_movement():
    with pytest.raises(MotionCompileError):
        compile_actions([{"action": "pick_up", "square": "e2", "piece": "x"},
                         {"action": "place", "square": "e4"}], TABLE)


def _rig_table(black_x: float) -> CoordinateTable:
    """35 mm board whose one graveyard slot is the outer black column (0 = X switch trigger)."""
    t = CoordinateTable.synthetic(square_size_mm=35.0, origin_mm=(82.0, 30.0))
    return CoordinateTable(35.0, t._coordinates, {"black_9": (black_x, 271.0)}, source="rig.json")


CAPTURE = [{"action": "pick_up", "square": "e4"}, {"action": "move_to_graveyard"},
           {"action": "pick_up", "square": "e2"}, {"action": "place", "square": "e4"}]


def test_outer_black_graveyard_column_is_inside_travel():
    """Rig, 2026-12-02: the outer black column sits past the X switch (about -6) and the
    head reaches it. That is why X's limit is checked on the Pi, not in FluidNC."""
    program = compile_actions(CAPTURE, _rig_table(-6.2))
    assert any(m.target == "graveyard:black_9" and m.x == -6.2 for m in moves(program))


def test_move_outside_travel_is_rejected_before_anything_runs():
    with pytest.raises(MotionCompileError, match="black_9 at X-20.0 .* outside the gantry's travel"):
        compile_actions(CAPTURE, _rig_table(-20.0))
