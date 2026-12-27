"""Regression tests: limits set at waveforms.open must hold for the whole session."""
from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from dwf_mcp.policy import SafetyPolicy
from dwf_mcp.server import DwfMcpApp, build_app, build_server
from dwf_mcp.worker import run_blocking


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


async def test_partial_supply_write_cannot_energize_stale_voltage(app, monkeypatch):
    await app.call_tool("waveforms.open", {})
    await app.call_tool("supply.set", {"channel": "vpos", "voltage": 1.0})
    backend = app.device.backend
    write = backend.supply_node_set

    def fail_after_current(channel, node, value):
        write(channel, node, value)
        if value == 0.8:
            raise RuntimeError("lost acknowledgement")

    monkeypatch.setattr(backend, "supply_node_set", fail_after_current)
    with pytest.raises(RuntimeError):
        await app.call_tool("supply.set", {
            "channel": "vpos", "voltage": 5.0, "current_limit": 0.8,
        })
    enable = await app.call_tool("supply.enable", {"channel": "vpos"})
    assert error_type(enable) == "InstrumentNotConfigured"
    retry = await app.call_tool("supply.set", {"channel": "vpos", "voltage": 1.0})
    assert error_type(retry) == "InstrumentNotConfigured"
    assert not any(action == "master_enable" for action, _ in backend.supply_calls)
    await app.call_tool("supply.set", {"channel": "vpos", "voltage": 1.0, "current_limit": 0.2})
    assert (await app.call_tool("supply.enable", {"channel": "vpos"}))["enabled"]


@pytest.mark.parametrize(("protocol", "config"), [
    ("uart", {"tx_pin": "dio0", "baud_rate": 9600}),
    ("can", {"tx_pin": "dio0", "rx_pin": "dio1", "bit_rate": 500_000}),
    ("i2c", {"sda_pin": "dio0", "scl_pin": "dio1", "clock_hz": 100_000}),
    ("spi", {"clk_pin": "dio0", "miso_pin": "dio1", "frequency_hz": 100_000, "mode": 0}),
])
async def test_digital_cap_blocks_protocol_before_hardware(app, protocol, config):
    await app.call_tool("waveforms.open", {"supply_max_voltage_pos": 1.8})
    result = await app.call_tool(f"{protocol}.configure", config)
    assert error_type(result) == "SafetyViolation"
    assert not getattr(app.device.backend, f"{protocol}_calls")
    assert app.device.allocator.claimed_pins() == {}


async def test_uart_receive_only_allowed_below_dio_rail(app):
    await app.call_tool("waveforms.open", {"supply_max_voltage_pos": 1.8})
    result = await app.call_tool("uart.configure", {"rx_pin": "dio0", "baud_rate": 9600})
    assert result["configured"]
    assert "data" in await app.call_tool("uart.read", {"length": 1})


@pytest.mark.parametrize(("field", "value"), [
    ("supply_max_voltage_pos", -1), ("supply_max_voltage_neg", 1),
    ("supply_max_current", -1), ("awg_max_amplitude", -1),
    ("supply_max_current", float("inf")), ("awg_max_amplitude", float("nan")),
    ("supply_max_voltage_pos", True),
])
async def test_invalid_policy_rejected_before_open(app, field, value):
    result = await app.call_tool("waveforms.open", {field: value})
    assert error_type(result) == "SafetyViolation"
    assert not app.device.is_open
    assert app.device.policy == SafetyPolicy()


@pytest.mark.parametrize("check_status", [False, True])
async def test_implicit_reopen_never_relaxes_restrictive_caps(app, check_status):
    await app.call_tool("waveforms.open", {
        "awg_max_amplitude": 1, "supply_max_voltage_neg": -1.5, "supply_max_voltage_pos": 5,
    })
    go_idle(app)
    if check_status:
        assert not (await app.call_tool("waveforms.status", {}))["open"]
    result = await app.call_tool("waveforms.open", {})
    assert result["policy"]["awg_max_amplitude"] == 1
    assert result["policy"]["supply_max_voltage_neg"] == -1.5
    assert result["policy"]["supply_max_voltage_pos"] == 3.3
    await app.call_tool("waveforms.close", {})
    result = await app.call_tool("waveforms.open", {})
    assert result["policy"]["awg_max_amplitude"] == 3.3


async def test_awg_live_updates_stop_before_writes_and_restart_only_on_success(app, monkeypatch):
    await app.call_tool("waveforms.open", {})
    cfg = {"channel": 1, "function": "Sine", "frequency_hz": 1000,
           "amplitude_v": 0.3, "offset_v": 3.0}
    await app.call_tool("awg.configure", cfg)
    await app.call_tool("awg.start", {"channel": 1})
    backend = app.device.backend
    await app.call_tool("awg.configure", {**cfg, "amplitude_v": 3.0, "offset_v": 0.3})
    assert [k for k, _ in backend.awg_calls[-3:]] == ["stop", "configure", "start"]
    await app.call_tool("awg.upload_custom", {
        "channel": 1, "samples_npy_path": None, "_samples": np.array([-1, 1]),
    })
    assert [k for k, _ in backend.awg_calls[-3:]] == ["stop", "upload_custom", "start"]

    def fail(**kwargs):
        raise RuntimeError("write failed")

    monkeypatch.setattr(backend, "awg_configure", fail)
    with pytest.raises(RuntimeError):
        await app.call_tool("awg.configure", cfg)
    assert backend.awg_calls[-1][0] == "stop"


async def test_mcp_reports_structured_failure_and_disarms_on_disconnect(app):
    async with create_connected_server_and_client_session(build_server(app)) as client:
        await client.call_tool("waveforms_open", {})
        await client.call_tool("supply_set", {"channel": "vpos", "voltage": 2})
        await client.call_tool("supply_enable", {"channel": "vpos"})
        result = await client.call_tool("supply_set", {"channel": "vpos", "voltage": 5})
        assert result.isError
        assert error_type(result.structuredContent) == "SafetyViolation"
        assert json.loads(result.content[0].text) == result.structuredContent
    assert not app.device.is_open
    assert app.device.backend.supply_calls[-1] == ("master_enable", {"enabled": False})


async def test_watchdog_disarms_while_record_remains_collectable(app, monkeypatch):
    monkeypatch.setenv("DWF_OUTPUT_TIMEOUT_S", "0.05")
    async with app.lifespan(None):
        await app.call_tool("waveforms.open", {})
        await app.call_tool("supply.set", {"channel": "vpos", "voltage": 2})
        await app.call_tool("supply.enable", {"channel": "vpos"})
        await app.call_tool("uart.configure", {"baud_rate": 9600, "tx_pin": "dio1"})
        rec = await app.call_tool("logic.record_start", {
            "pins": ["dio0"], "sample_rate_hz": 1e6, "duration_s": 1,
        })
        async with asyncio.timeout(2):
            while app.device.backend.supply_calls[-1] != ("master_enable", {"enabled": False}):
                await asyncio.sleep(0.01)
        assert app.device.backend.uart_calls[-1][0] == "reset"
        result = await app.call_tool("logic.record_stop", {"record_id": rec["record_id"]})
        assert result["error"] is None


@pytest.mark.parametrize(("tool", "kwargs", "sequence"), [
    ("logic.record", {"pins": ["dio0"], "sample_rate_hz": 1e6, "duration_s": 60}, "logic"),
    ("scope.record", {"channels": [1], "range_v": 5.0, "sample_rate_hz": 1e5,
                      "duration_s": 60}, "scope"),
    ("sniff.uart", {"rx_pin": "dio0", "baud": 9600, "max_duration_s": 1}, "logic"),
])
async def test_watchdog_waits_for_running_recording_then_logs(
    app, monkeypatch, tool, kwargs, sequence
):
    monkeypatch.setenv("DWF_OUTPUT_TIMEOUT_S", "0.05")
    backend = app.device.backend
    off = ("master_enable", {"enabled": False})
    # A third value of 1 means samples remain, so the recording keeps running.
    getattr(backend, f"set_{sequence}_record_status_sequence")([(0, 0, 1)])
    async with app.lifespan(None):
        await app.call_tool("waveforms.open", {})
        await app.call_tool("supply.set", {"channel": "vpos", "voltage": 2})
        await app.call_tool("supply.enable", {"channel": "vpos"})
        started = await app.call_tool(f"{tool}_start", kwargs)
        assert "error" not in started
        await asyncio.sleep(0.4)
        assert off not in backend.supply_calls
        getattr(backend, f"set_{sequence}_record_status_sequence")([(0, 0, 0)])
        async with asyncio.timeout(2):
            while off not in backend.supply_calls:
                await asyncio.sleep(0.01)
        entries = [json.loads(line) for line in
                   (app.device.workspace / "dwf-safety.log").read_text().splitlines()]
        shutoffs = [e for e in entries if e["kind"] == "output_timeout"]
        assert [e["params"]["instrument"] for e in shutoffs] == ["supply"]


async def test_cancel_sweep_keeps_status_responsive_and_stops_before_close(app):
    await app.call_tool("waveforms.open", {})
    await app.call_tool("bode.configure", {
        "start_hz": 1000, "stop_hz": 2000, "points": 2, "settle_s": 2,
    })
    backend = app.device.backend
    sweep = asyncio.create_task(app.call_tool("bode.measure", {}))
    async with asyncio.timeout(1):
        while not any(action == "start" for action, _ in backend.awg_calls):
            await asyncio.sleep(0.005)
        assert (await app.call_tool("waveforms.status", {}))["busy"] == "bode.measure"
        close = asyncio.create_task(app.call_tool("waveforms.close", {}))
        await asyncio.sleep(0)
        assert not close.done()
        sweep.cancel()
        with pytest.raises(asyncio.CancelledError):
            await sweep
        assert (await close)["closed"]
    assert backend.awg_calls[-1][0] == "stop"
    assert not app.device.allocator.claimed_pins()


async def test_second_cancel_still_waits_for_the_worker():
    lock, started, finish = threading.Lock(), threading.Event(), threading.Event()

    def sdk_call() -> None:
        started.set()
        finish.wait(2)

    call = asyncio.create_task(run_blocking(lock, sdk_call))
    try:
        await asyncio.to_thread(started.wait, 1)
        for _ in range(2):
            call.cancel()
            await asyncio.sleep(0.02)
        assert not call.done()  # the thread still owns the device
        # Loop shutdown cancels every task, so nothing else may stand in for the thread.
        assert asyncio.all_tasks() == {asyncio.current_task(), call}
    finally:
        finish.set()
    with pytest.raises(asyncio.CancelledError):
        await call
    assert not lock.locked()


@pytest.mark.parametrize("how", ["watchdog", "close"])
async def test_supply_switches_off_after_the_signals(app, monkeypatch, how):
    """Signals left driving an unpowered board feed current through its inputs."""
    monkeypatch.setenv("DWF_OUTPUT_TIMEOUT_S", "0.05" if how == "watchdog" else "0")
    order = []
    async with app.lifespan(None):
        await app.call_tool("waveforms.open", {})
        backend = app.device.backend
        for method, name in (("supply_master_enable", "supply"), ("uart_reset", "uart"),
                             ("awg_stop", "awg")):
            real = getattr(backend, method)

            def spy(*args, _real=real, _name=name, **kwargs):
                order.append(_name)
                return _real(*args, **kwargs)

            monkeypatch.setattr(backend, method, spy)
        await app.call_tool("supply.set", {"channel": "vpos", "voltage": 2})
        await app.call_tool("supply.enable", {"channel": "vpos"})
        await app.call_tool("uart.configure", {"baud_rate": 9600, "tx_pin": "dio1"})
        await app.call_tool("awg.configure", {"channel": 1, "function": "Sine",
                                              "frequency_hz": 1000, "amplitude_v": 1.0})
        await app.call_tool("awg.start", {"channel": 1})
        order.clear()
        if how == "close":
            await app.call_tool("waveforms.close", {})
        else:
            async with asyncio.timeout(2):
                while "supply" not in order:
                    await asyncio.sleep(0.01)
        assert sorted(order) == ["awg", "supply", "uart"]
        assert order[-1] == "supply"


async def test_watchdog_logs_only_outputs_that_were_on(app, monkeypatch):
    monkeypatch.setenv("DWF_OUTPUT_TIMEOUT_S", "0.05")
    async with app.lifespan(None):
        await app.call_tool("waveforms.open", {})
        await app.call_tool("dio.read", {"pin": "dio0"})
        await app.call_tool("pattern.configure", {
            "pin": "dio5", "function": "Clock", "frequency_hz": 1000, "duty": 0.5,
            "idle_state": "low",
        })
        await app.call_tool("pattern.start", {"pin": "dio5"})
        assert app.instruments["pattern"].is_driving()
        await app.call_tool("pattern.stop", {"pin": "dio5"})
        await app.call_tool("supply.set", {"channel": "vpos", "voltage": 2})
        await app.call_tool("dio.set_direction", {"pin": "dio1", "direction": "out"})
        await app.call_tool("dio.set", {"pin": "dio1", "state": 1})
        # A failing instrument makes the watchdog retry; the others must not be logged again.
        await app.call_tool("uart.configure", {"baud_rate": 9600, "tx_pin": "dio2"})
        real, fails = app.device.backend.uart_reset, iter([1, 1])

        def flaky():
            if next(fails, None):
                raise RuntimeError("reset failed")
            real()

        monkeypatch.setattr(app.device.backend, "uart_reset", flaky)
        await asyncio.sleep(0.5)
    entries = [json.loads(line) for line in
               (app.device.workspace / "dwf-safety.log").read_text().splitlines()]
    names = [e["params"]["instrument"] for e in entries if e["kind"] == "output_timeout"]
    assert names == ["dio", "uart"]


async def test_receive_only_uart_is_not_driving(app):
    await app.call_tool("waveforms.open", {})
    await app.call_tool("uart.configure", {"rx_pin": "dio0", "baud_rate": 9600})
    assert not app.instruments["uart"].is_driving()
    await app.call_tool("uart.configure", {"tx_pin": "dio0", "baud_rate": 9600})
    assert app.instruments["uart"].is_driving()
