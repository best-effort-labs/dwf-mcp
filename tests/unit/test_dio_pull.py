from __future__ import annotations

from pathlib import Path

import pytest

from dwf_mcp.allocator import PinAllocator
from dwf_mcp.artifacts import ArtifactWriter
from dwf_mcp.backends.fake import FakeBackend, make_dd_device
from dwf_mcp.device import DwfDevice
from dwf_mcp.instruments.dio import DIO
from dwf_mcp.policy import SafetyPolicy


@pytest.fixture
def dd_device(tmp_path: Path) -> DwfDevice:
    d = DwfDevice(
        backend=FakeBackend(devices=[make_dd_device()]),
        policy=SafetyPolicy(),
        allocator=PinAllocator(),
        workspace=tmp_path,
        idle_timeout_s=60,
    )
    d.open(serial="DD-0001")
    return d


@pytest.fixture
def dd_dio(dd_device: DwfDevice, tmp_path: Path) -> DIO:
    return DIO(device=dd_device, artifacts=ArtifactWriter(workspace=tmp_path))


def test_set_pull_dio_per_pin_rmw(dd_dio: DIO) -> None:
    dd_dio.set_pull("dio24", "up")
    dd_dio.set_pull("dio25", "down")
    be: FakeBackend = dd_dio.device.backend  # type: ignore[assignment]
    assert be.pull_up_mask & 0b1       # dio24 -> bit0 up
    assert be.pull_down_mask & 0b10    # dio25 -> bit1 down


def test_set_pull_din_is_bank_global(dd_dio: DIO) -> None:
    out = dd_dio.set_pull("din5", "up")
    assert out["scope"] == "din_bank"


def test_set_pull_none_clears(dd_dio: DIO) -> None:
    dd_dio.set_pull("dio24", "up")
    dd_dio.set_pull("dio24", "none")
    be: FakeBackend = dd_dio.device.backend  # type: ignore[assignment]
    assert not (be.pull_up_mask & 0b1)


def test_set_pull_returns_pin_scope_for_dio(dd_dio: DIO) -> None:
    result = dd_dio.set_pull("dio24", "up")
    assert result["scope"] == "pin"
    assert result["pin"] == "dio24"
    assert result["mode"] == "up"


def test_set_pull_not_supported_raises(tmp_path: Path) -> None:
    """set_pull raises ValueError on a device that does not support pull."""
    from dwf_mcp.backends.fake import make_fake_device
    device = DwfDevice(
        backend=FakeBackend(devices=[make_fake_device()]),
        policy=SafetyPolicy(),
        allocator=PinAllocator(),
        workspace=tmp_path,
        idle_timeout_s=60,
    )
    device.open()
    dio = DIO(device=device, artifacts=ArtifactWriter(workspace=tmp_path))
    with pytest.raises(ValueError, match="pull not supported"):
        dio.set_pull("dio0", "up")


def test_set_pull_rmw_preserves_other_bits(dd_dio: DIO) -> None:
    """Setting pull on dio25 must not disturb the dio24 state already set."""
    dd_dio.set_pull("dio24", "up")
    dd_dio.set_pull("dio25", "up")
    be: FakeBackend = dd_dio.device.backend  # type: ignore[assignment]
    assert be.pull_up_mask & 0b1   # dio24 still up
    assert be.pull_up_mask & 0b10  # dio25 up too


def test_set_pull_din_stores_mode(dd_dio: DIO) -> None:
    dd_dio.set_pull("din5", "down")
    be: FakeBackend = dd_dio.device.backend  # type: ignore[assignment]
    assert be.din_pull == "down"


def test_set_pull_keeper_sets_both_masks(dd_dio: DIO) -> None:
    """Keeper (bus-hold) asserts both pull-up and pull-down on the pin's bit."""
    out = dd_dio.set_pull("dio24", "keeper")
    be: FakeBackend = dd_dio.device.backend  # type: ignore[assignment]
    assert be.pull_up_mask & 0b1
    assert be.pull_down_mask & 0b1
    assert out["mode"] == "keeper" and out["scope"] == "pin"


def test_set_pull_none_clears_keeper(dd_dio: DIO) -> None:
    dd_dio.set_pull("dio24", "keeper")
    dd_dio.set_pull("dio24", "none")
    be: FakeBackend = dd_dio.device.backend  # type: ignore[assignment]
    assert not (be.pull_up_mask & 0b1)
    assert not (be.pull_down_mask & 0b1)


def test_set_pull_keeper_rejected_on_din_bank(dd_dio: DIO) -> None:
    """The DIN bank pull is the DINPP scalar (down/none/up) — keeper isn't available."""
    with pytest.raises(ValueError, match="keeper.*not supported.*DIN"):
        dd_dio.set_pull("din5", "keeper")


# --- bank-global pull (ADP2230): one pull setting for the whole DIO bank ---

@pytest.fixture
def bank_global_dio(tmp_path: Path) -> DIO:
    from dwf_mcp.backend import DeviceInfo
    info = DeviceInfo(
        serial="ADP", model="Analog Discovery Pro 2230", firmware="x",
        sample_rate_max_hz=1e8, dio_count=16, analog_in_channels=2,
        analog_out_channels=3, devid=14,
        dio_pull_supported=True, dio_pull_bank_global=True,
    )
    d = DwfDevice(
        backend=FakeBackend(devices=[info]), policy=SafetyPolicy(),
        allocator=PinAllocator(), workspace=tmp_path, idle_timeout_s=60,
    )
    d.open(serial="ADP")
    return DIO(device=d, artifacts=ArtifactWriter(workspace=tmp_path))


def test_bank_global_sets_whole_bank_and_reports_scope(bank_global_dio: DIO) -> None:
    out = bank_global_dio.set_pull("dio0", "up")
    be: FakeBackend = bank_global_dio.device.backend  # type: ignore[assignment]
    assert be.pull_up_mask == 0xFFFF and be.pull_down_mask == 0
    assert out["scope"] == "bank"


def test_bank_global_switch_does_not_accumulate(bank_global_dio: DIO) -> None:
    """The bug this fixes: up then down must NOT leave the up still set bank-wide."""
    bank_global_dio.set_pull("dio0", "up")
    bank_global_dio.set_pull("dio1", "down")
    be: FakeBackend = bank_global_dio.device.backend  # type: ignore[assignment]
    assert be.pull_up_mask == 0 and be.pull_down_mask == 0xFFFF


def test_bank_global_keeper_and_none(bank_global_dio: DIO) -> None:
    bank_global_dio.set_pull("dio0", "keeper")
    be: FakeBackend = bank_global_dio.device.backend  # type: ignore[assignment]
    assert be.pull_up_mask == 0xFFFF and be.pull_down_mask == 0xFFFF
    bank_global_dio.set_pull("dio0", "none")
    assert be.pull_up_mask == 0 and be.pull_down_mask == 0


# --- pulls survive a close, and the SDK skips a write that matches what it assumes ---

class PullIO:
    """Like libdwf on the AD3: a new session assumes no pull and skips unchanged writes."""

    def __init__(self, on_device: tuple[int, int]) -> None:
        self.assumed = (0, 0)
        self.on_device = on_device

    def pullGet(self) -> tuple[int, int]:
        return self.assumed

    def pullSet(self, up: int, down: int) -> None:
        if (up, down) != self.assumed:
            self.assumed = self.on_device = (up, down)


@pytest.mark.parametrize("bank_global", [True, False])
@pytest.mark.parametrize("left_on", [(0xFFFF, 0), (0, 0xFFFF), (0xFFFF, 0xFFFF)])
def test_none_clears_a_pull_left_by_an_earlier_session(
    bank_global: bool, left_on: tuple[int, int]
) -> None:
    from types import SimpleNamespace

    from dwf_mcp.backends.pydwf_backend import PydwfBackend
    io = PullIO(left_on)
    backend = PydwfBackend()
    backend._device = SimpleNamespace(digitalIO=io)
    backend._info = SimpleNamespace(  # type: ignore[assignment]
        dio_pull_bank_global=bank_global, dio_count=16)
    backend.dio_pull_set(bit_idx=0, mode="none")
    assert io.on_device == (0, 0)


def test_a_second_none_does_not_pulse_the_pins() -> None:
    from types import SimpleNamespace

    from dwf_mcp.backends.pydwf_backend import PydwfBackend
    writes: list[tuple[int, int]] = []
    backend = PydwfBackend()
    backend._device = SimpleNamespace(digitalIO=SimpleNamespace(
        pullGet=lambda: (0, 0), pullSet=lambda up, down: writes.append((up, down))))
    backend.dio_pull_set(bit_idx=0, mode="up")
    backend.dio_pull_set(bit_idx=0, mode="none")
    backend.dio_pull_set(bit_idx=0, mode="none")
    assert writes == [(1, 0), (0, 0), (0, 0)]


def test_release_switches_pulls_off(dd_dio: DIO, bank_global_dio: DIO) -> None:
    for dio, pins in ((dd_dio, ("dio24", "dio25")), (bank_global_dio, ("dio0", "dio1"))):
        for pin in pins:
            dio.set_pull(pin, "keeper")
        assert dio.is_driving()
        dio.release()
        be: FakeBackend = dio.device.backend  # type: ignore[assignment]
        assert (be.pull_up_mask, be.pull_down_mask) == (0, 0)
        assert not dio.is_driving()


def test_none_on_any_pin_ends_a_bank_wide_pull(bank_global_dio: DIO) -> None:
    bank_global_dio.set_pull("dio0", "up")
    bank_global_dio.set_pull("dio1", "none")
    assert not bank_global_dio.is_driving()


def test_failed_switch_off_is_reported_and_retried(
    dd_dio: DIO, monkeypatch: pytest.MonkeyPatch
) -> None:
    dd_dio.set_pull("dio24", "up")
    be: FakeBackend = dd_dio.device.backend  # type: ignore[assignment]
    with monkeypatch.context() as m:
        m.setattr(be, "dio_pull_set", lambda **_: (_ for _ in ()).throw(RuntimeError("usb")))
        with pytest.raises(RuntimeError):
            dd_dio.release()
    assert dd_dio.is_driving()
    dd_dio.release()
    assert be.pull_up_mask == 0 and not dd_dio.is_driving()


def test_a_none_that_fails_is_retried_on_release(
    dd_dio: DIO, monkeypatch: pytest.MonkeyPatch
) -> None:
    be: FakeBackend = dd_dio.device.backend  # type: ignore[assignment]

    def fail_halfway(**_: object) -> None:
        be.pull_up_mask = 1
        raise RuntimeError("usb")

    with monkeypatch.context() as m:
        m.setattr(be, "dio_pull_set", fail_halfway)
        with pytest.raises(RuntimeError):
            dd_dio.set_pull("dio24", "none")
    dd_dio.release()
    assert be.pull_up_mask == 0
