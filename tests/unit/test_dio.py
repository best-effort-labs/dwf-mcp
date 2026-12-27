from __future__ import annotations

from pathlib import Path

import pytest

from dwf_mcp.allocator import PinAllocationError, PinAllocator
from dwf_mcp.artifacts import ArtifactWriter
from dwf_mcp.backends.fake import FakeBackend, make_dd_device
from dwf_mcp.device import DwfDevice
from dwf_mcp.devices.ad3 import AD3_RESOURCE_GROUPS
from dwf_mcp.instruments.dio import DIO
from dwf_mcp.policy import SafetyPolicy, SafetyViolation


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
def dio(device: DwfDevice, tmp_path: Path) -> DIO:
    device.open()
    return DIO(device=device, artifacts=ArtifactWriter(workspace=tmp_path))


def test_default_direction_is_in(dio: DIO) -> None:
    assert dio._directions.get("dio0", "in") == "in"


def test_set_direction_does_not_touch_hardware(dio: DIO) -> None:
    dio.set_direction(pin="dio0", direction="out")
    fake: FakeBackend = dio.device.backend  # type: ignore[assignment]
    assert fake.dio_calls == []


def test_set_on_in_pin_raises_before_claim(dio: DIO) -> None:
    # Default direction is "in"; set should raise ValueError before claiming.
    with pytest.raises(ValueError, match="direction"):
        dio.set(pin="dio0", state=1)
    assert dio.device.allocator.claimed_pins() == {}


def test_set_writes_hardware_and_holds_claim(dio: DIO) -> None:
    dio.set_direction(pin="dio0", direction="out")
    dio.set(pin="dio0", state=1)
    assert dio.device.allocator.claimed_pins() == {"dio0": "dio"}
    # Hardware was called.
    fake: FakeBackend = dio.device.backend  # type: ignore[assignment]
    direction_calls = [c for c in fake.dio_calls if c[0] == "set_direction"]
    set_calls = [c for c in fake.dio_calls if c[0] == "set"]
    assert len(direction_calls) == 1
    assert direction_calls[0][1]["output"] is True
    assert len(set_calls) == 1
    assert set_calls[0][1]["state"] is True


def test_set_records_safety_log_entry(dio: DIO) -> None:
    """Driving a DIO pin high enables a hardware output, so it must route through
    gate_output and be recorded in the safety log (the output-enabling invariant)."""
    import json
    dio.set_direction(pin="dio0", direction="out")
    dio.set(pin="dio0", state=1)
    lines = [
        json.loads(line)
        for line in (dio.device.workspace / "dwf-safety.log").read_text().splitlines()
        if line.strip()
    ]
    assert lines[-1]["kind"] == "dio_set"
    assert lines[-1]["rejected"] is False


def test_set_rejected_when_policy_voltage_unsatisfiable(tmp_path: Path) -> None:
    """DIO output is 3.3 V on AD3 hardware. A policy whose voltage cap is below
    the device's operating voltage must reject dio.set."""
    device = DwfDevice(
        backend=FakeBackend(),
        policy=SafetyPolicy(supply_max_voltage_pos=1.8),
        allocator=PinAllocator(resource_groups=AD3_RESOURCE_GROUPS),
        workspace=tmp_path,
        idle_timeout_s=60,
    )
    device.open()
    dio = DIO(device=device, artifacts=ArtifactWriter(workspace=tmp_path))
    dio.set_direction(pin="dio0", direction="out")
    with pytest.raises(SafetyViolation):
        dio.set(pin="dio0", state=1)
    # Rejected before any hardware write, and the claim is released.
    fake: FakeBackend = device.backend  # type: ignore[assignment]
    assert [c for c in fake.dio_calls if c[0] == "set"] == []
    assert device.allocator.claimed_pins() == {}


def test_read_releases_claim(dio: DIO) -> None:
    result = dio.read(pin="dio0")
    assert isinstance(result, dict)
    assert dio.device.allocator.claimed_pins() == {}


def test_set_raises_pin_allocation_error_if_held(dio: DIO) -> None:
    # Claim dio0 from outside.
    dio.device.allocator.claim("scope", ["dio0"])
    dio.set_direction(pin="dio0", direction="out")
    with pytest.raises(PinAllocationError):
        dio.set(pin="dio0", state=1)


# --- Digital Discovery (native pin names) ---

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


def test_dio_native_pin_set_read_roundtrip(dd_dio: DIO) -> None:
    dd_dio.set_direction("dio24", "out")
    assert dd_dio.set("dio24", 1)["state"] == 1
    assert dd_dio.read("dio24")["state"] == 1


def test_dio_set_rejects_input_only_din(dd_dio: DIO) -> None:
    with pytest.raises(ValueError, match="input-only"):
        dd_dio.set_direction("din5", "out")


def test_set_writes_level_before_enabling_the_driver(dio: DIO) -> None:
    """Enabling first would drive the stale (low) level and glitch an active-low line."""
    dio.set_direction(pin="dio3", direction="out")
    dio.set(pin="dio3", state=1)
    calls = [name for name, _ in dio.device.backend.dio_calls]  # type: ignore[attr-defined]
    assert calls == ["set", "set_direction"]


def test_set_direction_in_releases_the_pin(dio: DIO) -> None:
    dio.set_direction(pin="dio3", direction="out")
    dio.set(pin="dio3", state=1)
    dio.set_direction(pin="dio3", direction="in")
    assert dio.device.backend.dio_calls[-2] == (  # type: ignore[attr-defined]
        "set_direction", {"bit_idx": 3, "output": False}
    )
    assert dio.device.allocator.claimed_pins() == {}


def test_output_reads_and_other_pins_preserve_active_drivers(dio: DIO) -> None:
    for pin in ("dio0", "dio1"):
        dio.set_direction(pin, "out")
        dio.set(pin, 1)
    backend = dio.device.backend
    backend.dio_calls.clear()
    assert dio.read("dio0")["direction"] == "out"
    assert dio.read("dio2")["direction"] == "in"
    assert all(kind != "set_direction" for kind, _ in backend.dio_calls)
    with pytest.raises(PinAllocationError):
        dio.device.allocator.claim("uart", ["dio0"])
    dio.set_direction("dio0", "in")
    assert dio.device.allocator.claimed_pins() == {"dio1": "dio"}
    dio.release()
    assert backend.dio_calls[-2] == ("set_direction", {"bit_idx": 1, "output": False})
    assert not dio.device.allocator.claimed_pins()


@pytest.mark.parametrize("how", ["direction", "release"])
def test_releasing_a_high_pin_clears_its_level_after_the_driver_is_off(dio: DIO, how: str) -> None:
    """A level left high stops the I2C engine from pulling the pin low (seen on an AD3)."""
    dio.set_direction("dio3", "out")
    dio.set("dio3", 1)
    backend = dio.device.backend
    backend.dio_calls.clear()  # type: ignore[attr-defined]
    if how == "direction":
        dio.set_direction("dio3", "in")
    else:
        dio.release()
    assert backend.dio_calls == [  # type: ignore[attr-defined]
        ("set_direction", {"bit_idx": 3, "output": False}),
        ("set", {"bit_idx": 3, "state": False}),
    ]
