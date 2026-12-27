"""PydwfBackend rules for the one DigitalOut engine that patterns and protocols share.

Measured on an AD3 (2026-12-26): any DigitalOut Set call stops the whole engine until
configure(True), and a protocol reset leaves its pins driven.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from dwf_mcp.backends.pydwf_backend import PydwfBackend

CLOCK = {"function": "Clock", "freq_hz": 1000.0, "duty": 0.5, "idle_state": "low"}
UART = {"baud_rate": 9600, "rx_idx": None, "data_bits": 8, "parity": "none", "stop_bits": 1}


class Engine:
    """A DigitalOut that behaves like the AD3's: Set calls stop it."""

    def __init__(self) -> None:
        self.enabled: set[int] = set()
        self.running = False
        self.writes = 0
        self.resets = 0
        self.broken: set[str] = set()

    def driven(self) -> set[int]:
        return self.enabled if self.running else set()

    def internalClockInfo(self) -> float:  # noqa: N802
        return 100e6

    def counterInfo(self, bit: int) -> tuple[int, int]:  # noqa: N802
        return 0, 32768

    dividerInfo = counterInfo  # noqa: N815

    def _write(self, name: str) -> None:
        if name in self.broken:
            raise RuntimeError(f"{name} failed")
        self.writes += 1
        self.running = False

    def enableSet(self, bit: int, on: bool) -> None:  # noqa: N802
        self._write("enableSet")
        (self.enabled.add if on else self.enabled.discard)(bit)

    def typeSet(self, *a: object) -> None:  # noqa: N802
        self._write("typeSet")

    dividerSet = counterSet = idleSet = typeSet  # noqa: N815

    def configure(self, start: bool) -> None:
        self.running = start

    def reset(self) -> None:
        self.enabled, self.running = set(), False
        self.resets += 1


class Protocol:
    def __init__(self) -> None:
        self.resets = 0
        self.broken = False

    def reset(self) -> None:
        if self.broken:
            raise RuntimeError("reset failed")
        self.resets += 1

    def __getattr__(self, name: str):
        return lambda *a: (b"", 0)


@pytest.fixture
def hw() -> tuple[PydwfBackend, Engine, Protocol]:
    backend, engine, protocol = PydwfBackend(), Engine(), Protocol()
    backend._device = SimpleNamespace(  # noqa: SLF001
        digitalOut=engine,
        protocol=SimpleNamespace(uart=protocol, spi=protocol, can=protocol, i2c=protocol),
    )
    return backend, engine, protocol


def test_patterns_start_and_stop_independently(hw) -> None:
    backend, engine, _ = hw
    backend.pattern_configure(bit_idx=0, **CLOCK)
    backend.pattern_configure(bit_idx=1, **CLOCK)
    assert engine.writes == 0  # setting up a pin must not stop the others
    backend.pattern_start(0)
    assert engine.driven() == {0}
    backend.pattern_configure(bit_idx=2, **CLOCK)
    assert engine.driven() == {0}
    backend.pattern_start(1)
    assert engine.driven() == {0, 1}
    backend.pattern_stop(0)
    assert engine.driven() == {1}
    backend.pattern_start(0)  # no new configure needed
    assert engine.driven() == {0, 1}
    backend.pattern_stop(0)
    backend.pattern_stop(1)
    assert engine.driven() == set() and not engine.running


def test_first_pattern_clears_what_a_protocol_left_in_the_engine(hw) -> None:
    """A CAN send leaves a sub-millisecond run length, which would end the pattern."""
    backend, engine, _ = hw
    for bit in (0, 1):
        backend.pattern_configure(bit_idx=bit, **CLOCK)
        backend.pattern_start(bit)
        assert engine.resets == 1  # never while another pattern runs
    assert engine.driven() == {0, 1}


def test_failed_pattern_start_never_enables_the_pin(hw) -> None:
    backend, engine, _ = hw
    for bit in (0, 1):
        backend.pattern_configure(bit_idx=bit, **CLOCK)
    backend.pattern_start(0)
    engine.broken = {"typeSet"}
    with pytest.raises(RuntimeError):
        backend.pattern_start(1)
    backend.pattern_stop(1)
    assert engine.driven() == {0}


def test_pattern_pin_that_cannot_be_disabled_stops_the_engine(hw) -> None:
    backend, engine, _ = hw
    for bit in (0, 1, 2):
        backend.pattern_configure(bit_idx=bit, **CLOCK)
        backend.pattern_start(bit)
    engine.broken = {"enableSet"}
    with pytest.raises(RuntimeError):
        backend.pattern_stop(0)
    assert not engine.running
    engine.broken = set()
    backend.pattern_stop(2)
    assert not engine.running  # resuming pin 1 would drive pin 0 as well
    backend.pattern_stop(0)
    assert engine.driven() == {1}


@pytest.mark.parametrize(("name", "config", "pins"), [
    ("uart", {**UART, "tx_idx": 0}, {0}),
    ("can", {"tx_idx": 0, "rx_idx": 1, "bit_rate": 125_000}, {0}),
    ("i2c", {"scl_pin_idx": 0, "sda_pin_idx": 1, "rate_hz": 1e5,
             "stretch": True, "timeout_s": 0.1}, {0, 1}),
    ("spi", {"clk_idx": 0, "mosi_idx": 1, "miso_idx": 2, "cs_idx": 3, "freq_hz": 1e5,
             "mode": 0, "cs_polarity": "active_low", "bit_order": "msb"}, {0, 1, 3}),
])
def test_protocol_reset_switches_off_only_the_pins_it_drove(hw, name, config, pins) -> None:
    backend, engine, protocol = hw
    getattr(backend, f"{name}_configure")(**config)
    if name == "i2c":
        backend.i2c_read(0x3C, 1)  # I2C drives nothing before its first transfer
    engine.enabled = {*pins, 9}  # the protocol engine enables its own pins
    protocol.broken = True
    with pytest.raises(RuntimeError):
        getattr(backend, f"{name}_reset")()
    assert engine.enabled == {9}  # the pins go off even if the reset fails
    engine.enabled = {*pins, 9}
    protocol.broken = False
    getattr(backend, f"{name}_reset")()
    assert engine.enabled == {9}  # and are tried again after a failure
    writes = engine.writes
    getattr(backend, f"{name}_reset")()
    assert engine.writes == writes


def test_moving_a_protocol_switches_off_the_old_pin(hw) -> None:
    backend, engine, _ = hw
    backend.uart_configure(tx_idx=0, **UART)
    engine.enabled = {0}
    backend.uart_configure(tx_idx=1, **UART)
    assert engine.enabled == set()


def test_pins_that_will_not_switch_off_are_retried(hw) -> None:
    backend, engine, _ = hw
    backend.uart_configure(tx_idx=0, **UART)
    engine.enabled, engine.broken = {0}, {"enableSet"}
    with pytest.raises(RuntimeError):
        backend.uart_reset()
    engine.broken = set()
    backend.uart_reset()
    assert engine.enabled == set()


def test_one_stuck_pin_does_not_keep_the_others_on(hw, monkeypatch) -> None:
    backend, engine, protocol = hw
    backend.spi_configure(clk_idx=0, mosi_idx=1, miso_idx=None, cs_idx=3, freq_hz=1e5,
                          mode=0, cs_polarity="active_low", bit_order="msb")
    engine.enabled = {0, 1, 3}
    real = engine.enableSet

    def stuck(bit: int, on: bool) -> None:
        if bit == 0:
            raise ValueError("pin stuck")
        real(bit, on)

    monkeypatch.setattr(engine, "enableSet", stuck)
    protocol.broken = True
    with pytest.raises(RuntimeError, match="reset failed"):  # the first error, not the last
        backend.spi_reset()
    assert engine.enabled == {0}


def test_i2c_sniffing_does_not_claim_to_drive_its_pins(hw) -> None:
    """The next I2C setup would switch off whatever uses those pins by then."""
    backend, engine, _ = hw
    backend.i2c_configure(scl_pin_idx=0, sda_pin_idx=1, rate_hz=1e5, stretch=True, timeout_s=0.1)
    backend.i2c_spy_start()
    backend.i2c_spy_stop()
    engine.enabled = {0}
    backend.i2c_reset()
    assert engine.enabled == {0}


def test_receive_only_uart_leaves_a_running_pattern_alone(hw) -> None:
    backend, engine, _ = hw
    backend.pattern_configure(bit_idx=0, **CLOCK)
    backend.pattern_start(0)
    backend.uart_configure(**{**UART, "tx_idx": None, "rx_idx": 1})
    backend.uart_reset()
    assert engine.driven() == {0}
