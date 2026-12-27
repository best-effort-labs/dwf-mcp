"""When an SDK call fails partway, an output that may still be on must stay tracked."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from dwf_mcp.server import DwfMcpApp, build_app

PROTOCOLS = [
    ("uart", {"tx_pin": "dio0", "baud_rate": 9600}, {"tx_pin": "dio4", "baud_rate": 9600}),
    ("can", {"tx_pin": "dio0", "rx_pin": "dio1", "bit_rate": 500_000},
     {"tx_pin": "dio4", "rx_pin": "dio5", "bit_rate": 500_000}),
    ("i2c", {"sda_pin": "dio0", "scl_pin": "dio1", "clock_hz": 100_000},
     {"sda_pin": "dio4", "scl_pin": "dio5", "clock_hz": 100_000}),
    ("spi", {"clk_pin": "dio0", "mosi_pin": "dio1", "frequency_hz": 100_000, "mode": 0},
     {"clk_pin": "dio4", "mosi_pin": "dio5", "frequency_hz": 100_000, "mode": 0}),
]
PATTERN = {"function": "Clock", "frequency_hz": 1000, "duty": 0.5, "idle_state": "low"}
SWEEPS = [
    ("bode", {"start_hz": 1000, "stop_hz": 2000, "points": 2}),
    ("impedance", {"start_hz": 1000, "stop_hz": 2000, "points": 2, "r_ref": 1000}),
]


@pytest.fixture
async def app(tmp_path: Path) -> DwfMcpApp:
    app = build_app(backend_name="fake", workspace=str(tmp_path))
    await app.call_tool("waveforms.open", {})
    return app


class Broken:
    """Make a backend call fail until fixed, recording every attempt."""

    def __init__(self, app: DwfMcpApp, monkeypatch: pytest.MonkeyPatch, method: str) -> None:
        self.on, self.calls = True, 0
        real = getattr(app.device.backend, method)

        def call(*args: Any, **kwargs: Any) -> Any:
            self.calls += 1
            if self.on:
                raise RuntimeError(f"{method} failed")
            return real(*args, **kwargs)

        monkeypatch.setattr(app.device.backend, method, call)


def claims(app: DwfMcpApp, name: str) -> set[str]:
    return {p for p, owner in app.device.allocator.claimed_pins().items() if owner == name}


def error_type(result: dict[str, Any]) -> str | None:
    return (result.get("error") or {}).get("type")


# --- protocol engines ---


@pytest.mark.parametrize(("name", "first", "second"), PROTOCOLS)
async def test_failed_protocol_setup_is_reset(app, monkeypatch, name, first, second):
    Broken(app, monkeypatch, f"{name}_configure")
    with pytest.raises(RuntimeError):
        await app.call_tool(f"{name}.configure", first)
    assert getattr(app.device.backend, f"{name}_calls")[-1][0] == "reset"
    assert not claims(app, name)
    assert not app.instruments[name].is_driving()


@pytest.mark.parametrize(("name", "first", "second"), PROTOCOLS)
async def test_protocol_that_cannot_be_reset_keeps_old_and_new_pins(
    app, monkeypatch, name, first, second
):
    await app.call_tool(f"{name}.configure", first)
    old = claims(app, name)
    configure = Broken(app, monkeypatch, f"{name}_configure")
    reset = Broken(app, monkeypatch, f"{name}_reset")
    with pytest.raises(RuntimeError):
        await app.call_tool(f"{name}.configure", second)
    assert claims(app, name) > old
    assert {"dio0", "dio4"} <= claims(app, name)
    assert app.instruments[name].is_driving()
    await app.call_tool("dio.set_direction", {"pin": "dio0", "direction": "out"})
    assert error_type(await app.call_tool("dio.set", {"pin": "dio0", "state": 1})) \
        == "PinAllocationError"
    # Setting it up again once the device responds recovers without a close.
    configure.on = reset.on = False
    assert (await app.call_tool(f"{name}.configure", second))["configured"]
    assert "dio0" not in claims(app, name)


async def test_watchdog_retries_a_protocol_that_cannot_be_reset(app, monkeypatch):
    monkeypatch.setenv("DWF_OUTPUT_TIMEOUT_S", "0.05")
    async with app.lifespan(None):
        Broken(app, monkeypatch, "uart_configure")
        reset = Broken(app, monkeypatch, "uart_reset")
        with pytest.raises(RuntimeError):
            await app.call_tool("uart.configure", {"tx_pin": "dio0", "baud_rate": 9600})
        first = reset.calls
        async with asyncio.timeout(2):
            while reset.calls < first + 2:
                await asyncio.sleep(0.01)
        assert claims(app, "uart")
        reset.on = False
        async with asyncio.timeout(2):
            while claims(app, "uart"):
                await asyncio.sleep(0.01)


async def test_no_transfers_after_a_failed_switch_off(app, monkeypatch):
    """A transfer would drive pins that the retry may already have switched off."""
    monkeypatch.setenv("DWF_OUTPUT_TIMEOUT_S", "0.05")
    async with app.lifespan(None):
        await app.call_tool("spi.configure", {
            "clk_pin": "dio0", "mosi_pin": "dio1", "cs_pin": "dio2",
            "frequency_hz": 100_000, "mode": 0,
        })
        # A finished, uncollected capture keeps the session open past the timeout.
        await app.call_tool("logic.record_start", {
            "pins": ["dio7"], "sample_rate_hz": 1e6, "duration_s": 1,
        })
        reset = Broken(app, monkeypatch, "spi_reset")
        async with asyncio.timeout(2):
            while not reset.calls:
                await asyncio.sleep(0.01)
        refused = await app.call_tool("spi.write", {"data": [1]})
        assert error_type(refused) == "InstrumentNotConfigured"
        assert claims(app, "spi") and app.instruments["spi"].is_driving()


# --- pattern ---


async def run_pattern(app: DwfMcpApp, *pins: str) -> None:
    for pin in pins:
        await app.call_tool("pattern.configure", {"pin": pin, **PATTERN})
        assert (await app.call_tool("pattern.start", {"pin": pin}))["started"]


async def test_failed_pattern_start_switches_off_only_that_pin(app, monkeypatch):
    await run_pattern(app, "dio0")
    await app.call_tool("pattern.configure", {"pin": "dio1", **PATTERN})
    start = Broken(app, monkeypatch, "pattern_start")
    with pytest.raises(RuntimeError):
        await app.call_tool("pattern.start", {"pin": "dio1"})
    assert app.device.backend.pattern_calls[-1] == ("stop", {"bit_idx": 1})
    assert app.instruments["pattern"].is_driving()  # dio0
    await app.call_tool("pattern.stop", {"pin": "dio0"})
    assert not app.instruments["pattern"].is_driving()
    start.on = False
    assert (await app.call_tool("pattern.start", {"pin": "dio1"}))["started"]


async def test_stuck_pattern_pin_blocks_start_until_it_is_off(app, monkeypatch):
    """Starting any pin restarts the shared engine, so it would drive the stuck one too."""
    for pin in ("dio0", "dio1"):
        await app.call_tool("pattern.configure", {"pin": pin, **PATTERN})
    start = Broken(app, monkeypatch, "pattern_start")
    stop = Broken(app, monkeypatch, "pattern_stop")
    with pytest.raises(RuntimeError):
        await app.call_tool("pattern.start", {"pin": "dio1"})
    assert app.instruments["pattern"].is_driving()
    start.on = False
    with pytest.raises(RuntimeError, match="pattern_stop"):
        await app.call_tool("pattern.start", {"pin": "dio0"})
    assert start.calls == 1 and claims(app, "pattern") == {"dio0", "dio1"}
    stop.on = False
    assert (await app.call_tool("pattern.start", {"pin": "dio0"}))["started"]
    await app.call_tool("pattern.stop", {"pin": "dio0"})
    assert not app.instruments["pattern"].is_driving()


async def test_failed_pattern_stop_blocks_the_next_start(app, monkeypatch):
    await run_pattern(app, "dio0", "dio1")
    await app.call_tool("pattern.configure", {"pin": "dio2", **PATTERN})
    stop = Broken(app, monkeypatch, "pattern_stop")
    with pytest.raises(RuntimeError):
        await app.call_tool("pattern.stop", {"pin": "dio0"})
    with pytest.raises(RuntimeError, match="pattern_stop"):
        await app.call_tool("pattern.start", {"pin": "dio2"})
    stop.on = False
    assert (await app.call_tool("pattern.start", {"pin": "dio2"}))["started"]
    assert ("stop", {"bit_idx": 0}) in app.device.backend.pattern_calls


async def test_configuring_a_running_pin_switches_it_off_until_the_next_start(app):
    await run_pattern(app, "dio0", "dio1")
    await app.call_tool("pattern.configure", {"pin": "dio0", **PATTERN})
    assert app.device.backend.pattern_calls[-1] == ("stop", {"bit_idx": 0})
    await app.call_tool("pattern.stop", {"pin": "dio1"})
    assert not app.instruments["pattern"].is_driving()


async def test_rejected_pattern_settings_leave_a_running_pin_alone(app, monkeypatch):
    await run_pattern(app, "dio0")

    def reject(**kwargs: Any) -> None:
        raise ValueError("frequency out of range")

    monkeypatch.setattr(app.device.backend, "pattern_configure", reject)
    for pin in ("dio0", "dio1"):
        with pytest.raises(ValueError, match="out of range"):
            await app.call_tool("pattern.configure", {"pin": pin, **PATTERN})
    assert app.device.backend.pattern_calls[-1][0] == "start"
    assert claims(app, "pattern") == {"dio0"} and app.instruments["pattern"].is_driving()


@pytest.mark.parametrize(("name", "first", "second"), PROTOCOLS)
async def test_patterns_and_transmitting_protocols_refuse_each_other(app, name, first, second):
    """They share one engine: whichever came second would silently stop the first."""
    pin = {"pin": "dio7"}
    await run_pattern(app, "dio7")
    refused = await app.call_tool(f"{name}.configure", first)
    assert error_type(refused) == "PinAllocationError" and not claims(app, name)
    await app.call_tool("pattern.stop", pin)
    assert (await app.call_tool(f"{name}.configure", first))["configured"]
    await app.call_tool("pattern.configure", {**pin, **PATTERN})
    assert error_type(await app.call_tool("pattern.start", pin)) == "PinAllocationError"
    assert not app.instruments["pattern"].is_driving()


async def test_receive_only_uart_works_beside_a_running_pattern(app):
    await run_pattern(app, "dio7")
    config = {"baud_rate": 9600, "rx_pin": "dio0"}
    assert (await app.call_tool("uart.configure", config))["configured"]
    assert (await app.call_tool("pattern.start", {"pin": "dio7"}))["started"]


# --- sweeps ---


@pytest.mark.parametrize(("name", "config"), SWEEPS)
async def test_sweep_awg_that_will_not_stop_stays_claimed(app, monkeypatch, name, config):
    await app.call_tool(f"{name}.configure", config)
    stop = Broken(app, monkeypatch, "awg_stop")
    with pytest.raises(RuntimeError):
        await app.call_tool(f"{name}.measure", {})
    assert "awg1" in claims(app, name) and app.instruments[name].is_driving()
    awg = {"channel": 1, "function": "Sine", "frequency_hz": 1000, "amplitude_v": 1}
    assert error_type(await app.call_tool("awg.configure", awg)) == "PinAllocationError"
    stop.on = False
    await app.call_tool("waveforms.close", {})
    assert app.device.backend.awg_calls[-1][0] == "stop"


@pytest.mark.parametrize(("name", "config"), SWEEPS)
async def test_watchdog_stops_a_stuck_sweep_and_keeps_its_settings(
    app, monkeypatch, name, config
):
    monkeypatch.setenv("DWF_OUTPUT_TIMEOUT_S", "0.05")
    async with app.lifespan(None):
        await app.call_tool(f"{name}.configure", config)
        stop = Broken(app, monkeypatch, "awg_stop")
        with pytest.raises(RuntimeError):
            await app.call_tool(f"{name}.measure", {})
        stop.on = False
        async with asyncio.timeout(2):
            while claims(app, name):
                await asyncio.sleep(0.01)
        assert not app.instruments[name].is_driving()
        assert app.instruments[name]._config is not None


# --- reporting ---


async def test_close_reports_a_stuck_signal_and_still_cuts_the_supply(app, monkeypatch):
    await app.call_tool("supply.set", {"channel": "vpos", "voltage": 2})
    await app.call_tool("supply.enable", {"channel": "vpos"})
    await app.call_tool("uart.configure", {"tx_pin": "dio0", "baud_rate": 9600})
    Broken(app, monkeypatch, "uart_reset")
    result = await app.call_tool("waveforms.close", {})
    assert result == {"closed": True, "failed_to_switch_off": ["uart"]}
    assert app.device.backend.supply_calls[-1] == ("master_enable", {"enabled": False})
    assert (await app.call_tool("waveforms.status", {}))["failed_to_switch_off"] == ["uart"]
    await app.call_tool("waveforms.open", {})
    assert (await app.call_tool("waveforms.status", {}))["failed_to_switch_off"] == []


async def test_watchdog_reports_a_stuck_signal_once_and_clears_it(app, monkeypatch):
    monkeypatch.setenv("DWF_OUTPUT_TIMEOUT_S", "0.05")
    async with app.lifespan(None):
        await app.call_tool("uart.configure", {"tx_pin": "dio0", "baud_rate": 9600})
        reset = Broken(app, monkeypatch, "uart_reset")
        async with asyncio.timeout(2):
            while reset.calls < 3:
                await asyncio.sleep(0.01)
        assert app._status()["failed_to_switch_off"] == ["uart"]
        reset.on = False
        async with asyncio.timeout(2):
            while app._status()["failed_to_switch_off"]:
                await asyncio.sleep(0.01)
        entries = [json.loads(line) for line in
                   (app.device.workspace / "dwf-safety.log").read_text().splitlines()]
        kinds = [e["kind"] for e in entries if e["params"].get("instrument") == "uart"]
        assert kinds == ["switch_off_failed", "output_timeout"]


async def test_switching_a_stuck_output_off_by_hand_clears_the_report(app, monkeypatch):
    monkeypatch.setenv("DWF_OUTPUT_TIMEOUT_S", "0.05")
    async with app.lifespan(None):
        await app.call_tool("supply.set", {"channel": "vpos", "voltage": 2})
        await app.call_tool("supply.enable", {"channel": "vpos"})
        # A finished, uncollected capture keeps the session open past the timeout.
        await app.call_tool("logic.record_start", {
            "pins": ["dio0"], "sample_rate_hz": 1e6, "duration_s": 1,
        })
        master = Broken(app, monkeypatch, "supply_master_enable")
        async with asyncio.timeout(2):
            while not app._status()["failed_to_switch_off"]:
                await asyncio.sleep(0.01)
        app.device.set_lease(60)  # keep the timer from clearing it instead
        master.on = False
        await app.call_tool("supply.disable", {"channel": "vpos"})
        status = await app.call_tool("waveforms.status", {})
        assert status["open"] and status["failed_to_switch_off"] == []
