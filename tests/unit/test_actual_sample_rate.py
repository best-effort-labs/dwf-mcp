"""Captures are labelled with the rate the device used, not the one requested."""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

from dwf_mcp.server import DwfMcpApp, build_app

ASKED, ACTUAL = 3_000_000.0, 100e6 / 33


@pytest.fixture
async def app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> DwfMcpApp:
    app = build_app(backend_name="fake", workspace=str(tmp_path))
    await app.call_tool("waveforms.open", {})
    for getter in ("logic_sample_rate_get", "scope_sample_rate_get"):
        monkeypatch.setattr(app.device.backend, getter, lambda: ACTUAL)
    return app


def sidecar_rate(result: dict) -> float:
    return json.loads(Path(result["sidecar_path"]).read_text())["config"]["sample_rate_hz"]


async def test_buffered_captures(app: DwfMcpApp) -> None:
    done = await app.call_tool("logic.configure", {
        "pins": ["dio0"], "sample_rate_hz": ASKED, "buffer_size": 64})
    assert done["sample_rate_hz"] == ACTUAL
    assert sidecar_rate(await app.call_tool("logic.capture", {})) == ACTUAL
    done = await app.call_tool("scope.configure", {
        "channels": [1], "range_v": 5, "sample_rate_hz": ASKED, "buffer_size": 64})
    assert done["sample_rate_hz"] == ACTUAL
    assert sidecar_rate(await app.call_tool("scope.capture", {})) == ACTUAL
    await app.call_tool("waveforms.close", {})


async def test_spectrum_bins(app: DwfMcpApp) -> None:
    await app.call_tool("spectrum.configure", {
        "channel": 1, "sample_rate_hz": ASKED, "buffer_size": 1024})
    result = await app.call_tool("spectrum.measure", {})
    assert np.load(result["path"])["frequency_hz"][1] == pytest.approx(ACTUAL / 1024)
    assert sidecar_rate(result) == ACTUAL


@pytest.mark.parametrize("name", ["logic", "scope"])
async def test_recordings(app: DwfMcpApp, name: str) -> None:
    what = {"pins": ["dio0"]} if name == "logic" else {"channels": [1], "range_v": 5}
    started = await app.call_tool(f"{name}.record_start", {
        **what, "sample_rate_hz": ASKED, "duration_s": 0.01})
    assert started["sample_rate_hz"] == ACTUAL
    session = next(iter(app.instruments[name]._sessions.values()))  # noqa: SLF001
    assert session.meta["sample_rate_hz"] == ACTUAL
    await app.call_tool("waveforms.close", {})


@pytest.mark.parametrize("stream_decode", [False, True])
@pytest.mark.parametrize(("name", "config"), [
    ("uart", {"rx_pin": "dio0", "baud": 300_000}),
    ("can", {"rx_pin": "dio0", "bitrate": 150_000}),
    ("i2c", {"sda_pin": "dio0", "scl_pin": "dio1", "clock_hz": 300_000}),
    ("spi", {"clk_pin": "dio0", "mosi_pin": "dio1", "freq_hz": 300_000, "mode": 0}),
])
async def test_sniffers_decode_at_the_actual_rate(
    app: DwfMcpApp, name: str, config: dict, stream_decode: bool
) -> None:
    started = await app.call_tool(f"sniff.{name}_start", {
        **config, "max_duration_s": 0.01, "stream_decode": stream_decode})
    sniff = app.instruments["sniff"]
    session = {**sniff._async_sessions, **sniff._spi_sessions}[started["sniff_id"]]  # noqa: SLF001
    assert session.meta["sample_rate_hz"] == ACTUAL
    if stream_decode:
        assert session.decoder._sample_rate_hz == ACTUAL  # noqa: SLF001
    await app.call_tool("waveforms.close", {})


async def test_sniffer_refuses_an_actual_rate_too_low_to_decode(
    app: DwfMcpApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(app.device.backend, "logic_sample_rate_get", lambda: 30_000.0)
    with pytest.raises(ValueError, match="oversampling"):
        await app.call_tool("sniff.uart_start", {
            "rx_pin": "dio0", "baud": 9600, "max_duration_s": 0.01})
    assert not app.device.allocator.claimed_instruments()


async def test_configure_does_not_interrupt_a_recording(app: DwfMcpApp) -> None:
    buffered = {"pins": ["dio0"], "sample_rate_hz": 1e6, "buffer_size": 64}
    await app.call_tool("logic.configure", buffered)
    started = await app.call_tool("logic.record_start", {
        "pins": ["dio0"], "sample_rate_hz": 1e6, "duration_s": 0.01})
    with pytest.raises(RuntimeError, match="record"):
        await app.call_tool("logic.configure", buffered)
    await app.call_tool("logic.record_stop", {"record_id": started["record_id"]})
    # The recording replaced the buffered setup in the hardware.
    refused = await app.call_tool("logic.capture", {})
    assert refused["error"]["type"] == "InstrumentNotConfigured"


async def test_memory_cap_uses_the_actual_rate(
    app: DwfMcpApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(app.device.backend, "logic_sample_rate_get", lambda: 100e6)
    with pytest.raises(ValueError, match="cap"):
        await app.call_tool("sniff.uart_start", {
            "rx_pin": "dio0", "baud": 1_000_000, "sample_rate_hz": 51e6,
            "max_duration_s": 0.03})
    assert not app.device.allocator.claimed_instruments()


@pytest.mark.parametrize(("name", "what"), [
    ("logic", {"pins": ["dio0"]}), ("scope", {"channels": [1], "range_v": 5})])
async def test_failed_rate_readback_frees_the_pins(
    app: DwfMcpApp, monkeypatch: pytest.MonkeyPatch, name: str, what: dict
) -> None:
    def fail() -> float:
        raise RuntimeError("readback failed")

    monkeypatch.setattr(app.device.backend, f"{name}_sample_rate_get", fail)
    with pytest.raises(RuntimeError):
        await app.call_tool(f"{name}.configure", {
            **what, "sample_rate_hz": 1e6, "buffer_size": 64})
    assert not app.device.allocator.claimed_instruments()
