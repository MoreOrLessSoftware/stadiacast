"""What the controller reports about itself: the hardware fields, the battery gauge, the headset."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import pytest

from stadiacast import receiver
from stadiacast.receiver import Receiver
from tests.fake_controller import FakeController
from tests.helpers import connect_firmware_flow, fake, make_receiver, single, wait_for


def test_hardware_battery_and_headset_reach_the_status(tmp_path) -> None:
    async def run() -> None:
        rx = make_receiver(tmp_path)
        await rx.start()
        fc = await connect_firmware_flow(rx)
        cs = single(rx)
        try:
            await asyncio.wait_for(fc.display_ready.wait(), 5)
            await fc.keepalive()  # the first periodic request is what enters READY
            await wait_for(lambda: cs.session["display"]["state"] == "ready")
            hardware = [r for r in rx.log.records if r["event"] == "controller_hardware"]
            assert len(hardware) == 1
            seen = (hardware[0]["firmware"], hardware[0]["hardware"], hardware[0]["headset"])
            assert seen == ("282115", "gotham_pvt_3", False)
            assert cs.status()["headset"] is False  # the f4 snapshot: nothing in the jack
            assert cs.status()["battery_percent"] is None  # the gauge has not reported yet

            fc.send_battery(0.76)
            await wait_for(lambda: cs.status()["battery_percent"] == 76)
            fc.send_battery(0.76)  # a repeat is counted but kept off the console
            await wait_for(lambda: cs.session["display"]["battery_samples"] == 2)
            assert rx.log.counts["controller_battery"] == 2
            assert cs.session["display"]["battery"] == 0.76

            fc.send_audio_config(1)
            await wait_for(lambda: cs.status()["headset"] is True)
            assert cs.session["display"]["audio_mode"] == 1
            fc.send_audio_config(0)
            await wait_for(lambda: cs.status()["headset"] is False)
            assert rx.log.counts["controller_audio_config"] == 2
            assert rx.log.records[-1]["audio"]["device_info"]["f6"] == 9989
        finally:
            fc.close()
            await rx.stop()

    asyncio.run(run())


async def get_battery(fc: FakeController, rx: Receiver) -> tuple[int, Any]:
    """``GET /_battery`` on the plaintext port: the status and the JSON answer, or ``None`` for an empty one."""
    st, _, out = await fc.request("GET", "x", "/_battery", b"", port=rx.http.http_ports[0], tls=False)
    return st, json.loads(out) if out else None


def test_the_battery_document_reads_as_a_menu_entry(tmp_path, monkeypatch) -> None:
    """``/_battery`` is the Sunshine plugin's menu entry: hidden without a controller, unknown before the
    first gauge reading, then the percentages and a bar for the lowest; a silent controller drops out."""

    async def run() -> None:
        rx = make_receiver(tmp_path)
        await rx.start()
        probe = fake(rx, "probe")  # only for its HTTP requests
        fakes = [probe]
        try:
            assert await get_battery(probe, rx) == (200, {"controllers": {}, "hidden": True})
            st, _, _ = await probe.request("POST", "x", "/_battery", b"", port=rx.http.http_ports[0], tls=False)
            assert st == 405

            fakes.append(await connect_firmware_flow(rx, device_id="fake-a", cloud_device_id="cloud-fake-a"))
            fakes.append(await connect_firmware_flow(rx, device_id="fake-b", cloud_device_id="cloud-fake-b"))
            a, b = rx.find("fake-a"), rx.find("fake-b")
            assert a is not None and b is not None
            assert (await get_battery(probe, rx))[1] == {"controllers": {}, "hidden": True}  # not READY yet
            for fc in fakes[1:]:
                await asyncio.wait_for(fc.display_ready.wait(), 5)
                await fc.keepalive()  # the first periodic request is what enters READY
            await wait_for(lambda: a.display_state == "ready" and b.display_state == "ready")
            assert (await get_battery(probe, rx))[1] == {
                "controllers": {"c0": None, "c1": None},
                "label": "Battery: not reported yet",
                "icon": "material:battery_unknown",
            }

            fakes[1].send_battery(0.8)
            await wait_for(lambda: a.session["display"]["battery_percent"] == 80)
            assert (await get_battery(probe, rx))[1] == {
                "controllers": {"c0": 80, "c1": None},
                "label": "Battery 80% · ?",
                "icon": "material:battery_5_bar",
            }
            fakes[2].send_battery(0.07)
            await wait_for(lambda: b.session["display"]["battery_percent"] == 7)
            _, out = await get_battery(probe, rx)
            assert (out["label"], out["icon"]) == ("Battery 80% · 7%", "material:battery_0_bar")

            # A controller not heard from for a while has gone to sleep: only A is left
            monkeypatch.setattr(b, "last_heard", time.monotonic() - receiver.BATTERY_HEARD_S - 1)
            _, out = await get_battery(probe, rx)
            assert (out["controllers"], out["label"]) == ({"c0": 80}, "Battery 80%")
        finally:
            for fc in fakes:
                fc.close()
            await rx.stop()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("percent", "icon"),
    [
        (0, "battery_0_bar"),
        (14, "battery_0_bar"),
        (15, "battery_1_bar"),
        (50, "battery_3_bar"),
        (94, "battery_6_bar"),
        (95, "battery_full"),
        (100, "battery_full"),
    ],
)
def test_battery_icons_cover_every_charge(percent: int, icon: str) -> None:
    assert receiver.battery_icon(percent) == icon


def test_the_serial_falls_back_to_the_controller_state(tmp_path, monkeypatch) -> None:
    """A controller that sends no controller-device-id header is still named by its serial: f17."""
    monkeypatch.setattr(FakeController, "rpc_headers", lambda _self: [])

    async def run() -> None:
        rx = make_receiver(tmp_path)
        await rx.start()
        fc = await connect_firmware_flow(rx)
        cs = single(rx)
        try:
            await asyncio.wait_for(fc.display_ready.wait(), 5)
            await fc.keepalive()  # the first periodic request is what enters READY
            await wait_for(lambda: cs.session["display"]["state"] == "ready")
            assert cs.serial == "FAKESERIAL0001"
            hardware = next(r for r in rx.log.records if r["event"] == "controller_hardware")
            assert hardware["serial"] == "FAKESERIAL0001"
        finally:
            fc.close()
            await rx.stop()

    asyncio.run(run())
