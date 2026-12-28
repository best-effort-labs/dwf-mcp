"""PydwfBackend must follow the SDK's own codes (WaveForms SDK Reference Manual)."""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from pydwf import DwfTriggerSource

from dwf_mcp.allocator import PinAllocationError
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
    backend = backend_with(can=Engine(rx=[None, frame]))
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


class SharedInput:
    """DigitalIn as the AD3 has it: each user takes it from the last one."""

    def __init__(self) -> None:
        self.owner: str | None = None
        self.trigger: Any = None
        lib = SimpleNamespace
        self.digitalIn = Engine(internalClockInfo=[100e6] * 20)
        self.digitalIn.reset = lambda: self.take("logic")
        self.digitalIn.triggerSourceSet = lambda source: setattr(self, "trigger", source)
        self.digitalOut = Engine()
        self.protocol = lib(
            uart=self.receiver("uart", (b"\x07", 0)),
            can=self.receiver("can", (1, False, False, b"\x07", 1)),
            i2c=lib(read=lambda *a: self.take("i2c") or (0, [1])),
            spi=lib(write=lambda *a: self.take("spi")),
        )

    def take(self, owner: str) -> None:
        self.owner, self.trigger = owner, None

    def receiver(self, name: str, received: tuple[Any, ...]) -> Engine:
        engine = Engine()
        silence = (b"", 0) if name == "uart" else (0, False, False, b"", 0)

        def rx(size: int = 8) -> tuple[Any, ...]:
            if size == 0:
                self.take(name)
            return received if self.owner == name and size else silence
        engine.rx = rx
        return engine


def _receive(backend: PydwfBackend, name: str) -> bytes:
    if name == "uart":
        return backend.uart_read(1, timeout_s=0.02)[0]
    return backend.can_receive(timeout_s=0.02)[1]


@pytest.mark.parametrize("name", ["uart", "can"])
def test_reception_survives_other_users_of_the_input(name: str) -> None:
    backend = PydwfBackend()
    backend._device = SharedInput()  # noqa: SLF001
    if name == "uart":
        backend.uart_configure(baud_rate=9600, tx_idx=0, rx_idx=1, data_bits=8,
                               parity="none", stop_bits=1)
    else:
        backend.can_configure(tx_idx=0, rx_idx=1, bit_rate=125_000)
    assert _receive(backend, name) == b"\x07"
    for use in (
        lambda: backend.logic_configure(pin_mask=1, sample_rate_hz=1e6, buffer_size=64),
        lambda: backend.i2c_read(address=1, length=1),
        lambda: backend.spi_write(b"\x01", assert_cs=False),
    ):
        use()
        assert _receive(backend, name) == b"\x07"

    backend.logic_record_configure(pin_mask=1, sample_rate_hz=1e6, duration_s=1)
    backend.logic_record_arm()
    with pytest.raises(PinAllocationError, match="Stop the recording"):
        _receive(backend, name)
    if name == "uart":
        backend.uart_write(b"\x01")
    else:
        backend.can_send(1, b"\x01", False)
    assert backend._device.owner == "logic"  # noqa: SLF001  (sending leaves it recording)
    backend.logic_record_stop()
    assert _receive(backend, name) == b"\x07"


def test_logic_capture_takes_the_input_back_with_its_trigger() -> None:
    backend = PydwfBackend()
    shared = backend._device = SharedInput()  # noqa: SLF001
    backend.logic_configure(pin_mask=1, sample_rate_hz=1e6, buffer_size=64)
    backend.logic_set_trigger("detector_digital_in", 0, None, "Rising", 0.0, 1.0)
    trigger = shared.trigger
    backend.i2c_read(address=1, length=1)
    backend.logic_arm()
    assert (shared.owner, shared.trigger) == ("logic", trigger)
    backend.logic_configure(pin_mask=1, sample_rate_hz=1e6, buffer_size=64)
    backend.i2c_read(address=1, length=1)
    backend.logic_arm()
    assert shared.trigger is None  # a new configure drops the old trigger


def test_i2c_transfers_leave_other_transmit_pins_idle() -> None:
    """An I2C transfer stops driving them, and a low line garbles the next message."""
    uart, can, i2c = Engine(), Engine(), Engine(write=[0, 0])
    backend = backend_with(uart=uart, can=can, i2c=i2c)
    backend.uart_configure(baud_rate=9600, tx_idx=0, rx_idx=None, data_bits=8,
                           parity="none", stop_bits=1)
    backend.can_configure(tx_idx=2, rx_idx=3, bit_rate=125_000)
    uart.calls.clear()
    can.calls.clear()
    backend.i2c_write(address=1, data=b"")
    assert uart.calls == [("tx", (b"",))]
    assert can.calls == [("tx", (-1, False, False, b""))]
    backend.uart_reset()  # released pins must stay off
    uart.calls.clear()
    backend.i2c_write(address=1, data=b"")
    assert uart.calls == []


def test_scope_configure_drops_the_old_trigger() -> None:
    ain = Engine()
    backend = PydwfBackend()
    backend._device = SimpleNamespace(analogIn=ain)  # noqa: SLF001
    backend.scope_set_acquisition(sample_rate_hz=1e6, buffer_size=64, mode="Single")
    assert ("triggerSourceSet", (DwfTriggerSource.None_,)) in ain.calls


def _raise(*_: Any) -> None:
    raise RuntimeError("SDK call failed")


def _uart_beside_logic() -> tuple[PydwfBackend, SharedInput]:
    backend = PydwfBackend()
    shared = backend._device = SharedInput()  # noqa: SLF001
    backend.uart_configure(baud_rate=9600, tx_idx=None, rx_idx=1, data_bits=8,
                           parity="none", stop_bits=1)
    return backend, shared


@pytest.mark.parametrize("setup", ["logic_configure", "logic_record_configure"])
def test_reception_restarts_after_a_failed_logic_setup(setup: str) -> None:
    backend, shared = _uart_beside_logic()
    shared.digitalIn.dividerSet = _raise
    last = {"buffer_size": 64} if setup == "logic_configure" else {"duration_s": 1}
    with pytest.raises(RuntimeError):
        getattr(backend, setup)(pin_mask=1, sample_rate_hz=1e6, **last)
    assert _receive(backend, "uart") == b"\x07"


def test_reception_restarts_if_the_recording_never_started() -> None:
    backend, _ = _uart_beside_logic()
    backend.logic_record_configure(pin_mask=1, sample_rate_hz=1e6, duration_s=1)
    assert _receive(backend, "uart") == b"\x07"  # opening the output file failed, say


def test_failed_trigger_setup_is_not_forgotten() -> None:
    backend, shared = _uart_beside_logic()
    backend.logic_configure(pin_mask=1, sample_rate_hz=1e6, buffer_size=64)
    backend.logic_set_trigger("detector_digital_in", 0, None, "Rising", 0.0, 1.0)
    trigger, trigger_set = shared.trigger, shared.digitalIn.triggerSourceSet
    shared.digitalIn.triggerSourceSet = _raise
    with pytest.raises(RuntimeError):
        backend.logic_set_trigger("external1", None, None, None, 0.0, 1.0)
    with pytest.raises(RuntimeError):
        backend.logic_arm()
    shared.digitalIn.triggerSourceSet = trigger_set
    backend.logic_arm()
    assert shared.trigger == trigger


def test_cancelled_restart_leaves_the_right_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    backend, _ = _uart_beside_logic()
    backend.can_configure(tx_idx=2, rx_idx=3, bit_rate=125_000)
    with monkeypatch.context() as patch:
        patch.setattr("dwf_mcp.backends.pydwf_backend.wait_for_hardware", _raise)
        with pytest.raises(RuntimeError):
            backend.uart_read(1, timeout_s=0.02)
    assert _receive(backend, "can") == b"\x07"


def test_one_failed_idle_restore_does_not_stop_the_other() -> None:
    uart, can = Engine(), Engine()
    backend = backend_with(uart=uart, can=can, i2c=Engine(write=[0]))
    backend.uart_configure(baud_rate=9600, tx_idx=0, rx_idx=None, data_bits=8,
                           parity="none", stop_bits=1)
    backend.can_configure(tx_idx=2, rx_idx=3, bit_rate=125_000)
    for broken, other in ((uart, can), (can, uart)):
        broken.tx = _raise
        other.calls.clear()
        with pytest.raises(RuntimeError):
            backend.i2c_write(address=1, data=b"")
        assert [name for name, _ in other.calls] == ["tx"]
        del broken.tx
