"""Game focus (``--focus-game``): the controller's 8 ms reports on the game session, decoded once each,
and merged with the display link's so one source drives each pad."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from stadiacast import virtual_gamepad
from stadiacast.config import Config
from stadiacast.gamepad import Button, GamepadState
from stadiacast.input_protocol import InputDecoder
from stadiacast.protos import Protos
from stadiacast.virtual_gamepad import VirtualGamepads
from tests.helpers import connect_firmware_flow, make_receiver, no_log, single, wait_for


# ---- the request ----------------------------------------------------------------------
def _game_flow(tmp_path, focus_game: bool, code: int = 0) -> tuple[list[int], dict[str, Any], dict[str, int]]:
    async def run():
        rx = make_receiver(
            tmp_path,
            display_rpc_delay=0.05,
            display_rpc_interval=0.1,
            start_game="auto",
            start_game_delay=0.05,
            focus_game=focus_game,
        )
        await rx.start()
        fc = await connect_firmware_flow(rx, game_mode=True, game_framing="raw")
        fc.focus_game_code = code
        try:
            await asyncio.wait_for(fc.display_ready.wait(), 5)
            await fc.keepalive()
            await wait_for(lambda: single(rx).session["game"]["state"] == "game-started", 8)
            if focus_game:
                await wait_for(lambda: single(rx).session["game"]["focus_game_result"] is not None, 5)
            else:
                await asyncio.sleep(0.2)
            return list(fc.focus_game_requests), dict(single(rx).session["game"]), dict(rx.log.counts)
        finally:
            fc.close()
            await rx.stop()

    return asyncio.run(run())


def test_focus_game_follows_a_started_game(tmp_path) -> None:
    requests, game, counts = _game_flow(tmp_path, focus_game=True)
    assert len(requests) == 1
    assert game["focus_game_sent"] == 1
    assert game["focus_game_result"] == {"code": 0, "error_message": None}
    assert counts.get("game_focus_requested") == 1
    assert counts.get("game_focus_failed", 0) == 0


def test_a_refused_focus_game_is_logged(tmp_path) -> None:
    requests, game, counts = _game_flow(tmp_path, focus_game=True, code=12)
    assert len(requests) == 1
    assert game["focus_game_result"]["code"] == 12
    assert counts.get("game_focus_failed") == 1


def test_focus_game_off_sends_none(tmp_path) -> None:
    requests, game, counts = _game_flow(tmp_path, focus_game=False)
    assert requests == []
    assert game["focus_game_sent"] == 0
    assert counts.get("game_focus_requested", 0) == 0


def test_cli_focus_game_defaults_on() -> None:
    from stadiacast.cli import parse_args

    assert parse_args([]).focus_game
    assert not parse_args(["--focus-game", "off"]).focus_game


# ---- decoding the reports -------------------------------------------------------------
def _series(p: Protos, session: str, base_us: int, reports: list[dict[str, int]], seq: int = 1) -> bytes:
    """One InputMessageSeries: reports as {rel, buttons, and any axis fields to set}."""
    s = p.InputMessageSeries()
    s.session_id, s.sequence_number, s.base_timestamp_us = session, seq, base_us
    for r in reports:
        m = s.messages.add()
        m.relative_time_us = r["rel"]
        g = m.gamepad_message_v2
        g.id = 0
        if "buttons" in r:  # left out, as the controller does when they haven't changed
            g.buttons = r["buttons"]
        for field in ("axis_left_x", "axis_left_y", "axis_right_x", "axis_right_y", "trigger_left", "trigger_right"):
            if field in r:
                setattr(g, field, r[field])
    msg = p.InputProtocolMessage()
    msg.input_message_series.CopyFrom(s)
    return msg.SerializeToString()


def test_repeated_history_is_decoded_once() -> None:
    p = Protos()
    events: list[dict[str, Any]] = []
    dec = InputDecoder(p, on_event=events.append)

    first = dec.decode(_series(p, "s1", 1000, [{"rel": 0, "buttons": 1}, {"rel": 8000, "buttons": 0}]))
    assert len(first["events"]) == 2
    # The next series repeats the last report before its new one
    again = dec.decode(_series(p, "s1", 1000, [{"rel": 8000, "buttons": 0}, {"rel": 16000, "buttons": 2}], seq=2))
    assert [ev["buttons"] for ev in again["events"]] == ["0x00000002"]
    # And one wholly old changes nothing
    assert dec.decode(_series(p, "s1", 1000, [{"rel": 0, "buttons": 1}], seq=3))["events"] == []
    assert dec.stats["replayed"] == 2
    assert [ev["buttons"] for ev in events] == ["0x00000001", "0x00000000", "0x00000002"]

    # A new series session (the controller restarted its stream) starts over
    restarted = dec.decode(_series(p, "s2", 10, [{"rel": 0, "buttons": 4}]))
    assert [ev["buttons"] for ev in restarted["events"]] == ["0x00000004"]


def test_an_axis_left_out_keeps_its_value() -> None:
    p = Protos()
    dec = InputDecoder(p)
    first = dec.decode(_series(p, "s", 0, [{"rel": 0, "axis_left_x": 5000, "axis_left_y": -7000, "trigger_left": 30}]))
    ev = first["events"][0]
    assert ev["axes"]["lx"] == 5000
    assert ev["axes_omitted"] == ["rx", "ry", "rt"]

    # Only the right stick sent: the left stick and trigger stay where they were
    ev = dec.decode(_series(p, "s", 0, [{"rel": 8000, "axis_right_x": 100}]))["events"][0]
    assert ev["axes"] == {"lx": 5000, "ly": -7000, "rx": 100, "ry": 0, "lt": 30, "rt": 0}
    assert ev["axes_changed"] == ["rx"]

    # A zero that is sent is a zero
    ev = dec.decode(_series(p, "s", 0, [{"rel": 16000, "axis_left_x": 0, "axis_left_y": 0}]))["events"][0]
    assert (ev["axes"]["lx"], ev["axes"]["ly"]) == (0, 0)


def test_buttons_left_out_stay_held() -> None:
    """Seen live: a report that only moves a stick leaves ``buttons`` out; a release sends 0."""
    p = Protos()
    dec = InputDecoder(p)
    press = dec.decode(_series(p, "s", 0, [{"rel": 0, "buttons": 0x1000}]))["events"][0]
    assert press["pressed"] == [12] and "buttons_omitted" not in press

    moved = dec.decode(_series(p, "s", 0, [{"rel": 8000, "axis_left_x": 9000}]))["events"][0]
    assert moved["buttons"] == "0x00001000" and moved["buttons_omitted"]
    assert moved["released"] == []

    release = dec.decode(_series(p, "s", 0, [{"rel": 16000, "buttons": 0}]))["events"][0]
    assert release["released"] == [12]
    assert release["axes"]["lx"] == 9000


def test_a_full_report_has_no_omitted_axes() -> None:
    p = Protos()
    dec = InputDecoder(p)
    full = {
        "rel": 0,
        **dict.fromkeys(
            ("axis_left_x", "axis_left_y", "axis_right_x", "axis_right_y", "trigger_left", "trigger_right"), 1
        ),
    }
    assert "axes_omitted" not in dec.decode(_series(p, "s", 0, [full]))["events"][0]


# ---- one source per pad ---------------------------------------------------------------
class _Pad:
    def __init__(self, _label: str) -> None:
        self.slot = 0
        self.applied: list[dict[str, int]] = []

    def apply(self, xinput: dict[str, int]) -> None:
        self.applied.append(xinput)

    def reset(self) -> None:
        pass

    def on_rumble(self, callback) -> None:
        pass

    def close(self) -> None:
        pass


class _Controller:
    """What VirtualGamepads reads of a controller: its game session's state."""

    def __init__(self) -> None:
        self.game = type("Game", (), {"state": {"state": "game-started"}})()


class _Receiver:
    def __init__(self) -> None:
        self.controllers = {"a": _Controller()}


def _report(state: GamepadState, via: str | None) -> dict[str, Any]:
    ev = state.as_event(None)
    ev["controller"] = "a"
    if via:
        ev["via"] = via
    return ev


def _pads(log=no_log) -> tuple[VirtualGamepads, _Receiver]:
    rx = _Receiver()
    pads = VirtualGamepads(Config(cert="", key="", gamepad_deadzone=False), log, rx, _Pad)  # type: ignore[arg-type]
    return pads, rx


def test_game_session_reports_drive_the_pad() -> None:
    async def run() -> None:
        pads, rx = _pads()
        pads.on_event(_report(GamepadState(lx=1000), "game"))
        await wait_for(lambda: "a" in pads._pads)
        pad = pads._pads["a"]
        assert pad.applied[-1]["sThumbLX"] == 1000

        # The display link's report, behind the game session's, doesn't move the pad back
        n = len(pad.applied)
        pads.on_event(_report(GamepadState(lx=200), None))
        assert len(pad.applied) == n

        # But it adds the buttons the game session may not carry
        pads.on_event(_report(GamepadState(buttons=int(Button.STADIA | Button.A), lx=200), None))
        assert pad.applied[-1]["wButtons"] == 0x0400  # guide; A comes from the game session
        assert pad.applied[-1]["sThumbLX"] == 1000
        pads.on_event(_report(GamepadState(buttons=int(Button.A), lx=1500), "game"))
        assert pad.applied[-1]["wButtons"] == 0x1000 | 0x0400
        assert pad.applied[-1]["sThumbLX"] == 1500

        # Its release goes through the same way
        pads.on_event(_report(GamepadState(lx=1500), None))
        assert pad.applied[-1]["wButtons"] == 0x1000

        # Once the game session ends, the display link drives the pad again
        rx.controllers["a"].game.state["state"] = "game-closed"
        pads.on_event(_report(GamepadState(lx=-300), None))
        assert pad.applied[-1]["sThumbLX"] == -300 and pad.applied[-1]["wButtons"] == 0
        assert "a" not in pads._game_state

        pads.release("a")

    asyncio.run(run())


def test_a_button_held_still_survives_the_display_link() -> None:
    """The game session only reports changes: a button held still for a long time stays held when
    the display link then reports Capture (with everything else released)."""

    async def run() -> None:
        pads, _rx = _pads()
        pads.on_event(_report(GamepadState(buttons=int(Button.R1)), "game"))
        await wait_for(lambda: "a" in pads._pads)
        pad = pads._pads["a"]
        await asyncio.sleep(0.05)  # no game-session report meanwhile: nothing changed
        pads.on_event(_report(GamepadState(buttons=int(Button.CAPTURE)), None))
        assert pad.applied[-1]["wButtons"] & 0x0200  # R1 still held
        pads.on_event(_report(GamepadState(), None))
        assert pad.applied[-1]["wButtons"] == 0x0200

    asyncio.run(run())


def test_a_released_controller_starts_over_on_the_display_link() -> None:
    async def run() -> None:
        pads, _rx = _pads()
        pads.on_event(_report(GamepadState(buttons=int(Button.A)), "game"))
        await wait_for(lambda: "a" in pads._pads)
        pads.release("a")
        assert "a" not in pads._game_state
        pads.on_event(_report(GamepadState(buttons=int(Button.B)), None))
        assert pads._pads["a"].applied[-1]["wButtons"] == 0x2000

    asyncio.run(run())


def test_driver_overruns_are_logged_as_they_grow() -> None:
    logged: list[dict[str, Any]] = []

    def log(event: str, **fields: Any) -> None:
        if event == "gamepad_input_overruns":
            logged.append(fields)

    class _CountingPad(_Pad):
        overruns = 0

    async def run() -> None:
        pads, _rx = _pads(log)
        pads._factory = _CountingPad
        pads.on_event(_report(GamepadState(), "game"))
        await wait_for(lambda: "a" in pads._pads)
        pad = pads._pads["a"]
        pads.on_event(_report(GamepadState(buttons=int(Button.A)), "game"))
        assert logged == []
        pad.overruns = 3
        pads.on_event(_report(GamepadState(), "game"))
        pads.on_event(_report(GamepadState(buttons=int(Button.A)), "game"))
        assert logged == [{"controller": "a", "total": 3}]
        assert pads.status()["a"]["overruns"] == 3

    asyncio.run(run())


def test_assistant_from_the_display_link_still_toggles_the_menu() -> None:
    class _Menu:
        holding = False
        on_change = None

        def __init__(self) -> None:
            self.toggles = 0

        def toggle(self, *_args: int) -> bool:
            self.toggles += 1
            return True

        def input(self, *_args: int) -> None:
            pass

    async def run() -> None:
        pads, _rx = _pads()
        menu = _Menu()
        pads.attach_menu(menu)  # type: ignore[arg-type]
        pads.on_event(_report(GamepadState(), "game"))
        pads.on_event(_report(GamepadState(buttons=int(Button.ASSISTANT)), None))
        assert menu.toggles == 1
        pads.on_event(_report(GamepadState(), "game"))  # still held, per the display link
        assert menu.toggles == 1

    asyncio.run(run())


def test_display_link_buttons_are_the_ones_the_game_session_may_lack() -> None:
    assert int(Button.STADIA | Button.ASSISTANT | Button.CAPTURE) == virtual_gamepad.DISPLAY_LINK_BUTTONS


@pytest.mark.parametrize("via", ["game", None])
def test_a_first_report_from_either_source_reaches_the_pad(via: str | None) -> None:
    async def run() -> None:
        pads, _rx = _pads()
        pads.on_event(_report(GamepadState(buttons=int(Button.B)), via))
        await wait_for(lambda: "a" in pads._pads)
        assert pads._pads["a"].applied[-1]["wButtons"] == 0x2000

    asyncio.run(run())


def test_a_release_that_arrives_after_a_later_tick_still_counts() -> None:
    """Seen live: with RB held, A's release came in its own report, timestamped before the tick
    report that had just arrived. Dropping it as a repeat left A held."""
    p = Protos()
    dec = InputDecoder(p)
    dec.decode(_series(p, "s", 0, [{"rel": 0, "buttons": 0x1200, "axis_left_x": 100}]))
    tick = dec.decode(_series(p, "s", 0, [{"rel": 8000, "axis_left_x": 900}], seq=2))["events"][0]
    assert tick["buttons"] == "0x00001200"

    late = dec.decode(_series(p, "s", 0, [{"rel": 6000, "buttons": 0x200, "axis_left_x": 500}], seq=2))["events"][0]
    assert late["out_of_order"] and late["released"] == [12]
    assert late["axes"]["lx"] == 900  # the newer tick's stick stays
    assert dec.stats["out_of_order"] == 1

    after = dec.decode(_series(p, "s", 0, [{"rel": 16000, "axis_left_x": 950}], seq=3))["events"][0]
    assert after["buttons"] == "0x00000200" and "out_of_order" not in after

    # The same late report again is a repeat
    repeat = [{"rel": 6000, "buttons": 0x200, "axis_left_x": 500}]
    assert dec.decode(_series(p, "s", 0, repeat, seq=4))["events"] == []


def test_a_release_with_the_ticks_time_still_counts() -> None:
    """Seen live: A's release came in its own report with the same time as the tick report just
    before it. Only a report with the same time and content is a repeat."""
    p = Protos()
    dec = InputDecoder(p)
    dec.decode(_series(p, "s", 0, [{"rel": 0, "buttons": 0x1200}]))
    dec.decode(_series(p, "s", 0, [{"rel": 8000, "axis_left_x": 900}], seq=2))

    release = dec.decode(_series(p, "s", 0, [{"rel": 8000, "buttons": 0x200}], seq=3))
    ev = release["events"][0]
    assert ev["same_time"] and ev["released"] == [12]
    assert release["repeats"] == 0
    assert dec.stats["same_time"] == 1

    # Its exact repeat is dropped, and counted on the message
    again = dec.decode(_series(p, "s", 0, [{"rel": 8000, "buttons": 0x200}], seq=4))
    assert again["events"] == [] and again["repeats"] == 1


# ---- what reaches the log ---------------------------------------------------------------
def test_only_reports_that_change_a_button_are_logged(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    """At 125 Hz, logging every report would write hundreds of megabytes an hour: the game session's
    reports that only move a stick stay off disk, and game_input_stats sums them up."""
    from stadiacast import game_session

    monkeypatch.setattr(game_session, "STATS_INTERVAL_S", 0.0)

    async def run() -> dict[str, int]:
        rx = make_receiver(
            tmp_path, display_rpc_delay=0.05, display_rpc_interval=0.1, start_game="auto", start_game_delay=0.05
        )
        await rx.start()
        fc = await connect_firmware_flow(rx, game_mode=True, game_framing="raw")
        try:
            await asyncio.wait_for(fc.display_ready.wait(), 5)
            await fc.keepalive()
            await wait_for(lambda: single(rx).session["game"]["state"] == "game-started", 8)
            before = dict(rx.log.counts)
            for kw in (
                {"buttons": 1 << 12},
                {"buttons": 1 << 12, "lx": 900},
                {"buttons": 1 << 12, "lx": 1800},
                {},
                {"lx": 5},
            ):
                await asyncio.sleep(0.002)  # each report gets its own time
                seq = fc.send_game_input(**kw)
                assert await fc.wait_game_ack(5) == seq
            after = dict(rx.log.counts)
            return {k: after.get(k, 0) - before.get(k, 0) for k in ("input", "game_input", "game_input_stats")}
        finally:
            fc.close()
            await rx.stop()

    delta = asyncio.run(run())
    assert delta["input"] == 2  # A down, A up; the stick-only reports aren't logged
    assert delta["game_input"] <= game_session.LOGGED_INPUT_MESSAGES
    assert delta["game_input_stats"] >= 1


def test_axis_only_game_reports_are_the_ones_left_out() -> None:
    from stadiacast.controller import is_axis_only_game_report

    assert is_axis_only_game_report({"via": "game", "type": "gamepad", "pressed": [], "released": []})
    assert not is_axis_only_game_report({"via": "game", "type": "gamepad", "pressed": [12], "released": []})
    assert not is_axis_only_game_report({"via": "game", "type": "gamepad", "pressed": [], "released": [12]})
    assert not is_axis_only_game_report({"type": "rpc_input", "pressed": [], "released": []})
    assert not is_axis_only_game_report({"via": "game", "type": "keyboard_message_v2"})


def test_input_stats_sum_up_a_window(monkeypatch: pytest.MonkeyPatch) -> None:
    from stadiacast import game_session

    logged: list[dict[str, Any]] = []

    class _Session:
        _input_stats = game_session.GameSession._input_stats

        def __init__(self) -> None:
            self.state = {"input_messages": 0}
            self.input = InputDecoder(Protos())
            self._stats_at = None
            self._stats_last: dict[str, int] = {}

        def log(self, event: str, **fields: Any) -> None:
            logged.append({"event": event, **fields})

    s = _Session()
    clock = [1000.0]
    monkeypatch.setattr(game_session.time, "monotonic", lambda: clock[0])
    s._input_stats()  # the first input starts the window
    s.state["input_messages"] = 250
    s.input.stats.update(gamepad=250, replayed=2000, same_time=3)
    clock[0] += 10
    s._input_stats()  # not yet
    assert logged == []
    clock[0] += game_session.STATS_INTERVAL_S
    s._input_stats()
    rec = logged[-1]
    assert rec["event"] == "game_input_stats" and rec["reports"] == 250 and rec["repeats"] == 2000
    assert rec["reports_per_s"] == round(250 / (10 + game_session.STATS_INTERVAL_S), 1)
    s._input_stats(final=True)  # nothing new since: nothing logged
    assert len(logged) == 1
