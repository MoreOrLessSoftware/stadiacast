"""The headset volume as the Sunshine plugin's menu works it: ``/_audio`` ``do=level`` and ``/_volume``."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from stadiacast import controller, receiver
from stadiacast.receiver import Receiver
from tests.fake_controller import FakeController
from tests.helpers import connect_firmware_flow, fake, make_receiver, single, wait_for


async def request(fc: FakeController, rx: Receiver, method: str, path: str, body: Any = None) -> tuple[int, Any]:
    """One request on the plaintext port: the status and the JSON answer, or ``None`` for an empty one."""
    raw = json.dumps(body).encode() if body is not None else b""
    st, _, out = await fc.request(method, "x", path, raw, "application/json", port=rx.http.http_ports[0], tls=False)
    return st, json.loads(out) if out else None


@pytest.mark.parametrize(
    ("volume", "expected"),
    [(0.0, 0.1), (0.04, 0.1), (0.14, 0.1), (0.16, 0.2), (0.7, 0.7), (0.7000001, 0.7), (1.96, 2.0), (4.0, 2.0)],
)
def test_levels_land_on_the_menus_grid(volume: float, expected: float) -> None:
    assert receiver.level_clamp(volume) == expected


def test_the_volume_entries_name_the_level_they_lead_to(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(controller, "source_from_spec", lambda _spec: None)  # the pacer alone, no ffmpeg

    async def run() -> None:
        rx = make_receiver(tmp_path, audio_volume=0.7, audio_source="system")
        await rx.start()
        probe = fake(rx, "probe")  # only for its HTTP requests
        try:
            st, out = await request(probe, rx, "GET", "/_volume?dir=up")
            assert (st, out) == (200, {"volume": 0.7, "label": "Volume Up (80%)", "icon": "material:volume_up"})
            st, out = await request(probe, rx, "GET", "/_volume?dir=down")
            assert (st, out["label"], out["icon"]) == (200, "Volume Down (60%)", "material:volume_down")

            assert (await request(probe, rx, "POST", "/_audio", {"do": "level", "volume": 2.0}))[0] == 200
            assert (await request(probe, rx, "GET", "/_volume?dir=up"))[1]["label"] == "Volume Up (max)"
            assert (await request(probe, rx, "GET", "/_volume?dir=down"))[1]["label"] == "Volume Down (190%)"
            assert (await request(probe, rx, "POST", "/_audio", {"do": "level", "volume": 0.1}))[0] == 200
            assert (await request(probe, rx, "GET", "/_volume?dir=down"))[1]["label"] == "Volume Down (min)"
            assert (await request(probe, rx, "GET", "/_volume?dir=up"))[1]["label"] == "Volume Up (20%)"

            for path in ("/_volume", "/_volume?dir=sideways"):
                st, out = await request(probe, rx, "GET", path)
                assert st == 400 and "dir must be" in out["error"], path
            assert (await request(probe, rx, "POST", "/_volume?dir=up"))[0] == 405

            # With headset audio off the volume entries are hidden, and back once it is on
            assert (await request(probe, rx, "POST", "/_audio", {"do": "source", "source": ""}))[0] == 200
            assert (await request(probe, rx, "GET", "/_volume?dir=up"))[1]["hidden"] is True
            assert (await request(probe, rx, "POST", "/_audio", {"do": "source", "source": "system"}))[0] == 200
            assert "hidden" not in (await request(probe, rx, "GET", "/_volume?dir=down"))[1]
        finally:
            probe.close()
            await rx.stop()

    asyncio.run(run())


def test_a_level_reaches_every_controller_and_those_that_connect_later(tmp_path, monkeypatch) -> None:
    """``do=level`` steps the receiver's volume; a playing stream takes it, and a controller that
    connects afterwards starts with it."""
    monkeypatch.setattr(controller, "source_from_spec", lambda _spec: None)  # the pacer alone, no ffmpeg

    async def run() -> None:
        rx = make_receiver(tmp_path)
        await rx.start()
        fakes = [await connect_firmware_flow(rx, device_id="fake-a", cloud_device_id="cloud-fake-a")]
        a = single(rx)
        try:
            await asyncio.wait_for(fakes[0].display_ready.wait(), 5)
            await fakes[0].keepalive()
            assert (await request(fakes[0], rx, "POST", "/_audio", {"do": "start", "source": "tone"}))[0] == 200

            st, out = await request(fakes[0], rx, "POST", "/_audio", {"do": "level", "step": 0.1})
            assert (st, out["volume"]) == (200, 1.1)
            assert (out["controllers"]["c0"]["playing"], out["controllers"]["c0"]["volume"]) == (True, 1.1)
            for _ in range(3):
                st, out = await request(fakes[0], rx, "POST", "/_audio", {"do": "level", "step": -0.1})
            assert out["volume"] == 0.8 and a.audio_state()["volume"] == 0.8  # no drift from the float steps
            records = [r for r in rx.log.records if r["event"] == "audio_level_set"]
            assert [(r["previous"], r["volume"]) for r in records][:2] == [(1.0, 1.1), (1.1, 1.0)]

            fakes.append(await connect_firmware_flow(rx, device_id="fake-b", cloud_device_id="cloud-fake-b"))
            b = rx.find("fake-b")
            assert b is not None
            await asyncio.wait_for(fakes[1].display_ready.wait(), 5)
            await fakes[1].keepalive()
            await wait_for(lambda: b.display_state in ("ready", "input"))
            body = {"do": "start", "source": "tone", "controller": "c1"}
            assert (await request(fakes[1], rx, "POST", "/_audio", body))[0] == 200
            assert b.audio_state()["volume"] == 0.8  # a controller that connected later starts with it
        finally:
            for fc in fakes:
                fc.close()
            await rx.stop()

    asyncio.run(run())


def test_a_level_that_is_not_a_number_changes_nothing(tmp_path) -> None:
    async def run() -> None:
        rx = make_receiver(tmp_path, audio_volume=0.5)
        await rx.start()
        probe = fake(rx, "probe")
        try:
            for body, error in (
                ({"do": "level"}, "needs volume or step"),
                ({"do": "level", "volume": "loud"}, "must be numbers"),
                ({"do": "level", "step": None}, "must be numbers"),
                ({"do": "level", "step": "nan"}, "must be finite"),
            ):
                st, out = await request(probe, rx, "POST", "/_audio", body)
                assert st == 400 and error in out["error"], body
            assert rx.cfg.audio_volume == 0.5 and "audio_level_set" not in rx.log.counts
        finally:
            probe.close()
            await rx.stop()

    asyncio.run(run())
