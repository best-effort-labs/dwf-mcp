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


# --- pattern ---


async def test_failed_pattern_setup_disables_only_that_pin(app, monkeypatch):
    await app.call_tool("pattern.configure", {"pin": "dio0", **PATTERN})
    await app.call_tool("pattern.start", {"pin": "dio0"})
    broken = Broken(app, monkeypatch, "pattern_configure")
    with pytest.raises(RuntimeError):
        await app.call_tool("pattern.configure", {"pin": "dio1", **PATTERN})
    assert app.device.backend.pattern_calls[-1] == ("disable", {"bit_idx": 1})
    assert claims(app, "pattern") == {"dio0"}
    # A half-changed pin is no longer configured, so it cannot be started as it is.
    with pytest.raises(RuntimeError):
        await app.call_tool("pattern.configure", {"pin": "dio0", **PATTERN})
    assert error_type(await app.call_tool("pattern.start", {"pin": "dio0"})) \
        == "InstrumentNotConfigured"
    assert not claims(app, "pattern") and not app.instruments["pattern"].is_driving()
    broken.on = False
    assert (await app.call_tool("pattern.configure", {"pin": "dio0", **PATTERN}))["configured"]


async def test_stuck_pattern_pin_blocks_start_until_it_is_disabled(app, monkeypatch):
    """The start is global, so it would also drive the pin whose setup failed."""
    configure = Broken(app, monkeypatch, "pattern_configure")
    disable = Broken(app, monkeypatch, "pattern_disable")
    with pytest.raises(RuntimeError):
        await app.call_tool("pattern.configure", {"pin": "dio1", **PATTERN})
    assert claims(app, "pattern") == {"dio1"} and app.instruments["pattern"].is_driving()
    configure.on = False
    await app.call_tool("pattern.configure", {"pin": "dio0", **PATTERN})
    with pytest.raises(RuntimeError):
        await app.call_tool("pattern.start", {"pin": "dio0"})
    assert not any(call == "start" for call, _ in app.device.backend.pattern_calls)
    disable.on = False
    assert (await app.call_tool("pattern.start", {"pin": "dio0"}))["started"]
    assert claims(app, "pattern") == {"dio0"}


async def test_every_enabled_pattern_pin_counts_as_driving(app, monkeypatch):
    """The engine start and stop are global, whichever pin is named."""
    pattern = lambda: app.instruments["pattern"]  # noqa: E731
    for pin in ("dio0", "dio1"):
        await app.call_tool("pattern.configure", {"pin": pin, **PATTERN})
    await app.call_tool("pattern.start", {"pin": "dio0"})
    broken = Broken(app, monkeypatch, "pattern_configure")
    with pytest.raises(RuntimeError):
        await app.call_tool("pattern.configure", {"pin": "dio0", **PATTERN})
    assert claims(app, "pattern") == {"dio1"} and pattern().is_driving()
    broken.on = False
    await app.call_tool("pattern.configure", {"pin": "dio2", **PATTERN})
    await app.call_tool("pattern.stop", {"pin": "dio1"})
    assert not pattern().is_driving()


@pytest.mark.parametrize("stop_works", [True, False])
async def test_engine_does_not_outlive_its_last_pin_unnoticed(app, monkeypatch, stop_works):
    """A pattern configured while the engine runs drives at once, without a start."""
    await app.call_tool("pattern.configure", {"pin": "dio0", **PATTERN})
    await app.call_tool("pattern.start", {"pin": "dio0"})
    configure = Broken(app, monkeypatch, "pattern_configure")
    stop = Broken(app, monkeypatch, "pattern_stop")
    stop.on = not stop_works
    with pytest.raises(RuntimeError):
        await app.call_tool("pattern.configure", {"pin": "dio0", **PATTERN})
    assert stop.calls == 1
    configure.on = False
    await app.call_tool("pattern.configure", {"pin": "dio1", **PATTERN})
    assert app.instruments["pattern"].is_driving() is not stop_works


async def test_partly_disabled_stuck_pins_free_the_ones_that_worked(app, monkeypatch):
    configure = Broken(app, monkeypatch, "pattern_configure")
    disable = Broken(app, monkeypatch, "pattern_disable")
    for pin in ("dio0", "dio1"):
        with pytest.raises(RuntimeError):
            await app.call_tool("pattern.configure", {"pin": pin, **PATTERN})
    configure.on = disable.on = False
    await app.call_tool("pattern.configure", {"pin": "dio2", **PATTERN})

    def only_dio0(bit_idx: int) -> None:
        if bit_idx != 0:
            raise RuntimeError("still stuck")

    monkeypatch.setattr(app.device.backend, "pattern_disable", only_dio0)
    with pytest.raises(RuntimeError):
        await app.call_tool("pattern.start", {"pin": "dio2"})
    assert claims(app, "pattern") == {"dio1", "dio2"}


async def test_rejected_pattern_settings_leave_a_running_pin_alone(app, monkeypatch):
    await app.call_tool("pattern.configure", {"pin": "dio0", **PATTERN})
    await app.call_tool("pattern.start", {"pin": "dio0"})

    def reject(**kwargs: Any) -> None:
        raise ValueError("frequency out of range")

    monkeypatch.setattr(app.device.backend, "pattern_configure", reject)
    for pin in ("dio0", "dio1"):
        with pytest.raises(ValueError, match="out of range"):
            await app.call_tool("pattern.configure", {"pin": pin, **PATTERN})
    assert app.device.backend.pattern_calls[-1][0] == "start"
    assert claims(app, "pattern") == {"dio0"} and app.instruments["pattern"].is_driving()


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
