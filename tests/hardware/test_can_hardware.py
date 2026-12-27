"""CAN hardware smoke test.

TX: send a frame and capture DIO0 with DigitalIn (> 10 transitions).
Loopback: wire DIO0 to DIO1 and receive the frame. No transceiver or ACK is needed.
"""
from __future__ import annotations

import asyncio
import time

import pytest


@pytest.mark.hardware
@pytest.mark.requires(instruments={"can"})
def test_can_tx_frame_activity(app) -> None:
    """CAN TX path smoke test: verify a frame is generated on DIO0."""
    from pydwf import DwfAcquisitionMode, DwfState

    async def configure_can() -> None:
        await app.call_tool("can.configure", {
            "tx_pin": "dio0", "rx_pin": "dio1", "bit_rate": 10_000,
        })

    asyncio.run(configure_can())

    backend = app.device.backend
    device = backend._device
    can = device.protocol.can
    din = device.digitalIn

    # Set up DigitalIn to capture DIO0 at 1MHz for 4096 samples
    din.reset()
    din.inputOrderSet(False)
    clk = din.internalClockInfo()
    divider = max(1, round(clk / 1_000_000))
    din.dividerSet(divider)
    din.bufferSizeSet(4096)
    din.acquisitionModeSet(DwfAcquisitionMode.Single)
    din.configure(False, True)

    # Send a CAN frame
    can.tx(0x123, False, False, bytes([0x01, 0x02, 0x03]))

    # Wait for capture to complete (frame at 10kbps takes ~7ms)
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        state = din.status(True)
        if state == DwfState.Done:
            break
        time.sleep(0.001)

    raw = din.statusData(4096, 16)
    dio0 = [(int(s) >> 0) & 1 for s in raw]
    transitions = sum(1 for i in range(1, len(dio0)) if dio0[i] != dio0[i - 1])

    din.reset()

    assert transitions >= 10, (
        f"Expected ≥10 transitions on DIO0 (CAN frame activity), got {transitions}. "
        "Check that CAN TX is wired to DIO0."
    )


@pytest.mark.hardware
@pytest.mark.requires(instruments={"can"})
@pytest.mark.jumperless(connections={"loop": ("DIO0", "DIO1")})
def test_can_loopback_receives_a_good_frame(app, jumperless) -> None:
    if jumperless is None:
        pytest.skip("Jumperless not available - needs DIO0 wired to DIO1")

    async def loop() -> dict:
        await app.call_tool("can.configure", {
            "tx_pin": "dio0", "rx_pin": "dio1", "bit_rate": 125_000,
        })
        await app.call_tool("can.send", {"id": 0x123, "data": [1, 2, 3]})
        return await app.call_tool("can.receive", {"timeout_s": 0.5})

    result = asyncio.run(loop())
    assert (result["id"], result["data"], result["error"]) == (0x123, [1, 2, 3], None)
