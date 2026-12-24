"""Regression tests: limits set at waveforms.open must hold for the whole session."""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from dwf_mcp.policy import SafetyPolicy
from dwf_mcp.server import DwfMcpApp, build_app, build_server


@pytest.fixture
def app(tmp_path: Path) -> DwfMcpApp:
    return build_app(backend_name="fake", workspace=str(tmp_path))


def error_type(result: dict[str, Any]) -> str | None:
    return result.get("error", {}).get("type")


async def enable_5v(app: DwfMcpApp) -> dict[str, Any]:
    await app.call_tool("supply.set", {"channel": "vpos", "voltage": 5.0})
    return await app.call_tool("supply.enable", {"channel": "vpos"})


# --- AWG: the cap bounds the peak output, offset included ---


@pytest.mark.parametrize(
    ("function", "amplitude_v", "offset_v", "allowed"),
    [
        ("DC", 0.0, 5.0, False),
        ("DC", 0.0, -5.0, False),
        ("Sine", 2.0, 2.0, False),
        ("Sine", 2.0, -2.0, False),
        ("Square", 1.65, 1.65, True),
        ("Sine", 1.1, 2.2, True),  # float sum is 3.3000000000000003
        ("DC", 2.0, 3.0, True),  # the SDK ignores amplitude for DC
    ],
)
async def test_awg_cap_includes_offset(app, function, amplitude_v, offset_v, allowed):
    await app.call_tool("waveforms.open", {})
    await app.call_tool("awg.configure", {
        "channel": 1, "function": function, "frequency_hz": 1000,
        "amplitude_v": amplitude_v, "offset_v": offset_v,
    })
    result = await app.call_tool("awg.start", {"channel": 1})
    assert error_type(result) == (None if allowed else "SafetyViolation")
    entry = json.loads((app.device.workspace / "dwf-safety.log").read_text().splitlines()[-1])
    assert entry["params"]["offset"] == offset_v


async def test_awg_live_reconfigure_cannot_add_unsafe_offset(app):
    await app.call_tool("waveforms.open", {})
    cfg = {"channel": 1, "function": "Sine", "frequency_hz": 1000, "amplitude_v": 1.0}
    await app.call_tool("awg.configure", cfg)
    await app.call_tool("awg.start", {"channel": 1})
    result = await app.call_tool("awg.configure", {**cfg, "offset_v": 3.0})
    assert error_type(result) == "SafetyViolation"


async def test_awg_custom_waveform_counts_the_offset_left_by_configure(app, tmp_path):
    """upload_custom does not touch the hardware offset, so the earlier one persists."""
    path = tmp_path / "w.npy"
    np.save(path, np.array([-1.0, 1.0]))
    await app.call_tool("waveforms.open", {})
    await app.call_tool("awg.configure", {
        "channel": 1, "function": "Sine", "frequency_hz": 1000,
        "amplitude_v": 0.1, "offset_v": 3.0,
    })
    await app.call_tool("awg.upload_custom", {
        "channel": 1, "samples_npy_path": str(path), "amplitude_v": 1.0,
    })
    assert error_type(await app.call_tool("awg.start", {"channel": 1})) == "SafetyViolation"


# --- Policy is latched per session ---


async def test_reopen_cannot_change_limits_mid_session(app):
    await app.call_tool("waveforms.open", {})
    result = await app.call_tool("waveforms.open", {"supply_max_voltage_pos": 5.0})
    assert "close it before changing safety limits" in result["error"]["message"]
    assert error_type(await enable_5v(app)) == "SafetyViolation"


async def test_reopen_without_or_with_same_limits_keeps_them(app):
    await app.call_tool("waveforms.open", {"supply_max_voltage_pos": 5.0})
    assert "device" in await app.call_tool("waveforms.open", {})
    assert "device" in await app.call_tool("waveforms.open", {"supply_max_voltage_pos": 5.0})
    assert app.device.policy.supply_max_voltage_pos == 5.0


async def test_raised_limit_does_not_survive_close(app):
    await app.call_tool("waveforms.open", {"supply_max_voltage_pos": 5.0})
    await app.call_tool("waveforms.close", {})
    await app.call_tool("waveforms.open", {})
    assert error_type(await enable_5v(app)) == "SafetyViolation"


async def test_open_advertises_limits_and_rejects_unknown_arguments(app):
    async with create_connected_server_and_client_session(build_server(app)) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
        assert {
            "supply_max_voltage_pos", "supply_max_voltage_neg",
            "supply_max_current", "awg_max_amplitude",
        } <= set(tools["waveforms_open"].inputSchema["properties"])
        result = await client.call_tool("waveforms_open", {"awg_max_amplitude_v": 1.0})
        assert result.isError
        assert not app.device.is_open
        result = await client.call_tool("waveforms_open", {"awg_max_amplitude": 1.0})
        assert not result.isError
        assert app.device.policy.awg_max_amplitude == 1.0


# --- Idle close ---


def go_idle(app: DwfMcpApp) -> None:
    app.device._last_activity = time.monotonic() - app.device.idle_timeout_s - 1


async def test_idle_close_fires_on_instrument_tools_and_turns_outputs_off(app):
    await app.call_tool("waveforms.open", {"supply_max_voltage_pos": 5.0})
    await enable_5v(app)
    supply = app.instruments["supply"]
    assert supply._enabled == {"vpos"}
    go_idle(app)
    assert error_type(await app.call_tool("supply.read", {"channel": "vpos"})) == "DwfDeviceLost"
    assert not app.device.is_open
    assert app.device.backend.supply_calls[-1] == ("master_enable", {"enabled": False})


async def test_idle_close_waits_for_an_uncollected_recording(app):
    await app.call_tool("waveforms.open", {})
    rec = await app.call_tool("logic.record_start", {
        "pins": ["dio0"], "sample_rate_hz": 1e6, "duration_s": 1.0,
    })
    go_idle(app)
    result = await app.call_tool("logic.record_stop", {"record_id": rec["record_id"]})
    assert result["error"] is None  # the recording's own error field, not a DwfDeviceLost
    assert app.device.is_open


async def test_a_long_call_does_not_count_as_idle_time(app, monkeypatch):
    await app.call_tool("waveforms.open", {})
    await app.call_tool("dio.read", {"pin": "dio0"})

    def slow_read(pin: str) -> dict[str, Any]:
        go_idle(app)  # as if the call itself outlasted the timeout
        return {}

    monkeypatch.setattr(app.instruments["dio"], "read", slow_read)
    await app.call_tool("dio.read", {"pin": "dio0"})
    assert "error" not in await app.call_tool("dio.read", {"pin": "dio0"})


async def test_idle_close_does_not_interrupt_a_call_in_progress(app, monkeypatch):
    await app.call_tool("waveforms.open", {})
    await app.call_tool("dio.read", {"pin": "dio0"})
    started, finish = asyncio.Event(), asyncio.Event()

    async def blocking_capture(pin: str) -> dict[str, Any]:
        started.set()
        await finish.wait()
        return {"captured": app.device.is_open}

    monkeypatch.setattr(app.instruments["dio"], "read", blocking_capture)
    capture = asyncio.create_task(app.call_tool("dio.read", {"pin": "dio0"}))
    await started.wait()
    go_idle(app)
    await app.call_tool("waveforms.status", {})
    finish.set()
    assert await capture == {"captured": True}


async def test_open_builds_on_the_policy_the_app_was_constructed_with(tmp_path):
    base = build_app(backend_name="fake", workspace=str(tmp_path))
    base.device.policy = SafetyPolicy(awg_max_amplitude=1.0)
    app = DwfMcpApp(base.device, base.registry)
    await app.call_tool("waveforms.open", {"supply_max_voltage_pos": 5.0})
    assert app.device.policy == SafetyPolicy(awg_max_amplitude=1.0, supply_max_voltage_pos=5.0)


async def test_awg_failed_reconfigure_is_gated_on_what_may_have_been_written(app, monkeypatch):
    """The SDK takes one parameter at a time, so a failure can leave the new offset live."""
    cfg = {"channel": 1, "function": "Sine", "frequency_hz": 1000, "amplitude_v": 1.0}
    await app.call_tool("waveforms.open", {})
    await app.call_tool("awg.configure", cfg)

    def fail(**_kwargs: Any) -> None:
        raise RuntimeError("phase write failed")

    monkeypatch.setattr(app.device.backend, "awg_configure", fail)
    with pytest.raises(RuntimeError):
        await app.call_tool("awg.configure", {**cfg, "offset_v": 5.0})
    assert error_type(await app.call_tool("awg.start", {"channel": 1})) == "SafetyViolation"
