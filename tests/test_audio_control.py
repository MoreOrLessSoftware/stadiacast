"""Controlling the headset stream: ``--audio-source`` at READY, the ``/_audio`` endpoint and the session's settings.

The sources are stood in for (no sound card, no ffmpeg): ``source_from_spec`` returns ``None``,
which starts the sender's pacer with no encoder, and the test feeds the frames.
"""

from __future__ import annotations

import asyncio
import json
import threading
from typing import Any

import pytest

from stadiacast import audio, controller
from stadiacast.audio import AudioSender
from stadiacast.errors import SetupError
from stadiacast.receiver import Receiver
from tests.fake_controller import FakeController
from tests.helpers import connect_firmware_flow, fake, make_receiver, single, wait_for


class Sources:
    """Stands in for ``source_from_spec``: every spec resolves to ``None`` (the pacer alone), or
    raises what ``fail`` maps it to.  ``resolved`` records each spec and whether it was resolved
    on the event loop's own thread."""

    def __init__(self) -> None:
        self.resolved: list[tuple[str, bool]] = []
        self.fail: dict[str, Exception] = {}

    def __call__(self, spec: str) -> None:
        try:
            asyncio.get_running_loop()
            on_loop = True
        except RuntimeError:  # a worker thread has no running loop
            on_loop = False
        self.resolved.append((spec, on_loop))
        if spec in self.fail:
            raise self.fail[spec]

    @property
    def specs(self) -> list[str]:
        return [spec for spec, _ in self.resolved]


@pytest.fixture
def sources(monkeypatch: pytest.MonkeyPatch) -> Sources:
    stand_in = Sources()
    monkeypatch.setattr(controller, "source_from_spec", stand_in)
    return stand_in


async def call(
    fc: FakeController, rx: Receiver, method: str = "GET", body: dict[str, Any] | None = None
) -> tuple[int, Any]:
    """One request to ``/_audio`` on the plaintext port; the JSON answer, or ``None`` for an empty one."""
    raw = json.dumps(body).encode() if body is not None else b""
    st, _, out = await fc.request(
        method, "x", "/_audio", raw, "application/json", port=rx.http.http_ports[0], tls=False
    )
    return st, json.loads(out) if out else None


def test_a_volume_set_before_ready_keeps_the_autostart(tmp_path, sources) -> None:
    """The gain set before READY waits on the session; ``--audio-source`` still starts at READY, with it."""

    async def run() -> None:
        rx = make_receiver(tmp_path, audio_source="tone")
        await rx.start()
        fc = await connect_firmware_flow(rx)
        cs = single(rx)
        try:
            assert cs.display_state not in ("ready", "input")
            st, out = await call(fc, rx, "POST", {"do": "volume", "volume": 0.5})
            assert (st, out["playing"], out["volume"]) == (200, False, 0.5)
            assert "audio_started" not in rx.log.counts
            await asyncio.wait_for(fc.display_ready.wait(), 5)
            await fc.keepalive()  # the controller's READY-only traffic: READY on our side
            await wait_for(lambda: rx.log.counts.get("audio_started") == 1)
            assert sources.specs == ["tone"]
            state = cs.audio_state()
            assert (state["playing"], state["volume"]) == (True, 0.5)
            cs.audio_feed(bytes([0xF8, 0]), marker=True)
            await wait_for(lambda: fc.audio_frames)
            # The gain outlives the stream: a stop and a new start keep it.
            assert (await call(fc, rx, "POST", {"do": "stop"}))[1]["playing"] is False
            st, out = await call(fc, rx, "POST", {"do": "start", "source": "tone"})
            assert st == 200 and cs.audio_state()["volume"] == 0.5
        finally:
            fc.close()
            await rx.stop()

    asyncio.run(run())


def test_sources_resolve_off_the_event_loop_and_a_setup_error_is_reported(tmp_path, sources) -> None:
    """Resolving a capture enumerates devices or runs pactl: never on the loop every controller shares.

    A capture this computer cannot open is ``audio_source_invalid`` at READY and a 400 on ``/_audio``.
    """
    sources.fail["system"] = SetupError("system audio capture needs the audio extra")

    async def run() -> None:
        rx = make_receiver(tmp_path, audio_source="system")
        await rx.start()
        fc = await connect_firmware_flow(rx)
        cs = single(rx)
        try:
            await asyncio.wait_for(fc.display_ready.wait(), 5)
            await fc.keepalive()
            await wait_for(lambda: rx.log.counts.get("audio_source_invalid") == 1)
            rec = [r for r in rx.log.records if r["event"] == "audio_source_invalid"][-1]
            assert rec["spec"] == "system" and "audio extra" in rec["error"]
            fc.send_input_rpc(buttons=1)
            await wait_for(lambda: cs.display_state == "input")
            assert sources.specs == ["system"]  # once per boot: the input milestone does not retry it
            st, out = await call(fc, rx, "POST", {"do": "start", "source": "system"})
            assert st == 400 and "audio extra" in out["error"]
            st, out = await call(fc, rx, "POST", {"do": "start", "source": "tone"})
            assert (st, out["playing"]) == (200, True)
            assert sources.resolved == [("system", False), ("system", False), ("tone", False)]
        finally:
            fc.close()
            await rx.stop()

    asyncio.run(run())


def test_any_other_failure_of_the_autostart_is_logged_and_the_link_stays_up(tmp_path, sources) -> None:
    sources.fail["device:Nope"] = RuntimeError("no capture device matches 'Nope'")

    async def run() -> None:
        rx = make_receiver(tmp_path, audio_source="device:Nope")
        await rx.start()
        fc = await connect_firmware_flow(rx)
        try:
            await asyncio.wait_for(fc.display_ready.wait(), 5)
            await fc.keepalive()
            await wait_for(lambda: rx.log.counts.get("audio_start_failed") == 1)
            rec = [r for r in rx.log.records if r["event"] == "audio_start_failed"][-1]
            assert rec["spec"] == "device:Nope" and "no capture device matches" in rec["error"]
            assert (await fc.keepalive())["kind"] == "response"  # the display link still answers
        finally:
            fc.close()
            await rx.stop()

    asyncio.run(run())


@pytest.mark.usefixtures("sources")
def test_get_reads_the_stream_and_only_post_changes_it(tmp_path) -> None:
    async def run() -> None:
        rx = make_receiver(tmp_path)
        await rx.start()
        fc = await connect_firmware_flow(rx)
        cs = single(rx)
        try:
            await asyncio.wait_for(fc.display_ready.wait(), 5)
            await fc.keepalive()
            st, out = await call(fc, rx, "POST", {"do": "start", "source": "tone"})
            assert (st, out["playing"]) == (200, True)
            st, out = await call(fc, rx, "GET", {"do": "stop"})  # an action in a GET body is ignored
            assert (st, out["playing"], out["controller"]) == (200, True, "c0")
            for method in ("PUT", "DELETE"):
                assert await call(fc, rx, method, {"do": "stop"}) == (405, None)
            assert cs.audio_state()["playing"] is True
            st, out = await call(fc, rx, "POST")  # a POST has to say what to do
            assert st == 400 and out["actions"] == ["start", "stop", "volume", "mode", "source", "level"]
            st, out = await call(fc, rx, "POST", {"do": "stop"})
            assert (st, out["playing"]) == (200, False)
        finally:
            fc.close()
            await rx.stop()

    asyncio.run(run())


@pytest.mark.usefixtures("sources")
def test_the_encoder_settings_reach_the_sender(tmp_path, monkeypatch) -> None:
    """``--audio-application`` and ``--audio-follow-volume`` build the sender; a start may switch the application."""
    built: list[dict[str, Any]] = []

    class RecordingSender(AudioSender):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            built.append(kwargs)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(controller, "AudioSender", RecordingSender)

    async def run() -> None:
        rx = make_receiver(tmp_path, audio_application="audio", audio_follow_volume=False)
        await rx.start()
        fc = await connect_firmware_flow(rx)
        cs = single(rx)
        try:
            await asyncio.wait_for(fc.display_ready.wait(), 5)
            await fc.keepalive()
            st, first = await call(fc, rx, "POST", {"do": "start", "source": "tone"})
            assert st == 200 and cs.audio_state()["application"] == "audio"
            assert [(kw["application"], kw["follow_system_volume"]) for kw in built] == [("audio", False)]
            st, again = await call(fc, rx, "POST", {"do": "start", "source": "tone", "application": "lowdelay"})
            assert st == 200 and cs.audio_state()["application"] == "lowdelay"
            assert again["ssrc"] == first["ssrc"] and len(built) == 1  # the same stream, restarted
            st, out = await call(fc, rx, "POST", {"do": "start", "source": "tone", "application": "voip"})
            assert st == 400 and "voip" in out["error"]
            assert cs.audio_state()["application"] == "lowdelay"
        finally:
            fc.close()
            await rx.stop()

    asyncio.run(run())


async def ready(fc: FakeController) -> None:
    """The display link at READY on both sides."""
    await asyncio.wait_for(fc.display_ready.wait(), 5)
    await fc.keepalive()  # the controller's READY-only traffic: READY on our side


def playing(out: dict[str, Any]) -> dict[str, bool]:
    """Whether each controller of a ``do=source`` answer plays."""
    return {label: state["playing"] for label, state in out["controllers"].items()}


def test_the_receivers_source_switches_every_controller_and_outlives_a_reboot(tmp_path, sources) -> None:
    """``do=source`` replaces ``--audio-source`` for the run: both controllers follow it now, and a
    rebooted one follows it again at READY, on and off."""

    async def run() -> None:
        rx = make_receiver(tmp_path)
        await rx.start()
        fakes = [
            await connect_firmware_flow(rx, device_id="fake-a", cloud_device_id="cloud-fake-a"),
            await connect_firmware_flow(rx, device_id="fake-b", cloud_device_id="cloud-fake-b"),
        ]
        a, b = rx.find("fake-a"), rx.find("fake-b")
        assert a is not None and b is not None and a is not b
        try:
            await asyncio.gather(*(ready(fc) for fc in fakes))
            st, out = await call(fakes[0], rx, "POST", {"do": "source", "source": " tone "})
            assert (st, out["source"], playing(out)) == (200, "tone", {"c0": True, "c1": True})
            assert rx.cfg.audio_source == "tone" and rx.status()["audio_source"] == "tone"
            records = [r for r in rx.log.records if r["event"] == "audio_source_set"]
            assert [(r["source"], r["previous"]) for r in records] == [("tone", "")]

            # A reboot stops A's stream; READY starts it again from the new source.
            fakes[0].close()
            fakes.append(await connect_firmware_flow(rx, device_id="fake-a", cloud_device_id="cloud-fake-a"))
            assert rx.find("fake-a") is a and a.audio_state()["playing"] is False
            await ready(fakes[-1])
            await wait_for(lambda: a.audio_state()["playing"])
            assert b.audio_state()["playing"] is True

            st, out = await call(fakes[1], rx, "POST", {"do": "source", "source": ""})
            assert (st, out["source"], playing(out)) == (200, "", {"c0": False, "c1": False})
            # Off stays off through B's reboot and its first input.
            fakes[1].close()
            fakes.append(await connect_firmware_flow(rx, device_id="fake-b", cloud_device_id="cloud-fake-b"))
            await ready(fakes[-1])
            fakes[-1].send_input_rpc(buttons=1)
            await wait_for(lambda: b.display_state == "input")
            assert b.audio_state()["playing"] is False
            assert sources.specs == ["tone", "tone", "tone", "tone"]  # the check, A, B, then A again
        finally:
            for fc in fakes:
                fc.close()
            await rx.stop()

    asyncio.run(run())


@pytest.mark.usefixtures("sources")
def test_a_source_set_before_ready_or_before_any_controller_waits_for_ready(tmp_path) -> None:
    async def run() -> None:
        rx = make_receiver(tmp_path)
        await rx.start()
        probe = fake(rx, "probe")  # only for its HTTP requests
        try:
            st, out = await call(probe, rx, "POST", {"do": "source", "source": "tone"})
            assert (st, out) == (200, {"source": "tone", "controllers": {}})
            assert (await call(probe, rx, "POST", {"do": "source", "source": ""}))[0] == 200

            fc = await connect_firmware_flow(rx)
            cs = single(rx)
            assert cs.display_state not in ("ready", "input")
            st, out = await call(fc, rx, "POST", {"do": "source", "source": "tone"})
            assert st == 200 and out["controllers"]["c0"] == {"playing": False, "waiting_for": "ready"}
            await ready(fc)
            await wait_for(lambda: cs.audio_state()["playing"])
            assert rx.log.counts.get("audio_started") == 1
            fc.close()
        finally:
            probe.close()
            await rx.stop()

    asyncio.run(run())


def test_a_source_that_cannot_play_changes_nothing(tmp_path, sources, monkeypatch) -> None:
    """A wrong body, a bad spelling, a missing capture or a missing ffmpeg: a 400, and the source stays."""
    sources.fail["bogus"] = ValueError("unknown audio source 'bogus'")
    sources.fail["device:Nope"] = SetupError("no capture device matches 'Nope'")

    async def run() -> None:
        rx = make_receiver(tmp_path, audio_source="tone")
        await rx.start()
        probe = fake(rx, "probe")
        try:
            for body, error in (
                ({"do": "source"}, "must be a string"),
                ({"do": "source", "source": 1}, "must be a string"),
                ({"do": "source", "source": "bogus"}, "unknown audio source"),
                ({"do": "source", "source": "device:Nope"}, "no capture device"),
            ):
                st, out = await call(probe, rx, "POST", body)
                assert st == 400 and error in out["error"], body

            # A real source (not the pacer alone) needs ffmpeg, checked before anything changes.
            monkeypatch.setattr(controller, "source_from_spec", lambda _spec: object())
            monkeypatch.setattr(audio, "ffmpeg_path", lambda: None)
            st, out = await call(probe, rx, "POST", {"do": "source", "source": "system"})
            assert (st, out["error"]) == (400, audio.FFMPEG_MISSING)
            assert rx.cfg.audio_source == "tone" and "audio_source_set" not in rx.log.counts
        finally:
            probe.close()
            await rx.stop()

    asyncio.run(run())


def test_a_controller_that_fails_to_start_reports_its_error(tmp_path, monkeypatch) -> None:
    """The source checks out, then the controller's own start fails: the switch still applies."""
    calls: list[str] = []

    def resolve(spec: str) -> None:
        calls.append(spec)
        if len(calls) > 1:
            raise SetupError("the sound card refused the capture")

    monkeypatch.setattr(controller, "source_from_spec", resolve)

    async def run() -> None:
        rx = make_receiver(tmp_path)
        await rx.start()
        fc = await connect_firmware_flow(rx)
        try:
            await ready(fc)
            st, out = await call(fc, rx, "POST", {"do": "source", "source": "system"})
            assert st == 200 and rx.cfg.audio_source == "system"
            assert out["controllers"]["c0"] == {"playing": False, "error": "the sound card refused the capture"}
        finally:
            fc.close()
            await rx.stop()

    asyncio.run(run())


def test_switching_off_cancels_an_autostart_still_resolving(tmp_path, monkeypatch) -> None:
    """``--audio-source`` is still resolving at READY when the source goes off: it must not start after all."""
    release = threading.Event()
    calls: list[str] = []

    def slow(spec: str) -> None:
        calls.append(spec)
        release.wait(5)

    monkeypatch.setattr(controller, "source_from_spec", slow)

    async def run() -> None:
        rx = make_receiver(tmp_path, audio_source="system")
        await rx.start()
        fc = await connect_firmware_flow(rx)
        cs = single(rx)
        try:
            await ready(fc)
            await wait_for(lambda: calls)
            st, out = await call(fc, rx, "POST", {"do": "source", "source": ""})
            assert (st, out["controllers"]["c0"]) == (200, {"playing": False})
            release.set()
            await asyncio.sleep(0.2)
            assert cs.audio_state()["playing"] is False and "audio_started" not in rx.log.counts
        finally:
            release.set()
            fc.close()
            await rx.stop()

    asyncio.run(run())
