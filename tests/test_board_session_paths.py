"""Regressions found reviewing the paths the hardware session exercises.

``Board`` below answers the game channel the way docs/ENGINEERING_REFERENCE.md
describes: GAME_END → HOME, GAME_START → Waiting Side, SIDE → motion then
BLE_MOVE_DONE. Everything goes through the real notification callbacks.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import chess
import pytest

from custom_components.phantom_chess import const
from custom_components.phantom_chess import coordinator as coord_mod
from custom_components.phantom_chess.game_library import GameLibrary, SavedGame
from custom_components.phantom_chess.puzzles import Puzzle

from .ble_mock import FakeBleakClient, drain_tasks, make_coordinator

PUZZLE_DATA = json.loads(
    (Path(__file__).parent / "fixtures" / "lichess_puzzle_daily.json").read_text()
)
PUZZLE = Puzzle.from_lichess(PUZZLE_DATA)


class Board(FakeBleakClient):
    """A board that completes every operation, unless told otherwise."""

    def __init__(self) -> None:
        super().__init__(read_values={const.UUID_VERSION: b"0.3.3"})
        self.during_motion: list[tuple[str, bytes]] = []  # sent once, before move-done
        self.drop_on_next_motion = False

    def _later(self, uuid: str, data: bytes) -> None:
        asyncio.get_running_loop().call_soon(self.notify, uuid, data)

    async def write_gatt_char(self, uuid: str, data: bytes, response: bool = True) -> None:
        await super().write_gatt_char(uuid, data, response)
        if uuid.lower() != const.UUID_GAME.lower():
            return
        if data[0] == 0x01:
            self._later(const.UUID_FIRMWARE_STATE, b"HOME")
        elif data[0] == 0x00:
            self._later(const.UUID_FIRMWARE_STATE, b"Waiting Side")
        elif data[0] in (0x0A, 0x05):
            if self.drop_on_next_motion:
                self.drop_on_next_motion = False
                asyncio.get_running_loop().call_soon(asyncio.ensure_future, self.disconnect())
                return
            for item in self.during_motion:
                self._later(*item)
            self.during_motion = []
            self._later(const.UUID_GAME, b"\x0c1")

    def human(self, frame: str) -> None:
        self.notify(const.UUID_GAME, b"\x03" + frame.encode())


@pytest.fixture
async def rig(monkeypatch):
    """A connected coordinator with a saved-game library and quick sleeps."""
    real_sleep = asyncio.sleep
    monkeypatch.setattr(coord_mod.rt, "_sleep", lambda s: real_sleep(min(s, 0.002)))
    board = Board()

    def client(_device, disconnected_callback=None, **_kw):
        board._disconnected_callback = disconnected_callback
        return board

    monkeypatch.setattr(coord_mod, "BleakClient", client)
    monkeypatch.setattr(coord_mod, "async_ble_device_from_address", lambda *a, **k: MagicMock())
    monkeypatch.setattr(coord_mod, "async_delete_issue", lambda *a, **k: None)
    c = make_coordinator(ble_connected=False)
    c.hass.services.async_call = AsyncMock()
    c._announce_via_tts = AsyncMock()
    c._get_ai_move = AsyncMock(return_value=None)
    c._fetch_puzzle = AsyncMock(return_value=PUZZLE_DATA)
    c._library = GameLibrary(AsyncMock(async_load=AsyncMock(return_value=None)))
    c.player_color = "white"
    c.board = board
    links = []

    async def connect() -> None:
        links.append(asyncio.create_task(c._ble_connect_and_run()))
        await until(lambda: c._ble_connected and const.UUID_GAME.lower() in board.notify_callbacks
                    and c._matrix_poll_task is not None)

    c.connect = connect
    await connect()
    yield c
    c._stop_event.set()
    if c._local_game_task and not c._local_game_task.done():
        c._local_game_task.cancel()
    for task in links:
        task.cancel()
    await asyncio.gather(*links, return_exceptions=True)
    await drain_tasks()


async def until(condition, timeout: float = 2.0) -> None:
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.001)


async def settle() -> None:
    await asyncio.sleep(0.03)


def played(c) -> list[str]:
    return [m.uci() for m in c._board.move_stack]


def set_position(c, fen: str) -> None:
    c._board = chess.Board(fen)
    c._analysis_board = c._board.copy()


# ── Moves made on the board ─────────────────────────────────────────────


async def test_human_move_made_while_the_computer_moves_is_kept(rig):
    c = rig
    await c.async_start_local_game()
    c._get_ai_move.side_effect = ["e7e5", None]
    c.board.during_motion = [(const.UUID_GAME, b"\x03M 1 g1-f3")]
    c.board.human("M 1 e2-e4")
    await until(lambda: len(played(c)) >= 2)
    await settle()
    assert played(c) == ["e2e4", "e7e5", "g1f3"]


async def test_setup_motion_is_not_recorded_as_a_move(rig):
    """Returning Black's e-pawn (e5-e7) is White's e2-e4 once rotated."""
    c = rig
    c.board.during_motion = [
        (const.UUID_FIRMWARE_STATE, b"Setting Up"),
        (const.UUID_GAME, b"\x03M 1 e5-e7"),
        (const.UUID_FIRMWARE_STATE, b"Board Playing"),
    ]
    await c.async_start_local_game()
    await settle()
    assert played(c) == []


async def test_computers_pieces_cannot_be_moved_by_hand(rig):
    """The rook half of White's O-O-O (a1-d1) rotates to Black's d8-a8."""
    c = rig
    await c.async_start_local_game()
    set_position(c, "3rk3/8/8/8/8/8/8/2KR4 b - - 0 1")
    c.board.human("M 1 a1-d1")
    await settle()
    assert played(c) == []


async def test_computer_promotion_echo_is_suppressed():
    c = make_coordinator()
    before = chess.Board("4k3/8/8/8/8/8/4p3/K7 b - - 0 1")
    c._set_last_ai_move("e2e1q", mv=chess.Move.from_uci("e2e1q"), pre_move_board=before)
    assert c._is_ai_echo("M 2 e2-e1")
    assert c._is_ai_echo("M 1 e8-e7")  # rotated report


# ── Promotion ───────────────────────────────────────────────────────────

PROMOTION = "8/4P1k1/8/8/8/8/P7/4K3 w - - 0 1"


async def test_promotion_on_the_board_waits_for_the_piece_choice(rig):
    c = rig
    await c.async_start_local_game()
    set_position(c, PROMOTION)
    c.board.writes.clear()
    c.board.human("M 1 e7-e8")
    await settle()
    assert c.promotion_pending == "e7e8" and played(c) == []
    assert c.board.writes_to(const.UUID_GAME) == []  # not verified until a piece is chosen
    await c.async_execute_dashboard_move("e7e8n")
    await settle()
    assert played(c) == ["e7e8n"]
    assert c.promotion_pending is None
    # The pawn is already on e8: verify with the piece, do not drive the move.
    assert c.board.writes_to(const.UUID_GAME) == [b"\x03N"]
    await until(lambda: c._get_ai_move.await_count == 1)


async def test_promotion_choice_works_in_a_two_player_game(rig):
    c = rig
    await c.async_start_two_player_game()
    set_position(c, "4k3/8/8/8/8/8/K3p3/8 b - - 0 1")
    c.board.human("M 1 e2-e1")
    await settle()
    await c.async_execute_dashboard_move("e2e1", promotion="Q")
    await settle()
    assert played(c) == ["e2e1q"]


async def test_another_move_replaces_a_pending_promotion(rig):
    c = rig
    await c.async_start_local_game()
    set_position(c, PROMOTION)
    c.board.human("M 1 e7-e8")
    await settle()
    c.board.human("M 1 e1-d1")
    await settle()
    assert played(c) == ["e1d1"] and c.promotion_pending is None


# ── Bluetooth loss, resume ──────────────────────────────────────────────


async def _resume_after_reconnect(c):
    await c.connect()
    assert c._state["recovery_available"]
    c._get_ai_move.side_effect = None
    c._get_ai_move.return_value = None
    await c.async_resume_game()
    assert c._local_game_active
    assert c._state["physical_operation"] == "idle"


async def test_link_lost_during_the_computers_move_can_be_resumed(rig):
    c = rig
    await c.async_start_local_game()
    c._get_ai_move.side_effect = ["e7e5"]
    c.board.drop_on_next_motion = True
    c.board.human("M 1 e2-e4")
    await until(lambda: c._state.get("physical_operation") == "uncertain")
    await settle()
    await _resume_after_reconnect(c)
    assert played(c) == ["e2e4"]


async def test_link_lost_before_the_computers_move_can_be_resumed(rig):
    c = rig
    await c.async_start_local_game()

    async def think(_board):
        await c.board.disconnect()
        return "e7e5"

    c._get_ai_move.side_effect = think
    c.board.human("M 1 e2-e4")
    await until(lambda: not c._local_game_active)
    await settle()
    await _resume_after_reconnect(c)
    assert played(c) == ["e2e4"]


async def test_link_lost_during_a_dashboard_move_can_be_resumed(rig):
    c = rig
    await c.async_start_local_game()
    c.board.drop_on_next_motion = True
    with pytest.raises(ConnectionError):
        await c.async_execute_dashboard_move("e2e4")
    await settle()
    await _resume_after_reconnect(c)
    assert played(c) == [] and not c.paused


async def test_link_lost_during_take_back_can_be_resumed(rig):
    c = rig
    await c.async_start_local_game()
    c._get_ai_move.side_effect = ["e7e5"]
    c.board.human("M 1 e2-e4")
    await until(lambda: len(played(c)) == 2)
    await settle()
    c.board.drop_on_next_motion = True
    with pytest.raises(ConnectionError):
        await c.async_takeback(2)
    await settle()
    await _resume_after_reconnect(c)
    assert played(c) == ["e2e4", "e7e5"]


async def test_resume_continues_a_game_paused_with_save(rig):
    c = rig
    await c.async_start_local_game()
    await c.async_save_game()
    assert c.paused
    await c.async_resume_game()
    assert not c.paused and c._local_game_active


async def test_continue_while_disconnected_stays_paused(rig):
    c = rig
    await c.async_start_local_game()
    await c.async_set_pause(True)
    await c.board.disconnect()
    with pytest.raises(RuntimeError):
        await c.async_set_pause(False)
    assert c.paused and c._state["game_status"] == const.STATUS_PAUSED


async def test_resuming_keeps_the_players_colour_preference(rig):
    c = rig
    c.player_color = "random"
    saved = SavedGame.capture(chess.Board(), player_color="black")
    await c._library.put(saved)
    await c.async_resume_game()
    assert c._our_color == chess.BLACK
    assert c.player_color == "random"


async def test_online_game_continues_after_resume_from_phone(rig):
    c = rig
    c._game_id = "abc"
    c._our_color = chess.WHITE
    c.paused = True
    c._state["physical_operation"] = "uncertain"
    await c.async_resume_from_phone()
    assert c._state["physical_operation"] == "idle" and not c.paused
    c._game_id = None


# ── Ending and resetting ────────────────────────────────────────────────


async def test_end_game_finishes_the_saved_game(rig):
    c = rig
    await c.async_start_local_game()
    game_id = c._saved_game_id
    await c.async_back_to_modes()
    assert c._library.get(game_id).status == "finished"
    assert c._library.recovery_id is None and not c._state["recovery_available"]


async def test_end_game_still_ends_when_the_save_fails(rig):
    c = rig
    await c.async_start_local_game()
    c._library._store.async_save = AsyncMock(side_effect=OSError("disk full"))
    await c.async_back_to_modes()
    assert not c._local_game_active and c._state["local_game_active"] is False
    assert c._state["journal_error"]


async def test_reset_after_mate_clears_the_result(rig):
    c = rig
    c._board = chess.Board("R5k1/5ppp/8/8/8/8/8/6K1 b - - 0 1")
    c._state["game_status"] = const.STATUS_CHECKMATE
    await c.async_reset_position()
    assert c._state["game_status"] == const.STATUS_IDLE


async def test_firmware_move_from_unknown_square_is_not_a_mode(rig):
    """``N b?-b1`` was captured on the state channel after GAME_END."""
    c = rig
    c._apply_firmware_mode_state("HOME")
    c._apply_firmware_mode_state("N b?-b1")
    assert c._state["firmware_mode"] == "HOME"
    assert c._state["firmware_last_move"] == "N b?-b1"


# ── Puzzles and drills ──────────────────────────────────────────────────


@pytest.mark.parametrize("start", [
    lambda c: c.async_start_puzzle("daily"), lambda c: c.async_start_drill("queen_mate"),
])
async def test_ended_puzzle_or_drill_does_not_run_the_next_game(rig, start):
    c = rig
    await start(c)
    await c.async_back_to_modes()
    assert "puzzle" not in c._state and "drill" not in c._state
    await c.async_start_local_game()
    c._get_ai_move.side_effect = ["e7e5"]
    c.board.human("M 1 e2-e4")
    await until(lambda: len(played(c)) == 2)
    assert played(c) == ["e2e4", "e7e5"]


async def test_puzzle_that_lost_the_board_does_not_run_the_next_game(rig):
    c = rig
    await c.async_start_puzzle("daily")
    c._local_game_active = False  # as _play_puzzle_move leaves it
    await c.async_start_local_game()
    assert c._puzzle is None and "puzzle" not in c._state


async def test_puzzle_and_drill_keep_the_players_colour_preference(rig):
    c = rig
    await c.async_start_drill("hold_the_draw")
    assert c._our_color == chess.BLACK and c.player_color == "white"
    await c.async_back_to_modes()
    c.player_color = "random"
    await c.async_start_puzzle("daily")
    assert c.player_color == "random"


async def test_wrong_try_is_taken_back_on_the_board(rig):
    c = rig
    await c.async_start_puzzle("daily")
    wrong = next(m for m in c._board.legal_moves if m.uci() != PUZZLE.solution[0] and not m.promotion)
    c.board.human(f"M 1 {wrong.uci()[:2]}-{wrong.uci()[2:]}")
    await until(lambda: c._puzzle.mistakes == 1 and not played(c))
    await settle()
    assert c._board.fen() == PUZZLE.start_fen and not c.paused
    first = PUZZLE.solution[0]
    c.board.human(f"M 1 {first[:2]}-{first[2:4]}")
    await until(lambda: played(c) == list(PUZZLE.solution[:2]))


async def test_take_back_is_refused_during_a_puzzle(rig):
    c = rig
    await c.async_start_puzzle("daily")
    first = PUZZLE.solution[0]
    c.board.human(f"M 1 {first[:2]}-{first[2:4]}")
    await until(lambda: len(played(c)) == 2)
    await settle()
    with pytest.raises(RuntimeError, match="puzzle"):
        await c.async_takeback(2)
    assert len(played(c)) == 2


async def test_failed_wrong_try_guidance_can_be_followed(rig):
    """Continue is refused while uncertain, so it must not be suggested."""
    c = rig
    await c.async_start_puzzle("daily")
    wrong = next(m for m in c._board.legal_moves if m.uci() != PUZZLE.solution[0] and not m.promotion)
    c.board.drop_on_next_motion = True
    c.board.human(f"M 1 {wrong.uci()[:2]}-{wrong.uci()[2:]}")
    await until(lambda: c._state.get("puzzle_error"))
    assert "continue" not in c._state["puzzle_error"]
    assert "End the puzzle" in c._state["puzzle_error"]


async def test_solution_stops_when_another_game_starts(rig):
    c = rig
    await c.async_start_puzzle("daily")
    showing = asyncio.create_task(c.async_puzzle_show_solution())
    with patch("custom_components.phantom_chess.puzzle_mode.SOLUTION_STEP_DELAY_S", 0.2):
        await until(lambda: len(played(c)) == 1)
        await settle()
        await c.async_back_to_modes()
        await c.async_start_local_game()
        await showing
    assert played(c) == [] and c._local_game_active


# ── Online and two-player ───────────────────────────────────────────────


def _accepting_session():
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=MagicMock(status=200))
    cm.__aexit__ = AsyncMock(return_value=None)
    return MagicMock(post=MagicMock(return_value=cm))


@pytest.mark.parametrize("moves,left", [(["e2e4", "e7e5"], 0), (["e2e4", "e7e5", "g1f3"], 2)])
async def test_online_take_back_matches_lichess(rig, moves, left):
    """Against its AI, Lichess rewinds two plies on your turn and one on its turn."""
    c = rig
    c._game_id = "abc"
    c._our_color = chess.WHITE
    for uci in moves:
        c._board.push_uci(uci)
    with patch.object(coord_mod.rt, "async_get_clientsession", return_value=_accepting_session()):
        await c.async_takeback()
    assert len(played(c)) == left
    assert c._processed_moves == left
    c._game_id = None


async def test_online_stream_reconnect_keeps_history(rig):
    c = rig
    c._game_id = "abc"
    c._our_color = chess.WHITE
    game = {"type": "gameFull", "white": {"id": "me"}, "black": {"aiLevel": 1}, "state": {"moves": ""}}
    await c._on_game_full(game)
    await c._on_game_state({"status": "started", "moves": "e2e4 e7e5"})
    await c._on_game_full({**game, "state": {"moves": "e2e4 e7e5 g1f3"}})
    assert [m["san"] for m in c._state["move_history_moves"]] == ["e4", "e5", "Nf3"]
    assert c._analysis_board.fen() == c._board.fen()
    c._game_id = None


async def test_two_player_game_appears_in_review(rig, tmp_path):
    c = rig
    c.hass.config.path = lambda *parts: str(tmp_path.joinpath(*parts))
    await c.async_start_two_player_game()
    c.board.human("M 1 e2-e4")
    await until(lambda: played(c) == ["e2e4"])
    await settle()
    await c.async_reset_position()
    (saved,) = c._state["saved_games"]
    assert saved["plies"] == 1 and saved["status"] == "finished"
    assert not c._state["recovery_available"]


async def test_as_is_move_outranks_a_rotated_promotion(rig):
    """White's king move e1-e2 rotates to the promotion e7-e8."""
    c = rig
    await c.async_start_local_game()
    set_position(c, PROMOTION)
    c.board.human("M 1 e1-e2")
    await settle()
    assert played(c) == ["e1e2"] and c.promotion_pending is None


async def test_board_image_faces_the_colour_being_played(rig):
    pytest.importorskip("pytest_homeassistant_custom_component")  # image needs real HA
    from custom_components.phantom_chess.image import PhantomChessBoardImage

    c = rig
    await c.async_start_drill("hold_the_draw")
    image = PhantomChessBoardImage.__new__(PhantomChessBoardImage)
    image.coordinator = c
    assert c.player_color == "white"
    assert image._current_orientation() == chess.BLACK


async def test_refused_dashboard_move_does_not_stop_the_game(rig):
    """Nothing moved, so there is nothing to recover from."""
    c = rig
    await c.async_start_local_game()
    async with c._physical_operation_lock:
        with pytest.raises(RuntimeError, match="still moving"):
            await c.async_execute_dashboard_move("e2e4")
    assert c._local_game_active and not c.paused


async def test_two_player_game_still_ends_when_the_save_fails(rig, tmp_path):
    c = rig
    c.hass.config.path = lambda *parts: str(tmp_path.joinpath(*parts))
    await c.async_start_two_player_game()
    c.board.human("M 1 e2-e4")
    await until(lambda: played(c) == ["e2e4"])
    await settle()
    c._library._store.async_save = AsyncMock(side_effect=OSError("disk full"))
    await c.async_reset_position()
    assert not c._two_player_active and "disk full" in c._state["journal_error"]


async def test_promotion_waits_while_paused(rig):
    c = rig
    await c.async_start_local_game()
    set_position(c, PROMOTION)
    c.board.human("M 1 e7-e8")
    await settle()
    await c.async_set_pause(True)
    with pytest.raises(RuntimeError, match="Resume"):
        await c.async_execute_dashboard_move("e7e8q")
    assert c.promotion_pending == "e7e8" and played(c) == []


async def test_swapping_the_pawn_for_the_new_piece_keeps_the_choice_open(rig):
    """The manual has the player swap the pawn by hand, which may be reported."""
    c = rig
    await c.async_start_local_game()
    set_position(c, PROMOTION)
    c.board.human("M 1 e7-e8")
    await settle()
    c.board.writes.clear()
    c.board.human("M 1 e8-h5")  # the pawn leaves; not a legal move
    await settle()
    assert c.promotion_pending == "e7e8"
    assert c.board.writes_to(const.UUID_GAME) == []
    await c.async_execute_dashboard_move("e7e8q")
    assert played(c)[0] == "e7e8q"
