from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from dwf_mcp.allocator import PinAllocationError, PinAllocator
from dwf_mcp.artifacts import ArtifactWriter
from dwf_mcp.backends.fake import FakeBackend
from dwf_mcp.device import DwfDevice
from dwf_mcp.devices.ad3 import AD3_RESOURCE_GROUPS
from dwf_mcp.instrument import InstrumentNotConfigured
from dwf_mcp.instruments.i2c import I2C
from dwf_mcp.policy import SafetyPolicy


@pytest.fixture
def device(tmp_path: Path) -> DwfDevice:
    return DwfDevice(
        backend=FakeBackend(),
        policy=SafetyPolicy(),
        allocator=PinAllocator(resource_groups=AD3_RESOURCE_GROUPS),
        workspace=tmp_path,
        idle_timeout_s=60,
    )


@pytest.fixture
def i2c(device: DwfDevice, tmp_path: Path) -> I2C:
    device.open()
    return I2C(device=device, artifacts=ArtifactWriter(workspace=tmp_path))


def test_configure_claims_dio_pins(i2c: I2C) -> None:
    i2c.configure(sda_pin="dio0", scl_pin="dio1", clock_hz=100_000)
    assert i2c.device.allocator.claimed_pins() == {
        "i2c_engine": "i2c", "dio0": "i2c", "dio1": "i2c"}


def test_configure_rejects_conflicting_pins(i2c: I2C) -> None:
    i2c.device.allocator.claim("uart", ["dio0"])
    with pytest.raises(PinAllocationError):
        i2c.configure(sda_pin="dio0", scl_pin="dio1", clock_hz=100_000)


def test_reconfigure_swaps_pins(i2c: I2C) -> None:
    i2c.configure(sda_pin="dio0", scl_pin="dio1", clock_hz=100_000)
    i2c.configure(sda_pin="dio4", scl_pin="dio5", clock_hz=400_000)
    assert i2c.device.allocator.claimed_pins() == {
        "i2c_engine": "i2c", "dio4": "i2c", "dio5": "i2c"}


def test_write_without_configure_raises(i2c: I2C) -> None:
    with pytest.raises(InstrumentNotConfigured):
        i2c.write(address=0x50, data=b"\x00")


def test_write_returns_ack_status(i2c: I2C) -> None:
    i2c.device.backend.set_i2c_acks({0x50: True})  # type: ignore[attr-defined]
    i2c.configure(sda_pin="dio0", scl_pin="dio1", clock_hz=100_000)
    result = i2c.write(address=0x50, data=b"\x00\x01")
    assert result == {"address": 0x50, "ack": True, "nak_count": 0}


def test_read_returns_bytes_hex(i2c: I2C) -> None:
    i2c.device.backend.set_i2c_reads({0x50: b"\xde\xad"})  # type: ignore[attr-defined]
    i2c.configure(sda_pin="dio0", scl_pin="dio1", clock_hz=100_000)
    result = i2c.read(address=0x50, length=2)
    assert result == {"address": 0x50, "ack": True, "nak_count": 0,
                      "data_hex": "dead", "data": [0xde, 0xad]}


def test_write_read_combined(i2c: I2C) -> None:
    i2c.device.backend.set_i2c_reads({0x50: b"\x01\x02\x03"})  # type: ignore[attr-defined]
    i2c.configure(sda_pin="dio0", scl_pin="dio1", clock_hz=100_000)
    result = i2c.write_read(address=0x50, write=[0x10], read_length=3)
    assert result["data_hex"] == "010203"


def test_scan_returns_acked_addresses(i2c: I2C) -> None:
    i2c.device.backend.set_i2c_acks({0x20: True, 0x50: True})  # type: ignore[attr-defined]
    i2c.configure(sda_pin="dio0", scl_pin="dio1", clock_hz=100_000)
    result = i2c.scan()
    assert result["found"] == [0x20, 0x50]
    assert result["count"] == 2
    calls = i2c.device.backend.i2c_calls  # type: ignore[attr-defined]
    probes = [args for name, args in calls if name == "write"]
    assert [p["address"] for p in probes] == list(range(0x08, 0x78))
    assert all(p["data"] == b"" for p in probes), "scan must not send data bytes to devices"


def test_release_clears_pins(i2c: I2C) -> None:
    i2c.configure(sda_pin="dio0", scl_pin="dio1", clock_hz=100_000)
    i2c.release()
    assert i2c.device.allocator.claimed_pins() == {}


def test_pullups_switch_on_and_off_again(i2c: I2C) -> None:
    backend = i2c.device.backend
    pins = {"sda_pin": "dio0", "scl_pin": "dio1", "clock_hz": 100_000}
    i2c.device._info = replace(i2c.device._info, dio_pull_supported=True)
    i2c.configure(**pins, pullups=True)
    assert backend.pull_up_mask == 0b11
    i2c.configure(**pins)
    assert backend.pull_up_mask == 0
    i2c.configure(**pins, pullups=True)
    i2c.release()
    assert backend.pull_up_mask == 0


def test_failed_pullup_setup_is_undone(i2c: I2C, monkeypatch: pytest.MonkeyPatch) -> None:
    backend, allocator = i2c.device.backend, i2c.device.allocator
    pull_set, broken = backend.dio_pull_set, {"up"}

    def flaky(bit_idx: int, mode: str) -> None:
        if mode in broken and bit_idx == 1:
            raise RuntimeError("SDK call failed")
        pull_set(bit_idx=bit_idx, mode=mode)

    monkeypatch.setattr(backend, "dio_pull_set", flaky)
    i2c.device._info = replace(i2c.device._info, dio_pull_supported=True)
    config = {"sda_pin": "dio0", "scl_pin": "dio1", "clock_hz": 100_000, "pullups": True}
    with pytest.raises(RuntimeError):
        i2c.configure(**config)
    assert (backend.pull_up_mask, allocator.claimed_pins()) == (0, {})

    broken.clear()
    i2c.configure(**config)
    broken.add("none")
    with pytest.raises(RuntimeError):
        i2c.release()
    assert "dio1" in allocator.claimed_pins()  # still pulled up, so still in use
    broken.clear()
    i2c.release()
    assert (backend.pull_up_mask, allocator.claimed_pins()) == (0, {})


def test_pullups_refused_where_the_device_has_none(i2c: I2C) -> None:
    with pytest.raises(ValueError, match="pull-up resistors"):
        i2c.configure(sda_pin="dio0", scl_pin="dio1", clock_hz=100_000, pullups=True)
    assert i2c.device.allocator.claimed_pins() == {}


def test_engine_conflict_blocks_second_instrument(i2c: I2C) -> None:
    """Once i2c claims the i2c_engine virtual pin, no other instrument may claim it."""
    i2c.configure(sda_pin="dio0", scl_pin="dio1", clock_hz=100_000)
    with pytest.raises(PinAllocationError):
        i2c.device.allocator.claim("another_instrument", ["i2c_engine", "dio5", "dio6"])


def test_configure_backend_failure_releases_pins(i2c: I2C, monkeypatch) -> None:
    """If a backend call raises mid-configure, the pin claim must be rolled back
    and the instrument must remain unconfigured.

    Tests the partial-failure pattern from Scope/Supply, now in I2C.
    """
    backend = i2c.device.backend
    def boom_i2c_configure(**kwargs):
        raise RuntimeError("backend on fire")
    monkeypatch.setattr(backend, "i2c_configure", boom_i2c_configure)
    with pytest.raises(RuntimeError):
        i2c.configure(sda_pin="dio0", scl_pin="dio1", clock_hz=100_000)
    assert i2c.device.allocator.claimed_pins() == {}
    assert i2c._configured is False  # noqa: SLF001


def test_read_from_a_missing_device_returns_no_data(i2c: I2C) -> None:
    """The engine fills the buffer with 0xFF either way, which looks like real data."""
    i2c.device.backend.set_i2c_reads({0x50: b"\x01"})  # type: ignore[attr-defined]
    i2c.configure(sda_pin="dio0", scl_pin="dio1", clock_hz=100_000)
    assert i2c.read(address=0x50, length=1)["ack"] is True
    for result in (i2c.read(address=0x51, length=1),
                   i2c.write_read(address=0x51, write=[0], read_length=1)):
        assert result["ack"] is False and result["nak_count"] == 1
        assert result["data"] == [] and result["data_hex"] == ""
