"""The overlay menu of a Moonlight client streaming from this PC, worked from the controller.

``--host-menu on`` (Windows) connects to the MoreOrLessSoftware fork of Sunshine on its pipe
``\\\\.\\pipe\\Sunshine.RemoteMenu``. The controller's Assistant button then opens the overlay
menu of the client streaming from this PC (Sunshine's most recent stream, when its client takes
this input), and the controller works the menu while it is open: the D-pad or left stick moves,
A picks, B goes back. Assistant again, or B on the menu's main buttons, closes it.

Each side sends one JSON object per line. This side sends ``toggle`` with the controller's state
as Assistant goes down, and ``input`` each time the state changes while the menu is open; the
state is the buttons as Moonlight button flags (XInput's ``wButtons``, the guide bit included)
and the left stick, up positive. Sunshine sends ``state`` lines: whether a stream takes the input
(``available``) and whether its menu is ``open``.

While :attr:`HostMenu.holding`, the game gets a neutral pad (see
:class:`~stadiacast.virtual_gamepad.VirtualGamepads`). That starts at the toggle, without waiting
for Sunshine, so the press that opens the menu doesn't leak into the game first; if the menu
hasn't opened within :data:`TOGGLE_GRACE_S`, the game gets the pad back.

With ``--stream-mute-file``, this side also sends ``stream_mute`` each time it changed that file
(and again on each connect, in case Sunshine missed one): Sunshine then reads its plugins' mute
files again. The receiver keeps a connection for that even without ``--host-menu``; nothing
toggles the menu then.

Sunshine only lets SYSTEM and administrators open the pipe, so the receiver runs elevated, as the
Sunshine plugin runs it. When Sunshine isn't there (or is another build), the receiver tries again
every :data:`RECONNECT_S` and Assistant does nothing meanwhile.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import sys
import time
from collections.abc import Awaitable, Callable
from typing import Any

PIPE_NAME = r"\\.\pipe\Sunshine.RemoteMenu"
#: Seconds between attempts to reach Sunshine.
RECONNECT_S = 2.0
#: Seconds the game's input stays held after a toggle that Sunshine hasn't answered with an open menu.
TOGGLE_GRACE_S = 1.0
#: The longest line Sunshine sends us that we read.
MAX_LINE = 4096

Streams = tuple[asyncio.StreamReader, asyncio.StreamWriter]


async def open_pipe(name: str = PIPE_NAME) -> Streams:
    """Connect to Sunshine's pipe (Windows' proactor event loop only)."""
    loop = asyncio.get_running_loop()
    create = getattr(loop, "create_pipe_connection", None)
    if create is None:
        raise OSError("this event loop can't open named pipes (Windows' proactor loop can)")
    reader = asyncio.StreamReader(limit=MAX_LINE, loop=loop)
    protocol = asyncio.StreamReaderProtocol(reader, loop=loop)
    transport, _ = await create(lambda: protocol, name)
    return reader, asyncio.StreamWriter(transport, protocol, reader, loop)


class HostMenu:
    """The connection to Sunshine, and what the menu is doing.

    ``connect`` opens the streams (the pipe, or a test's socket). ``on_change`` is called on the
    event loop each time :attr:`holding` may have changed.
    """

    def __init__(
        self,
        log: Callable[..., Any],
        *,
        connect: Callable[[], Awaitable[Streams]] = open_pipe,
        on_change: Callable[[], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
        reconnect_s: float = RECONNECT_S,
    ) -> None:
        self.log = log
        self.on_change = on_change
        self._connect = connect
        self._clock = clock
        self._reconnect_s = reconnect_s
        self._writer: asyncio.StreamWriter | None = None
        self._task: asyncio.Task[None] | None = None
        self._grace: asyncio.TimerHandle | None = None
        self._toggled_at: float | None = None
        self._sent: tuple[int, int, int] | None = None
        #: Sunshine has a stream whose client takes the input.
        self.available = False
        #: That stream's menu is open.
        self.open = False
        #: Send ``stream_mute`` on each connect (the receiver owns a mute file).
        self.announce_mute = False

    # ---- lifecycle -------------------------------------------------------------------
    @classmethod
    def supported(cls) -> bool:
        """Only Windows has Sunshine's pipe."""
        return sys.platform == "win32"

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.get_running_loop().create_task(self._run())

    def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None
        if self._grace is not None:
            self._grace.cancel()
            self._grace = None
        self._drop_writer()

    @property
    def connected(self) -> bool:
        return self._writer is not None

    async def _run(self) -> None:
        failed = False  # logged once until it connects again
        while True:
            try:
                reader, writer = await self._connect()
            except OSError as e:
                if not failed:
                    self.log("host_menu_unavailable", error=str(e))
                    failed = True
                await asyncio.sleep(self._reconnect_s)
                continue
            failed = False
            self._writer = writer
            self.log("host_menu_connected")
            if self.announce_mute:
                self.stream_mute_changed()
            try:
                while line := await reader.readline():
                    self._on_line(line)
            except (OSError, ValueError) as e:  # ValueError: a line longer than MAX_LINE
                self.log("host_menu_read_failed", error=str(e))
            self.log("host_menu_disconnected")
            self._drop_writer()
            self._set_state(available=False, open_=False)
            await asyncio.sleep(self._reconnect_s)

    def _drop_writer(self) -> None:
        if self._writer is not None:
            with contextlib.suppress(Exception):
                self._writer.close()
            self._writer = None

    # ---- from Sunshine ---------------------------------------------------------------
    def _on_line(self, raw: bytes) -> None:
        try:
            msg = json.loads(raw)
        except ValueError:
            self.log("host_menu_bad_line", line=raw[:200].decode(errors="replace"))
            return
        if not isinstance(msg, dict) or msg.get("type") != "state":
            return
        self._set_state(available=bool(msg.get("available")), open_=bool(msg.get("open")))

    def _set_state(self, *, available: bool, open_: bool) -> None:
        if (available, open_) == (self.available, self.open):
            return
        if open_ != self.open:
            self.log("host_menu_open" if open_ else "host_menu_closed")
        self.available, self.open = available, open_
        if open_:
            self._toggled_at = None  # it opened: no longer waiting
        if not open_:
            self._sent = None
        self._changed()

    def _changed(self) -> None:
        if self.on_change is not None:
            self.on_change()

    # ---- to Sunshine -----------------------------------------------------------------
    @property
    def holding(self) -> bool:
        """Whether the controller works the menu rather than the game right now."""
        if self.open:
            return True
        return self._toggled_at is not None and self._clock() - self._toggled_at < TOGGLE_GRACE_S

    def toggle(self, buttons: int, lx: int, ly: int) -> bool:
        """Assistant went down: open the menu, or close it. False when no stream takes the input."""
        if self._writer is None or not self.available:
            return False
        self._send({"type": "toggle", "buttons": buttons, "lx": lx, "ly": ly})
        self._sent = (buttons, lx, ly)
        if not self.open:
            # Hold the game's input from now, until the menu opens or the grace runs out
            self._toggled_at = self._clock()
            if self._grace is not None:
                self._grace.cancel()
            self._grace = asyncio.get_running_loop().call_later(TOGGLE_GRACE_S, self._grace_over)
            self._changed()
        return True

    def _grace_over(self) -> None:
        self._grace = None
        if self._toggled_at is not None and not self.open:
            self._toggled_at = None
            self.log("host_menu_no_answer")
            self._changed()

    def input(self, buttons: int, lx: int, ly: int) -> None:
        """The controller's state while :attr:`holding`; only changes go to Sunshine."""
        if self._writer is None or not self.holding or self._sent == (buttons, lx, ly):
            return
        self._send({"type": "input", "buttons": buttons, "lx": lx, "ly": ly})
        self._sent = (buttons, lx, ly)

    def stream_mute_changed(self) -> bool:
        """The mute file changed: Sunshine reads it again. False when not connected (the next
        connect says so, with :attr:`announce_mute`)."""
        if self._writer is None:
            return False
        self._send({"type": "stream_mute"})
        return True

    def _send(self, msg: dict[str, Any]) -> None:
        assert self._writer is not None
        try:
            self._writer.write(json.dumps(msg, separators=(",", ":")).encode() + b"\n")
        except (OSError, RuntimeError) as e:
            self.log("host_menu_write_failed", error=str(e))

    def status(self) -> dict[str, Any]:
        return {"connected": self.connected, "available": self.available, "open": self.open}


__all__ = ["MAX_LINE", "PIPE_NAME", "RECONNECT_S", "TOGGLE_GRACE_S", "HostMenu", "open_pipe"]
