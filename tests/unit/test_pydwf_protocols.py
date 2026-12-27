"""PydwfBackend must follow the SDK's own codes (WaveForms SDK Reference Manual)."""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from dwf_mcp.backends.pydwf_backend import PydwfBackend


class Engine:
    """Record every call; return the values given for a method, one per call."""

    def __init__(self, **returns: list[Any]) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.returns = returns

    def __getattr__(self, name: str) -> Any:
        def call(*args: Any) -> Any:
            self.calls.append((name, args))
            queued = self.returns.get(name)
            return queued.pop(0) if queued else (b"", 0)
        return call


def backend_with(**engines: Engine) -> PydwfBackend:
    backend = PydwfBackend()
    backend._device = SimpleNamespace(  # noqa: SLF001
        protocol=SimpleNamespace(**engines), digitalOut=Engine(),
    )
    return backend


@pytest.mark.parametrize(("parity", "code"), [("none", 0), ("even", 1), ("odd", 2)])
def test_uart_parity_codes(parity: str, code: int) -> None:
    uart = Engine()
    backend = backend_with(uart=uart)
    backend.uart_configure(baud_rate=9600, tx_idx=0, rx_idx=1, data_bits=8,
                           parity=parity, stop_bits=1)
    backend.uart_sniff(rx_pin_idx=1, baud=9600, data_bits=8, parity=parity, stop_bits=1,
                       duration_s=0.0, poll_interval_s=0.001, polarity=0)
    assert [args for name, args in uart.calls if name == "paritySet"] == [(code,), (code,)]


def test_can_setup_drives_the_idle_level() -> None:
    can = Engine()
    backend_with(can=can).can_configure(tx_idx=0, rx_idx=1, bit_rate=125_000)
    names = [name for name, _ in can.calls]
    assert ("tx", (-1, False, False, b"")) in can.calls
    assert names.index("txSet") < names.index("tx") < names.index("rxSet")


def test_can_reception_starts_with_an_empty_read() -> None:
    """Any other size leaves the receiver off, and no frame ever arrives."""
    can = Engine(rx=[(0, False, False, b"", 0)] * 1000)
    backend = backend_with(can=can)
    backend.can_configure(tx_idx=0, rx_idx=1, bit_rate=125_000)
    backend.can_sniff(rx_pin_idx=1, bitrate=125_000, duration_s=0.0, poll_interval_s=0.001)
    assert [args for name, args in can.calls if name == "rx"][:2] == [(0,), (0,)]


@pytest.mark.parametrize(("status", "code"), [(1, 0), (2, 2), (3, 3)])
def test_can_status_1_is_a_good_frame(status: int, code: int) -> None:
    frame = (0x123, False, False, b"\x01", status)
    backend = backend_with(can=Engine(rx=[frame]))
    assert backend.can_receive(timeout_s=1.0) == (0x123, b"\x01", False, code)
    backend = backend_with(can=Engine(rx=[None, frame] + [(0, False, False, b"", 0)] * 1000))
    frames = backend.can_sniff(rx_pin_idx=1, bitrate=125_000, duration_s=0.01,
                               poll_interval_s=0.001)
    assert [f[1:] for f in frames] == [(0x123, b"\x01", False, code)]


def test_i2c_reads_keep_the_nak() -> None:
    backend = backend_with(i2c=Engine(read=[(1, [255])], writeRead=[(0, [7])]))
    assert backend.i2c_read(0x50, 1) == (b"\xff", 1)
    assert backend.i2c_write_read(0x50, b"\x00", 1) == (b"\x07", 0)


@pytest.mark.parametrize("asked", [9600 * 4, 3e6, 7e6, 50e6, 400e6])
def test_recordings_never_run_slower_than_asked(asked: float) -> None:
    """Sniffers ask for the lowest rate their decoder accepts."""
    clock = 100e6
    din = Engine(internalClockInfo=[clock])
    backend = PydwfBackend()
    backend._device = SimpleNamespace(digitalIn=din)  # noqa: SLF001
    backend.logic_record_configure(pin_mask=1, sample_rate_hz=asked, duration_s=1)
    divider = dict(din.calls)["dividerSet"][0]
    assert backend.logic_sample_rate_get() == clock / divider
    assert backend.logic_sample_rate_get() >= min(asked, clock)


def test_captures_clear_what_i2c_left_in_the_input_engine() -> None:
    """I2C leaves a trigger that never fires, so captures and sniffers saw nothing."""
    din = Engine(internalClockInfo=[100e6, 100e6])
    backend = PydwfBackend()
    backend._device = SimpleNamespace(digitalIn=din)  # noqa: SLF001
    backend.logic_configure(pin_mask=1, sample_rate_hz=1e6, buffer_size=64)
    backend.logic_record_configure(pin_mask=1, sample_rate_hz=1e6, duration_s=1)
    names = [name for name, _ in din.calls if name in ("reset", "dividerSet")]
    assert names == ["reset", "dividerSet"] * 2


def test_recording_time_starts_when_armed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Opening the output file between the two must not shorten the recording."""
    now = [100.0]
    monkeypatch.setattr("time.monotonic", lambda: now[0])
    backend = PydwfBackend()
    backend._device = SimpleNamespace(  # noqa: SLF001
        digitalIn=Engine(internalClockInfo=[100e6]))
    backend.logic_record_configure(pin_mask=1, sample_rate_hz=1e6, duration_s=1)
    now[0] = 105.0
    backend.logic_record_arm()
    assert backend._logic_record_deadline == 106.0  # noqa: SLF001
