"""A triggered capture waits for timeout_s, and says whether the trigger fired."""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from dwf_mcp.server import DwfMcpApp, build_app

SETUPS: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {
    "logic": ({"pins": ["dio0"]},
              {"source": "detector_digital_in", "pin": "dio0", "condition": "Rising"}),
    "scope": ({"channels": [1], "range_v": 5}, {"source": "detector_analog_in", "channel": 1}),
}


@pytest.fixture
async def app(tmp_path: Path) -> DwfMcpApp:
    app = build_app(backend_name="fake", workspace=str(tmp_path))
    await app.call_tool("waveforms.open", {})
    return app


@pytest.mark.parametrize("name", ["logic", "scope"])
async def test_waits_for_the_trigger_timeout(
    app: DwfMcpApp, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    config, trigger = SETUPS[name]
    await app.call_tool(f"{name}.configure", {
        **config, "sample_rate_hz": 1e6, "buffer_size": 64})
    assert "triggered" not in await app.call_tool(f"{name}.capture", {})

    await app.call_tool(f"{name}.set_trigger", {**trigger, "timeout_s": 10})
    now = [0.0]
    monkeypatch.setattr("time.monotonic", lambda: now[0])

    def status() -> str:
        now[0] += 1.0  # the device starts by itself once the timeout has passed
        return "Done" if now[0] > 10 else "Armed"

    monkeypatch.setattr(app.device.backend, f"{name}_status", status)
    app.device.backend.auto_triggered = True
    assert (await app.call_tool(f"{name}.capture", {}))["triggered"] is False
    now[0] = 0.0
    app.device.backend.auto_triggered = False
    assert (await app.call_tool(f"{name}.capture", {}))["triggered"] is True
