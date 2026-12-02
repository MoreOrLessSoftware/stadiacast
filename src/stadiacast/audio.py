"""Audio to the controller's headset jack: Opus in SRTP on the media 5-tuple.

The jack is fed by a normal RTP stream sent on the ICE pair the handshake selected, protected
with the keys the DTLS handshake exported (``EXTRACTOR-dtls_srtp`` -> ``endpoint.srtp_out``)::

    RTP(Opus, PT 111) -> srtp_out.protect_rtp() -> UDP to remote.selected

Two things have to be true before a single frame is audible, and neither is in the SDP:

* **The firmware has to be told to open the path.** ``SetAudioMode(mode=2, f3=True)``
  (``DisplayToController`` #16) selects the WebRTC Opus route; without it the pad accepts the
  packets and plays nothing. ``mode=3`` is rejected as ``Unsupported audio mode: UDP_PCM``.
* **The media must not go through the 0x66 sub-channel.** That tunnel carries input reports
  and RPCs, and stuffing audio into it is silently dropped on real hardware (measured).

Three things the obvious implementation gets wrong, and this module does not:

1. **Its own SSRC and sequence numbers.** The display link also sends input ACKs, and those
   use ``endpoint.local_ssrc`` / ``endpoint.tx_seq``. Sharing them makes the controller see
   one stream whose sequence jumps backwards, which it treats as loss.
2. **Timestamps from the slot index, not from the encoder.** ffmpeg starts at a random
   timestamp and its output pace is not a 20 ms grid. ``slot * 960`` keeps the timeline the
   controller expects: a slot with no frame leaves a hole, and the controller conceals it
   instead of shifting everything after it (which is what crackles).
3. **Pacing in the sender.** ffmpeg hands frames over in bursts, while the controller's
   jitter buffer wants one every 20 ms. ``_pace`` does that on a 4 ms poll: Windows' default
   timer resolution is 15.6 ms, so a bare ``sleep(0.02)`` degenerates into 20/31 ms.

The frames come from ffmpeg, and a :class:`Source` is its input. A test tone or a file ffmpeg
reads by itself. What the computer plays (``system``) or one capture device (``device:NAME``) is
captured in this process (:mod:`stadiacast.capture`: PortAudio, or the WASAPI loopback on
Windows), and the sender writes the PCM blocks to ffmpeg's stdin. On Windows it first scales them
by the system volume, which the loopback does not apply. Reading a block, scaling it and measuring
its level happen in one worker thread, so no per-sample arithmetic runs on the event loop that
paces every controller's packets. A caller that already has an encoder passes ``None`` to
:meth:`AudioSender.start` and hands frames to :meth:`AudioSender.enqueue` itself. Encoding with
ffmpeg is the convenient default because its RTP muxer gives frame boundaries for free and the
local UDP hop costs under a millisecond.
"""

from __future__ import annotations

import array
import asyncio
import collections
import contextlib
import shutil
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from stadiacast import capture
from stadiacast.errors import SetupError
from stadiacast.rtc.rtp import build_rtp, parse_rtp

#: Samples per Opus frame at 48 kHz: one 20 ms frame. RTP timestamps step by this.
SAMPLES_PER_FRAME = 960

#: Frame duration in seconds: the controller's jitter buffer is scheduled on this grid.
FRAME_INTERVAL = 0.020

#: Pacer poll interval. Four milliseconds keeps the send times on the grid despite the
#: 15.6 ms timer granularity Windows gives to ``sleep`` by default.
POLL_INTERVAL = 0.004

#: Frames the queue may hold before the oldest are dropped. Six frames = 120 ms of slack.
QUEUE_TARGET = 6

#: Notes a stream keeps: the latest ones, since a failing ffmpeg adds one per restart.
NOTES_KEPT = 6
#: Slots in a row without a frame reaching the controller (none queued, or the send failed) after
#: which a sender no longer counts as delivering: 1 s, so a quick ffmpeg restart does not flicker.
DELIVERY_LOST_SLOTS = 50


#: The error of a start that finds no ffmpeg.
FFMPEG_MISSING = "ffmpeg not found on PATH (a build with libopus is required)"


def ffmpeg_path() -> str | None:
    """The ``ffmpeg`` on PATH, or None. ``libopus`` is required, not just any build."""
    return shutil.which("ffmpeg")


def _set_timer_resolution(raised: bool) -> bool:
    """Ask Windows for 1 ms timer granularity while a stream runs, so the 4 ms poll is honoured.

    Returns whether the call was made: ``timeBeginPeriod`` and ``timeEndPeriod`` must pair up.
    """
    if sys.platform != "win32":
        return False
    with contextlib.suppress(AttributeError, OSError):
        import ctypes

        winmm = ctypes.WinDLL("winmm")
        (winmm.timeBeginPeriod if raised else winmm.timeEndPeriod)(1)
        return True
    return False


class RtpSink(Protocol):
    """What the sender needs from an endpoint: :meth:`RtcEndpoint.send_rtp_packet`."""

    def send_rtp_packet(self, packet: bytes, *, protect: bool = True) -> bool: ...


# --------------------------------------------------------------------------- sources


@dataclass
class Source:
    """One ffmpeg input, plus what the sender needs to know about it."""

    args: list[str]
    label: str
    #: ``args`` end in ``-i pipe:0``: the sender writes the PCM of the capture below to ffmpeg's
    #: stdin (the ``system`` and ``device:NAME`` sources).
    pcm: bool = False
    #: Makes that capture, not yet started. One per ffmpeg run, since a capture does not restart.
    open_capture: Callable[[], capture.BlockCapture] | None = None
    #: Describes the device again: the supervisor calls it before restarting ffmpeg, so a device
    #: whose format changed (a speaker switched from stereo to 5.1) is opened in its new format.
    refresh: Callable[[], Source] | None = None

    @staticmethod
    def system() -> Source:
        """What this computer plays: the platform's loopback (see :mod:`stadiacast.capture`)."""
        return Source.device(None)

    @staticmethod
    def device(name: str | None) -> Source:
        """A capture device by name (``device:NAME``), or the platform's loopback when ``None``.

        Always a PCM pipe into ffmpeg: WASAPI loopback on Windows (:mod:`stadiacast.loopback`),
        PortAudio elsewhere (:mod:`stadiacast.capture`).
        """
        dev: capture.CaptureDevice
        if sys.platform == "win32":
            from stadiacast import loopback

            dev = loopback.describe(name)
        else:
            dev = capture.open_portaudio(name)
        args = ["-f", "s16le", "-ar", str(dev.rate), "-ac", str(dev.channels), "-i", "pipe:0"]
        return Source(
            args, f"capture {dev.name}", pcm=True, open_capture=dev.capture, refresh=lambda: Source.device(name)
        )

    @staticmethod
    def test_tone(hz: float = 440.0, duration: float | None = None) -> Source:
        """A sine tone: enough to prove the path end to end without touching the sound card."""
        spec = f"sine=frequency={hz:.0f}:sample_rate=48000"
        if duration:
            spec += f":duration={duration:.1f}"
        # lavfi renders instantly; -re makes it drip out at real time instead of filling the queue.
        return Source(["-re", "-f", "lavfi", "-i", spec], f"test tone {hz:.0f} Hz")

    @staticmethod
    def from_file(path: str, *, loop: bool = True, duration: float | None = None) -> Source:
        """An audio file. ``-stream_loop -1`` and ``-re`` must precede ``-i`` to have any effect."""
        args = ["-re"]
        if loop:
            args += ["-stream_loop", "-1"]
        args += ["-i", path]
        if duration:
            args += ["-t", f"{duration:.1f}"]
        name = str(path).replace("\\", "/").rsplit("/", 1)[-1]
        return Source(args, f"file {name}")


# --------------------------------------------------------------------------- stats


@dataclass
class AudioStats:
    """What one run of the sender did: ``/_audio`` shows the snapshot, ``audio_stopped`` logs it."""

    frames: int = 0
    payload_bytes: int = 0
    started_at: float = 0.0
    last_frame_at: float = 0.0
    dropped: int = 0
    send_failed: int = 0
    ffmpeg_restarts: int = 0
    #: A slot went by with nothing queued, so the controller got a hole to conceal.
    underruns: int = 0
    #: Deepest the queue ever got: how far ahead of real time the encoder runs.
    max_queue: int = 0
    #: Frames dropped to keep latency down (ffmpeg bursts at start-up).
    trimmed: int = 0
    gap_ms_last: float = 0.0
    gap_ms_max: float = 0.0
    #: Peak of the last PCM block fed to ffmpeg, 0 to 1: shows whether the gain is doing anything.
    level: float = 0.0
    #: The latest things that went wrong, oldest first.
    notes: collections.deque[str] = field(default_factory=lambda: collections.deque(maxlen=NOTES_KEPT))

    def snapshot(self) -> dict[str, Any]:
        up = round(time.time() - self.started_at, 1) if self.started_at else None
        return {
            "frames": self.frames,
            "fps": round(self.frames / up, 1) if up else None,
            "kbps": round(self.payload_bytes * 8 / up / 1000, 1) if up and up > 0 else None,
            "uptime": up,
            "since_last_frame": round(time.time() - self.last_frame_at, 2) if self.last_frame_at else None,
            "dropped": self.dropped,
            "send_failed": self.send_failed,
            "ffmpeg_restarts": self.ffmpeg_restarts,
            "underruns": self.underruns,
            "max_queue": self.max_queue,
            "trimmed": self.trimmed,
            "gap_ms_last": self.gap_ms_last,
            "gap_ms_max": round(self.gap_ms_max, 1),
            "level": round(self.level, 3),
            "notes": list(self.notes),
        }


# --------------------------------------------------------------------------- the sender


class _LocalRtp(asyncio.DatagramProtocol):
    """ffmpeg's RTP output: one datagram is exactly one Opus frame.

    Frames are only queued here. ffmpeg's pacing is neither even nor on the 20 ms grid, so
    the actual send is ``AudioSender._pace``'s job.
    """

    def __init__(self, sink: AudioSender) -> None:
        self.sink = sink

    def datagram_received(self, data: bytes, _addr: tuple[str, int]) -> None:
        try:
            pkt = parse_rtp(data)
        except ValueError:
            self.sink.stats.dropped += 1
            return
        self.sink.enqueue(pkt.payload, pkt.marker)


class AudioSender:
    """Forwards one local Opus stream to the headset jack of one controller."""

    def __init__(
        self,
        endpoint: RtpSink | None,
        *,
        log: Callable[..., Any] | None = None,
        payload_type: int = 111,
        ssrc: int | None = None,
        bitrate_kbps: int = 64,
        srtp: bool = True,
        volume: float = 1.0,
        application: str = "lowdelay",
        follow_system_volume: bool = True,
        on_delivering: Callable[[bool], None] | None = None,
    ) -> None:
        self.endpoint = endpoint
        #: Called with :attr:`delivering` each time it changes.
        self.on_delivering = on_delivering
        #: Frames are reaching the controller: the latest one was sent, and fewer than
        #: :data:`DELIVERY_LOST_SLOTS` slots in a row since went without one.
        self.delivering = False
        self._missed = 0
        self.log = log or (lambda *_a, **_k: None)
        self.payload_type = payload_type
        #: SRTP is what the firmware's own audio path uses. ``srtp=False`` sends bare RTP,
        #: which the fake controller in the tests can read without a crypto context.
        self.srtp = srtp
        #: Audio gets its own SSRC: ``endpoint.local_ssrc`` belongs to the input ACKs.
        self.ssrc = ssrc if ssrc is not None else (0x51A00000 | (int(time.time()) & 0xFFFF))
        self.bitrate_kbps = bitrate_kbps
        #: Linear gain applied before encoding; above 1 a limiter guards against clipping.
        self.volume = volume
        #: Windows only: scale a loopback capture by the endpoint volume, so the slider and the
        #: media keys reach the headset (loopback hands over the mix before that attenuation).
        self.follow_system_volume = follow_system_volume
        #: libopus ``-application``: ``lowdelay`` for games, ``audio`` for music.
        self.application = application
        self.seq = int(time.time()) & 0xFFFF
        self.stats = AudioStats()
        self.source: Source | None = None
        self._proc: asyncio.subprocess.Process | None = None
        self._transport: asyncio.DatagramTransport | None = None
        self._port: int | None = None
        self._task: asyncio.Task[None] | None = None
        self._pacer: asyncio.Task[None] | None = None
        self._feed: asyncio.Task[None] | None = None
        self._capture: capture.BlockCapture | None = None
        self._sysvol = 1.0
        self._sysvol_at = 0.0
        self._sysvol_warned = False
        #: Past the target the oldest frame goes, which keeps latency down (ffmpeg bursts at start-up).
        self._q: collections.deque[tuple[bytes, bool]] = collections.deque(maxlen=QUEUE_TARGET)
        self._running = False
        self._last_send_at = 0.0
        self._timer_raised = False

    # ---- lifecycle -----------------------------------------------------------
    async def start(self, source: Source | None = None) -> dict[str, Any]:
        """Start ffmpeg and the pacer. Calling it again replaces the source.

        ``source=None`` starts the pacer alone, with frames coming from :meth:`enqueue`:
        that is what the tests use, and what any caller with its own encoder would do.
        """
        await self.stop()
        # Looked up before anything starts, so a missing ffmpeg leaves nothing half set up.
        exe = ffmpeg_path() if source is not None else None
        if source is not None and exe is None:
            raise SetupError(FFMPEG_MISSING)
        self.stats = AudioStats(started_at=time.time())
        self._q.clear()
        self._last_send_at = 0.0
        self._missed = 0
        self.source = source
        self._timer_raised = _set_timer_resolution(True)
        if source is not None and exe is not None:
            loop = asyncio.get_running_loop()
            transport, _ = await loop.create_datagram_endpoint(lambda: _LocalRtp(self), local_addr=("127.0.0.1", 0))
            self._transport = transport
            self._port = transport.get_extra_info("sockname")[1]
            self._task = asyncio.get_running_loop().create_task(self._supervise(exe, source))
        self._running = True
        self._pacer = asyncio.get_running_loop().create_task(self._pace())
        self.log("audio_started", source=self.source.label if self.source else None, pt=self.payload_type)
        return {
            "playing": True,
            "source": self.source.label if self.source else None,
            "payload_type": self.payload_type,
            "ssrc": f"{self.ssrc:08x}",
        }

    async def stop(self) -> dict[str, Any]:
        self._running = False
        self._set_delivering(False)
        self._release_timer()
        await self._cancel_tasks()
        await self._kill_ffmpeg()
        if self._transport is not None:
            self._transport.close()
            self._transport = None
        self._port = None
        if self.stats.frames:
            self.log("audio_stopped", **self.stats.snapshot())
        return {"playing": False, "stats": self.stats.snapshot()}

    async def _cancel_tasks(self) -> None:
        for name in ("_feed", "_task", "_pacer"):
            task = getattr(self, name)
            if task is None:
                continue
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
            setattr(self, name, None)

    def _release_timer(self) -> None:
        if self._timer_raised:
            self._timer_raised = False
            _set_timer_resolution(False)

    @property
    def playing(self) -> bool:
        return self._running

    def kill_now(self) -> None:
        """Tear down without awaiting: the event loop is going away."""
        self._running = False
        self._set_delivering(False)
        self._release_timer()
        for name in ("_feed", "_task", "_pacer"):
            task = getattr(self, name)
            if task is not None:
                task.cancel()
                setattr(self, name, None)
        self._stop_capture()
        proc, self._proc = self._proc, None
        if proc is not None and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()
        if self._transport is not None:
            self._transport.close()
            self._transport = None

    # ---- ffmpeg --------------------------------------------------------------
    def _af_args(self) -> list[str]:
        """The gain before encoding. The protocol has no volume field and the controller only
        knows its physical keys, so loudness is set here; a limiter keeps a raised gain from clipping."""
        v = float(self.volume)
        if abs(v - 1.0) < 1e-3:
            return []
        chain = f"volume={v:.4f}"
        if v > 1.0:
            chain += ",alimiter=limit=0.98"
        return ["-af", chain]

    def _ffmpeg_cmd(self, exe: str, source: Source) -> list[str]:
        # -nostdin and an input on stdin exclude each other: the PCM pipe goes without it.
        head = [exe, "-hide_banner", "-loglevel", "warning"] + ([] if source.pcm else ["-nostdin"])
        return [
            *head,
            # No -re here: the pacer owns the timing, each source paces itself.
            *source.args,
            *self._af_args(),
            "-ac",
            "2",
            "-ar",
            "48000",
            "-c:a",
            "libopus",
            "-b:a",
            f"{self.bitrate_kbps}k",
            "-frame_duration",
            "20",
            # lowdelay has no look-ahead: right for game audio, which must not lag.
            "-application",
            self.application,
            "-compression_level",
            "10",
            "-f",
            "rtp",
            "-payload_type",
            str(self.payload_type),
            f"rtp://127.0.0.1:{self._port}?pkt_size=1200",
        ]

    async def _supervise(self, exe: str, source: Source) -> None:
        """Keep ffmpeg alive: a device change or an unplug kills it mid-stream, and each restart
        describes the device again (:meth:`_refreshed`)."""
        while self._running:
            try:
                self._proc = await asyncio.create_subprocess_exec(
                    *self._ffmpeg_cmd(exe, source),
                    stdin=asyncio.subprocess.PIPE if source.pcm else asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.DEVNULL,  # ffmpeg prints the SDP there
                    stderr=asyncio.subprocess.PIPE,
                )
            except OSError as e:
                self.stats.notes.append(f"spawn failed: {e}")
                self.log("audio_ffmpeg_spawn_failed", error=repr(e))
                await asyncio.sleep(2.0)
                continue
            if source.pcm and self._proc.stdin is not None:
                self._feed = asyncio.get_running_loop().create_task(self._feed_pcm(self._proc.stdin, source))
            err = b""
            if self._proc.stderr is not None:
                with contextlib.suppress(Exception):
                    err = await self._proc.stderr.read()
            code = await self._proc.wait()
            self._proc = None
            feed, self._feed = self._feed, None
            if feed is not None:
                feed.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await feed
            self._stop_capture()
            if not self._running:
                return
            tail = err.decode("utf-8", "replace").strip().splitlines()[-4:]
            self.stats.ffmpeg_restarts += 1
            self.stats.notes.append(f"ffmpeg exit {code}: {' | '.join(tail)[:180]}")
            self.log("audio_ffmpeg_exited", code=code, tail=tail)
            await asyncio.sleep(0.5)
            source = await self._refreshed(source)

    async def _refreshed(self, source: Source) -> Source:
        """``source`` described again before a restart, or as it was when it cannot be (no refresh,
        or the device is gone for now: the next run fails and the one after tries again)."""
        if source.refresh is None:
            return source
        try:
            fresh = await asyncio.to_thread(source.refresh)
        except Exception as e:
            self.log("audio_source_refresh_failed", error=repr(e))
            return source
        if fresh.args != source.args or fresh.label != source.label:
            self.log("audio_source_changed", source=fresh.label, args=" ".join(fresh.args))
        if self.source is source:  # what /_audio reports
            self.source = fresh
        return fresh

    async def _kill_ffmpeg(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None or proc.returncode is not None:
            return
        try:
            proc.terminate()
        except ProcessLookupError:
            return
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()

    # ---- the PCM pipe (system and device captures) -----------------------------
    async def _feed_pcm(self, stdin: asyncio.StreamWriter, source: Source) -> None:
        """Write the capture's PCM blocks to ffmpeg's stdin, scaled by the system volume.

        However this ends (the capture fails to start, the capture ends, ffmpeg goes away), stdin
        is closed: ffmpeg then exits, and the supervisor starts both again.
        """
        try:
            cap = source.open_capture() if source.open_capture else None
            if cap is None:
                raise RuntimeError("the PCM source has no capture to open")
            # Registered before it opens, so a stop during the open (a worker thread: opening a
            # sound device takes a while) still reaches it.
            self._capture = cap
            await asyncio.to_thread(cap.start)
        except Exception as e:
            self.stats.notes.append(f"capture failed: {e!r}")
            self.log("audio_capture_failed", error=repr(e))
            self._stop_capture()
            stdin.close()
            return
        self.log("audio_capture", device=cap.name, rate=cap.rate, channels=cap.channels, **cap.details())
        try:
            while self._running:
                # The gain is read here, on the loop thread: the COM interface sysvolume caches belongs
                # to the thread that created it, and to_thread runs on whichever pool thread is free.
                block, level = await asyncio.to_thread(self._read_scaled, cap, self._system_gain())
                if block is None:  # the capture ended (cap.error says why)
                    self.stats.notes.append(f"capture ended: {cap.error!r}")
                    self.log("audio_capture_ended", error=cap.error)
                    return
                if not block:
                    continue
                self.stats.level = level
                stdin.write(block)
                await stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            return  # ffmpeg went away; the supervisor restarts it
        finally:
            self._stop_capture()
            with contextlib.suppress(Exception):
                stdin.close()

    def _stop_capture(self) -> None:
        cap, self._capture = self._capture, None
        if cap is not None:
            with contextlib.suppress(Exception):
                cap.stop()

    def _system_gain(self) -> float:
        """Windows' endpoint volume as a gain, read every 0.4 s; 1.0 elsewhere or when unreadable."""
        if not self.follow_system_volume or sys.platform != "win32":
            return 1.0
        now = time.monotonic()
        if now - self._sysvol_at >= 0.4:
            self._sysvol_at = now
            from stadiacast import sysvolume

            value = sysvolume.master_scalar()
            if value is not None and sysvolume.muted():
                value = 0.0  # mute is a switch of its own, the slider need not be at zero
            if value is None:
                if not self._sysvol_warned:
                    self._sysvol_warned = True
                    self.stats.notes.append("the Windows volume could not be read; streaming at full volume")
                value = 1.0
            self._sysvol = value
        return self._sysvol

    @staticmethod
    def _read_scaled(cap: capture.BlockCapture, gain: float) -> tuple[bytes | None, float]:
        """Worker thread: wait for one capture block, scale it by ``gain`` and measure its peak.

        Both walk every sample (1,920 per stereo block, fifty blocks a second), so they run here
        rather than on the event loop that paces every controller's RTP and DTLS.
        """
        block = cap.read(0.5)
        if not block:
            return block, 0.0
        scaled = AudioSender._scale_pcm(block, gain)
        return scaled, AudioSender._peak(scaled)

    @staticmethod
    def _scale_pcm(chunk: bytes, gain: float) -> bytes:
        """Multiply interleaved int16 PCM by a gain from 0 to 1 (the system volume).

        An attenuation never leaves the int16 range, so no sample needs clipping, and ``map`` over
        the array keeps the multiplication out of Python bytecode (measured three times faster
        than a loop).
        """
        gain = min(1.0, max(0.0, gain))
        if not chunk or gain > 1.0 - 1e-3:
            return chunk
        samples = array.array("h", chunk[: len(chunk) - len(chunk) % 2])
        return array.array("h", map(int, map(gain.__mul__, samples))).tobytes()

    @staticmethod
    def _peak(chunk: bytes) -> float:
        """The largest sample magnitude of interleaved int16 PCM, from 0 to 1."""
        samples = array.array("h", chunk[: len(chunk) - len(chunk) % 2])
        return max(max(samples), -min(samples)) / 32768.0 if samples else 0.0

    # ---- one frame at a time -------------------------------------------------
    def enqueue(self, payload: bytes, marker: bool) -> None:
        """One Opus frame in. Nothing is sent here: the pacer takes it on the grid."""
        if not payload:
            self.stats.dropped += 1
            return
        if len(self._q) == QUEUE_TARGET:
            self.stats.trimmed += 1  # the append below pushes the oldest frame out
        self._q.append((payload, marker))
        self.stats.max_queue = max(self.stats.max_queue, len(self._q))

    async def _pace(self) -> None:
        """Send one frame per 20 ms slot, timestamps from the slot index (see the module docstring)."""
        loop = asyncio.get_running_loop()
        # Wait for the first frame so start-up delay does not land on the timeline.
        while self._running and not self._q:
            await asyncio.sleep(POLL_INTERVAL)
        t0 = loop.time()
        slot = 0
        while self._running:
            await asyncio.sleep(POLL_INTERVAL)
            due = int((loop.time() - t0) / FRAME_INTERVAL)
            if due - slot > 10:  # suspend or a long stall: resync instead of bursting
                self.stats.notes.append(f"pacer resync {due - slot} slots")
                self.log("audio_pacer_resync", skipped=due - slot)
                slot = due
            while slot < due and self._running:
                if self._q:
                    payload, marker = self._q.popleft()
                    sent = self._emit(payload, marker, slot)
                else:
                    self.stats.underruns += 1
                    sent = False
                self._count_delivery(sent)
                slot += 1

    def _count_delivery(self, sent: bool) -> None:
        """One slot went by: it reached the controller or it did not (see :attr:`delivering`)."""
        if sent:
            self._missed = 0
            self._set_delivering(True)
            return
        self._missed += 1
        if self._missed >= DELIVERY_LOST_SLOTS:
            self._set_delivering(False)

    def _set_delivering(self, on: bool) -> None:
        if on == self.delivering:
            return
        self.delivering = on
        if not on:
            self._missed = 0
        self.log("audio_delivering" if on else "audio_not_delivering")
        if self.on_delivering is not None:
            try:
                self.on_delivering(on)
            except Exception as e:  # whoever listens must not take the pacer with it
                self.log("audio_delivering_callback_failed", error=repr(e))

    def _emit(self, payload: bytes, marker: bool, slot: int) -> bool:
        """Send one frame in its slot; False when it did not go out."""
        ts = (slot * SAMPLES_PER_FRAME) & 0xFFFFFFFF
        pkt = build_rtp(self.payload_type, self.seq, ts, self.ssrc, payload, marker)
        if not self._send_rtp(pkt):
            self.stats.send_failed += 1
            return False
        now = time.time()
        if self._last_send_at:
            gap = (now - self._last_send_at) * 1000.0
            self.stats.gap_ms_last = round(gap, 1)
            self.stats.gap_ms_max = max(self.stats.gap_ms_max, gap)
        self._last_send_at = now
        self.seq = (self.seq + 1) & 0xFFFF
        self.stats.frames += 1
        self.stats.payload_bytes += len(payload)
        self.stats.last_frame_at = now
        return True

    def _send_rtp(self, rtp_packet: bytes) -> bool:
        """SRTP, then the UDP socket, to the candidate the handshake selected."""
        ep = self.endpoint
        if ep is None:
            return False
        try:
            return bool(ep.send_rtp_packet(rtp_packet, protect=self.srtp))
        except Exception as e:  # one bad frame must not take the send loop with it
            self.stats.notes.append(f"send: {e!r}")
            return False

    def state(self) -> dict[str, Any]:
        return {
            "playing": self._running,
            "delivering": self.delivering,
            "source": self.source.label if self.source else None,
            "payload_type": self.payload_type,
            "ssrc": f"{self.ssrc:08x}",
            "transport": "srtp/udp" if self.srtp else "rtp/udp",
            "application": self.application,
            "bitrate_kbps": self.bitrate_kbps,
            "volume": self.volume,
            "follow_system_volume": self.follow_system_volume,
            "queue_target": QUEUE_TARGET,
            "queue": len(self._q),
            "stats": self.stats.snapshot(),
        }


def source_from_spec(spec: str) -> Source:
    """Build a :class:`Source` from the ``--audio-source`` spelling.

    ``tone`` (a 440 Hz sine), ``file:PATH``, ``system`` (what this computer plays) or
    ``device:NAME`` (one capture device, see ``--audio-devices``). A bad spelling is a
    ``ValueError``; a capture that cannot be set up on this machine is a
    :class:`~stadiacast.errors.SetupError`. Resolving a capture device enumerates the sound
    cards (and runs ``pactl`` on Linux), so an event loop calls this from a worker thread.
    """
    if spec == "tone":
        return Source.test_tone()
    if spec == "system":
        return Source.system()
    if spec.startswith("device:"):
        name = spec[len("device:") :]
        if not name:
            raise ValueError("--audio-source device: needs a name (see --audio-devices)")
        return Source.device(name)
    if spec.startswith("file:"):
        path = spec[len("file:") :]
        if not path:
            raise ValueError("--audio-source file: needs a path")
        return Source.from_file(path)
    raise ValueError(f"unknown audio source {spec!r}; use tone, file:PATH, system or device:NAME")


__all__ = [
    "FFMPEG_MISSING",
    "SAMPLES_PER_FRAME",
    "AudioSender",
    "AudioStats",
    "RtpSink",
    "Source",
    "ffmpeg_path",
    "source_from_spec",
]
