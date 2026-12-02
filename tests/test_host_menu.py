"""Working a Moonlight client's overlay menu through Sunshine's pipe (``--host-menu``)."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from stadiacast import host_menu
from stadiacast.config import Config
from stadiacast.gamepad import Button, GamepadState
from stadiacast.host_menu import HostMenu, open_pipe
from stadiacast.virtual_gamepad import VirtualGamepads
from tests.helpers import no_log


class _FakeSunshine:
    """Sunshine's end of the pipe, on a loopback socket: records lines, sends states."""

    def __init__(self) -> None:
        self.lines: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.writers: list[asyncio.StreamWriter] = []
        self.connections = 0
        self.server: asyncio.Server | None = None
        self.port = 0

    async def start(self) -> None:
        self.server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.connections += 1
        self.writers.append(writer)
        while line := await reader.readline():
            await self.lines.put(json.loads(line))

    def connect(self):
        async def _open():
            return await asyncio.open_connection("127.0.0.1", self.port, limit=host_menu.MAX_LINE)

        return _open

    async def send_state(self, *, available: bool, open_: bool) -> None:
        for writer in self.writers:
            writer.write(json.dumps({"type": "state", "available": available, "open": open_}).encode() + b"\n")
            await writer.drain()

    async def send_raw(self, data: bytes) -> None:
        for writer in self.writers:
            writer.write(data)
            await writer.drain()

    def drop(self) -> None:
        for writer in self.writers:
            writer.close()
        self.writers.clear()

    async def stop(self) -> None:
        self.drop()
        assert self.server is not None
        self.server.close()
        await self.server.wait_closed()

    async def next_line(self) -> dict[str, Any]:
        return await asyncio.wait_for(self.lines.get(), 2)


async def _until(cond, timeout: float = 2.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not cond():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("timed out")
        await asyncio.sleep(0.01)


class _Log:
    def __init__(self) -> None:
        self.events: list[str] = []

    def __call__(self, event: str, **_kwargs: Any) -> None:
        self.events.append(event)


def test_toggle_input_and_state_round_trip() -> None:
    async def run() -> None:
        sunshine = _FakeSunshine()
        await sunshine.start()
        changes: list[bool] = []
        log = _Log()
        menu = HostMenu(log, connect=sunshine.connect(), reconnect_s=0.01)
        menu.on_change = lambda: changes.append(menu.holding)
        menu.start()
        await _until(lambda: menu.connected and sunshine.writers)

        # Nothing takes the input yet: Assistant does nothing
        assert not menu.toggle(0, 0, 0)
        assert not menu.holding

        await sunshine.send_state(available=True, open_=False)
        await _until(lambda: menu.available)
        assert menu.toggle(0x1000, 1, -2)
        assert await sunshine.next_line() == {"type": "toggle", "buttons": 0x1000, "lx": 1, "ly": -2}
        assert menu.holding  # held from the toggle, before Sunshine answers

        await sunshine.send_state(available=True, open_=True)
        await _until(lambda: menu.open)

        # Only changes go
        menu.input(0x1000, 1, -2)
        menu.input(0, 1, -2)
        menu.input(0, 1, -2)
        menu.input(0x0001, 0, 0)
        assert await sunshine.next_line() == {"type": "input", "buttons": 0, "lx": 1, "ly": -2}
        assert await sunshine.next_line() == {"type": "input", "buttons": 1, "lx": 0, "ly": 0}

        # Toggling again while open doesn't start a new grace
        assert menu.toggle(0, 0, 0)
        assert (await sunshine.next_line())["type"] == "toggle"

        await sunshine.send_state(available=True, open_=False)
        await _until(lambda: not menu.open)
        assert not menu.holding
        menu.input(5, 0, 0)  # not holding: nothing goes
        assert changes == [False, True, True, False]  # available, toggled, opened (or toggled again), closed
        assert menu.status() == {"connected": True, "available": True, "open": False}
        assert "host_menu_open" in log.events and "host_menu_closed" in log.events

        # Lines that aren't states are ignored, and a bad one is logged
        await sunshine.send_raw(b'{"type":"other"}\n[1]\nnot json\n')
        await _until(lambda: "host_menu_bad_line" in log.events)
        assert sunshine.lines.empty()

        menu.close()
        assert not menu.connected
        await sunshine.stop()

    asyncio.run(run())


def test_grace_runs_out_when_the_menu_never_opens(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(host_menu, "TOGGLE_GRACE_S", 0.05)

    async def run() -> None:
        sunshine = _FakeSunshine()
        await sunshine.start()
        log = _Log()
        changes: list[bool] = []
        menu = HostMenu(log, connect=sunshine.connect(), reconnect_s=0.01)
        menu.on_change = lambda: changes.append(menu.holding)
        menu.start()
        await _until(lambda: sunshine.writers)
        await sunshine.send_state(available=True, open_=False)
        await _until(lambda: menu.available)

        assert menu.toggle(0, 0, 0)
        assert menu.toggle(0, 0, 0)  # a second press restarts the grace
        assert menu.holding
        await _until(lambda: not menu.holding)
        await _until(lambda: "host_menu_no_answer" in log.events)
        assert changes == [False, True, True, False]  # available, toggled, opened (or toggled again), closed

        menu.close()
        await sunshine.stop()

    asyncio.run(run())


def test_reconnects_and_forgets_the_state_when_sunshine_goes() -> None:
    async def run() -> None:
        sunshine = _FakeSunshine()
        await sunshine.start()
        log = _Log()
        menu = HostMenu(log, connect=sunshine.connect(), reconnect_s=0.01)
        menu.start()
        await _until(lambda: sunshine.writers)
        await sunshine.send_state(available=True, open_=True)
        await _until(lambda: menu.open)

        sunshine.drop()
        await _until(lambda: not menu.open and not menu.available)
        assert "host_menu_disconnected" in log.events
        await _until(lambda: sunshine.connections == 2)
        await _until(lambda: menu.connected)

        menu.close()
        await sunshine.stop()

    asyncio.run(run())


def test_unreachable_sunshine_is_logged_once() -> None:
    async def run() -> None:
        attempts = 0

        async def refuse():
            nonlocal attempts
            attempts += 1
            raise OSError("no pipe")

        log = _Log()
        menu = HostMenu(log, connect=refuse, reconnect_s=0.01)
        menu.start()
        menu.start()  # starting twice runs one loop
        await _until(lambda: attempts >= 3)
        assert log.events.count("host_menu_unavailable") == 1
        assert not menu.toggle(0, 0, 0)
        menu.close()
        menu.close()

    asyncio.run(run())


def test_a_line_too_long_drops_the_connection() -> None:
    async def run() -> None:
        sunshine = _FakeSunshine()
        await sunshine.start()
        log = _Log()
        menu = HostMenu(log, connect=sunshine.connect(), reconnect_s=0.01)
        menu.start()
        await _until(lambda: sunshine.writers)
        await sunshine.send_raw(b"x" * (host_menu.MAX_LINE + 10) + b"\n")
        await _until(lambda: "host_menu_read_failed" in log.events)
        menu.close()
        await sunshine.stop()

    asyncio.run(run())


def test_open_pipe_needs_a_loop_that_opens_pipes() -> None:
    async def run() -> None:
        loop = asyncio.get_running_loop()
        if hasattr(loop, "create_pipe_connection"):
            # Windows: no Sunshine pipe by this name
            with pytest.raises(OSError):
                await open_pipe(r"\\.\pipe\stadiacast-test-no-such-pipe")

            # And one that's there
            name = r"\\.\pipe\stadiacast-test-host-menu"
            servers = await loop.start_serving_pipe(asyncio.Protocol, name)  # type: ignore[attr-defined]
            reader, writer = await open_pipe(name)
            assert isinstance(reader, asyncio.StreamReader)
            writer.close()
            for server in servers:
                server.close()
        else:
            with pytest.raises(OSError, match="named pipes"):
                await open_pipe()

    asyncio.run(run())


# ---- the controller working the menu (VirtualGamepads) ---------------------------------
class _FakeMenu:
    """What VirtualGamepads drives, in place of the connection."""

    def __init__(self, *, available: bool = True) -> None:
        self.available = available
        self.holding = False
        self.toggles: list[tuple[int, int, int]] = []
        self.inputs: list[tuple[int, int, int]] = []
        self.on_change = None

    def toggle(self, buttons: int, lx: int, ly: int) -> bool:
        if not self.available:
            return False
        self.toggles.append((buttons, lx, ly))
        return True

    def input(self, buttons: int, lx: int, ly: int) -> None:
        self.inputs.append((buttons, lx, ly))

    def set_holding(self, holding: bool) -> None:
        self.holding = holding
        self.on_change()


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


def _pads(menu: _FakeMenu) -> VirtualGamepads:
    cfg = Config(cert="", key="", gamepad_deadzone=False)
    pads = VirtualGamepads(cfg, no_log, None, _Pad)  # type: ignore[arg-type]
    pads.attach_menu(menu)  # type: ignore[arg-type]
    return pads


def _report(label: str, state: GamepadState) -> dict[str, Any]:
    ev = state.as_event(None)
    ev["controller"] = label
    return ev


def test_assistant_toggles_and_the_game_gets_a_neutral_pad() -> None:
    async def run() -> None:
        menu = _FakeMenu()
        pads = _pads(menu)
        pads.on_event(_report("a", GamepadState(lx=500)))
        await _until(lambda: "a" in pads._pads)
        pad = pads._pads["a"]
        assert pad.applied[-1]["sThumbLX"] == 500

        # Assistant goes down: the toggle carries the state (Moonlight flags: Stadia's guide is 0x400)
        menu.holding = True
        pads.on_event(_report("a", GamepadState(buttons=int(Button.ASSISTANT | Button.STADIA), lx=500, ly=-7)))
        assert menu.toggles == [(0x400, 500, -7)]
        assert pad.applied[-1]["wButtons"] == 0 and pad.applied[-1]["sThumbLX"] == 0

        # Held Assistant is no new press; other changes are menu input, not game input
        pads.on_event(_report("a", GamepadState(buttons=int(Button.ASSISTANT | Button.A))))
        assert len(menu.toggles) == 1
        assert menu.inputs == [(0x1000, 0, 0)]
        assert pad.applied[-1]["wButtons"] == 0

        # The menu closes with A still held: the stick comes back, A stays up until let go
        pads.on_event(_report("a", GamepadState(buttons=int(Button.A), lx=900)))
        menu.set_holding(False)
        assert pad.applied[-1]["wButtons"] == 0 and pad.applied[-1]["sThumbLX"] == 900
        pads.on_event(_report("a", GamepadState(buttons=int(Button.A | Button.B), lx=900)))
        assert pad.applied[-1]["wButtons"] == 0x2000  # B, not A
        pads.on_event(_report("a", GamepadState()))
        pads.on_event(_report("a", GamepadState(buttons=int(Button.A))))
        assert pad.applied[-1]["wButtons"] == 0x1000

    asyncio.run(run())


def test_a_menu_opened_on_the_client_takes_every_pad() -> None:
    async def run() -> None:
        menu = _FakeMenu()
        pads = _pads(menu)
        pads.on_event(_report("a", GamepadState(lx=1)))
        pads.on_event(_report("b", GamepadState(lx=2)))
        await _until(lambda: len(pads._pads) == 2)

        menu.set_holding(True)
        for label in ("a", "b"):
            assert pads._pads[label].applied[-1]["sThumbLX"] == 0

        # The first controller to move works it; the other's input doesn't go
        pads.on_event(_report("b", GamepadState(buttons=int(Button.DPAD_DOWN))))
        pads.on_event(_report("a", GamepadState(buttons=int(Button.DPAD_UP))))
        assert menu.inputs == [(0x0002, 0, 0)]

        menu.set_holding(True)  # no change for pads already held
        menu.set_holding(False)
        assert pads._pads["a"].applied[-1]["wButtons"] == 0
        assert pads._pads["b"].applied[-1]["wButtons"] == 0

        # Released controllers forget the menu
        pads.release("a")
        pads.release("b")
        assert pads._menu_owner is None

    asyncio.run(run())


def test_assistant_does_nothing_without_a_stream_that_takes_it() -> None:
    async def run() -> None:
        menu = _FakeMenu(available=False)
        pads = _pads(menu)
        pads.on_event(_report("a", GamepadState(buttons=int(Button.ASSISTANT), lx=3)))
        await _until(lambda: "a" in pads._pads)
        assert menu.toggles == []
        assert pads._pads["a"].applied[-1]["sThumbLX"] == 3

    asyncio.run(run())


def test_receiver_attaches_the_menu_only_where_supported(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.helpers import make_receiver

    started: list[HostMenu] = []
    monkeypatch.setattr(HostMenu, "start", lambda self: started.append(self))

    async def run(supported: bool) -> Any:
        monkeypatch.setattr(HostMenu, "supported", classmethod(lambda _cls: supported))
        rx = make_receiver(tmp_path, gamepad="off", host_menu=True)
        rx.gamepads = VirtualGamepads(rx.cfg, rx.log, rx, _Pad)
        await rx.start()
        menu = rx.gamepads.menu
        status = rx.status()["host_menu"]
        await rx.stop()
        return menu, status

    menu, status = asyncio.run(run(True))
    assert menu is not None and started == [menu]
    assert status == {"connected": False, "available": False, "open": False}
    menu, status = asyncio.run(run(False))
    assert menu is None and status is None


def test_stream_mute_is_said_on_change_and_on_each_connect() -> None:
    """A receiver that owns a mute file tells Sunshine each change, and again on every connect
    in case Sunshine missed one (it restarted, or the change came while disconnected)."""

    async def run() -> None:
        sunshine = _FakeSunshine()
        await sunshine.start()
        menu = HostMenu(_Log(), connect=sunshine.connect(), reconnect_s=0.01)
        assert not menu.stream_mute_changed()  # not connected: nothing to say it on
        menu.announce_mute = True
        menu.start()
        assert await sunshine.next_line() == {"type": "stream_mute"}
        assert menu.stream_mute_changed()
        assert await sunshine.next_line() == {"type": "stream_mute"}
        sunshine.drop()
        await _until(lambda: sunshine.connections == 2)
        assert await sunshine.next_line() == {"type": "stream_mute"}
        menu.close()
        await sunshine.stop()

    asyncio.run(run())


def test_supported_only_on_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(host_menu.sys, "platform", "win32")
    assert HostMenu.supported()
    monkeypatch.setattr(host_menu.sys, "platform", "linux")
    assert not HostMenu.supported()


def test_a_failed_write_is_logged() -> None:
    class _BrokenWriter:
        def write(self, _data: bytes) -> None:
            raise OSError("pipe broken")

        def close(self) -> None:
            pass

    async def run() -> None:
        log = _Log()
        menu = HostMenu(log)
        menu._writer = _BrokenWriter()  # type: ignore[assignment]
        menu.available = True
        assert menu.toggle(0, 0, 0)
        assert "host_menu_write_failed" in log.events
        menu.close()

    asyncio.run(run())


def test_a_pad_still_being_created_as_the_menu_closes() -> None:
    async def run() -> None:
        menu = _FakeMenu()
        pads = _pads(menu)
        menu.holding = True
        pads.on_event(_report("c", GamepadState(buttons=int(Button.A))))  # its pad isn't there yet
        menu.set_holding(False)
        await _until(lambda: "c" in pads._pads)
        assert pads._pads["c"].applied[-1]["wButtons"] == 0  # created neutral, from the held report

        pads.menu = None
        pads._menu_changed()  # no menu: nothing to do

    asyncio.run(run())


def test_closing_with_assistant_still_held_doesnt_reopen() -> None:
    """Seen live: the menu closed on the second press, then the press still held reopened it."""

    async def run() -> None:
        menu = _FakeMenu()
        pads = _pads(menu)
        pads.on_event(_report("a", GamepadState()))
        await _until(lambda: "a" in pads._pads)

        menu.holding = True
        pads.on_event(_report("a", GamepadState(buttons=int(Button.ASSISTANT))))
        pads.on_event(_report("a", GamepadState()))
        pads.on_event(_report("a", GamepadState(buttons=int(Button.ASSISTANT))))  # to close it
        assert len(menu.toggles) == 2

        menu.set_holding(False)  # it closed while Assistant is still down
        pads.on_event(_report("a", GamepadState(buttons=int(Button.ASSISTANT), lx=5)))
        assert len(menu.toggles) == 2

        pads.on_event(_report("a", GamepadState()))
        pads.on_event(_report("a", GamepadState(buttons=int(Button.ASSISTANT))))
        assert len(menu.toggles) == 3

    asyncio.run(run())
