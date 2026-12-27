"""waveforms.keep_alive: one lease holds every output on past the idle timeout."""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import pytest

from dwf_mcp.server import DwfMcpApp, build_app

OFF = ("master_enable", {"enabled": False})


@pytest.fixture
def app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> DwfMcpApp:
    monkeypatch.setenv("DWF_MAX_LEASE_S", "3600")
    return build_app(backend_name="fake", workspace=str(tmp_path))


async def power_on(app: DwfMcpApp) -> None:
    await app.call_tool("waveforms.open", {})
    await app.call_tool("supply.set", {"channel": "vpos", "voltage": 2})
    await app.call_tool("supply.enable", {"channel": "vpos"})


def rewind(app: DwfMcpApp, seconds: float) -> None:
    app.device._last_activity = time.monotonic() - seconds


async def test_lease_outlasts_the_timer_and_later_calls_do_not_shorten_it(app, monkeypatch):
    monkeypatch.setenv("DWF_OUTPUT_TIMEOUT_S", "0.05")
    calls = app.device.backend.supply_calls
    async with app.lifespan(None):
        await power_on(app)
        granted = await app.call_tool("waveforms.keep_alive", {"duration_s": 0.6})
        assert granted["outputs_off_in_s"] == pytest.approx(0.6, abs=0.05)
        await app.call_tool("supply.read", {"channel": "vpos"})
        await asyncio.sleep(0.3)
        assert OFF not in calls
        async with asyncio.timeout(2):
            while OFF not in calls:
                await asyncio.sleep(0.01)


async def test_lease_holds_off_the_idle_close(app):
    await power_on(app)
    await app.call_tool("waveforms.keep_alive", {"duration_s": 3600})
    rewind(app, 1000)
    status = await app.call_tool("waveforms.status", {})
    assert status["open"] and status["idle_remaining_s"] == pytest.approx(3600, abs=5)
    assert (await app.call_tool("supply.read", {"channel": "vpos"}))["enabled"]


async def test_zero_ends_the_lease_and_reopening_does_not_inherit_it(app):
    await power_on(app)
    await app.call_tool("waveforms.keep_alive", {"duration_s": 3600})
    ended = await app.call_tool("waveforms.keep_alive", {"duration_s": 0})
    assert ended["outputs_off_in_s"] == pytest.approx(600, abs=5)
    await app.call_tool("waveforms.keep_alive", {"duration_s": 3600})
    await app.call_tool("waveforms.close", {})
    await app.call_tool("waveforms.open", {})
    rewind(app, 1000)
    assert not (await app.call_tool("waveforms.status", {}))["open"]


@pytest.mark.parametrize("duration", [3601, -1, float("nan"), float("inf"), True, "60"])
async def test_lease_is_bounded_by_the_operator(app, duration):
    await power_on(app)
    result = await app.call_tool("waveforms.keep_alive", {"duration_s": duration})
    assert result["error"]["type"] == "SafetyViolation"
    rewind(app, 1000)
    assert not (await app.call_tool("waveforms.status", {}))["open"]


async def test_lease_needs_an_open_device_and_is_logged(app):
    result = await app.call_tool("waveforms.keep_alive", {"duration_s": 60})
    assert result["error"]["type"] == "DwfDeviceLost"
    await power_on(app)
    await app.call_tool("waveforms.keep_alive", {"duration_s": 60})
    entries = [json.loads(line) for line in
               (app.device.workspace / "dwf-safety.log").read_text().splitlines()]
    assert [e["params"] for e in entries if e["kind"] == "keep_alive"] == [{"duration_s": 60}]


@pytest.mark.parametrize("value", ["-1", "nan", "inf"])
def test_bad_operator_maximum_is_rejected_at_startup(tmp_path, monkeypatch, value):
    monkeypatch.setenv("DWF_MAX_LEASE_S", value)
    with pytest.raises(ValueError, match="DWF_MAX_LEASE_S"):
        build_app(backend_name="fake", workspace=str(tmp_path))


@pytest.mark.parametrize(("timeout", "remaining"), [("7200", 6200), ("0", None)])
async def test_output_timeout_also_sets_the_idle_close(app, monkeypatch, timeout, remaining):
    """Otherwise the next call after 10 minutes cuts the power whatever the setting."""
    monkeypatch.setenv("DWF_OUTPUT_TIMEOUT_S", timeout)
    async with app.lifespan(None):
        await power_on(app)
        rewind(app, 1000)
        status = await app.call_tool("waveforms.status", {})
        assert status["open"]
        assert status["idle_remaining_s"] == (remaining and pytest.approx(remaining, abs=5))
        assert (await app.call_tool("supply.read", {"channel": "vpos"}))["enabled"]


async def test_busy_status_keeps_counting_down(app):
    await power_on(app)
    app._busy_status = {**app.device.status(), "busy": "bode.measure"}
    rewind(app, 100)
    status = await app.call_tool("waveforms.status", {})
    assert status["busy"] == "bode.measure"
    assert status["idle_remaining_s"] == pytest.approx(500, abs=5)
