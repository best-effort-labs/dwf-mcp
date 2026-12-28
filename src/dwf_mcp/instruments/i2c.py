"""I2C active-master instrument. Wraps pydwf.ProtocolI2C via the DwfBackend seam."""
from __future__ import annotations

from contextlib import ExitStack
from typing import Any, ClassVar

from dwf_mcp.artifacts import ArtifactWriter
from dwf_mcp.device import DwfDevice
from dwf_mcp.instrument import Instrument, InstrumentNotConfigured
from dwf_mcp.pin_utils import dio_index as _dio_index
from dwf_mcp.worker import wait_for_hardware

I2C_CONFIGURE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["sda_pin", "scl_pin", "clock_hz"],
    "properties": {
        "sda_pin": {"type": "string", "pattern": "^dio[0-9]+$"},
        "scl_pin": {"type": "string", "pattern": "^dio[0-9]+$"},
        "clock_hz": {"type": "number", "minimum": 100, "maximum": 1_000_000},
        "pullups": {"type": "boolean", "default": False},
        "timeout_s": {"type": "number", "minimum": 0.0, "default": 0.1},
        "stretch": {"type": "boolean", "default": True},
    },
}

I2C_WRITE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["address", "data"],
    "properties": {
        "address": {"type": "integer", "minimum": 0, "maximum": 0x7F},
        "data": {"type": "array", "items": {"type": "integer", "minimum": 0, "maximum": 0xFF}},
    },
}

I2C_READ_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["address", "length"],
    "properties": {
        "address": {"type": "integer", "minimum": 0, "maximum": 0x7F},
        "length": {"type": "integer", "minimum": 1, "maximum": 4096},
    },
}

I2C_WRITE_READ_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["address", "write", "read_length"],
    "properties": {
        "address": {"type": "integer", "minimum": 0, "maximum": 0x7F},
        "write": {"type": "array", "items": {"type": "integer", "minimum": 0, "maximum": 0xFF}},
        "read_length": {"type": "integer", "minimum": 0, "maximum": 4096},
    },
}

I2C_SCAN_SCHEMA: dict[str, Any] = {"type": "object", "properties": {}}


def _to_bytes(data: list[int] | bytes) -> bytes:
    if isinstance(data, bytes):
        return data
    return bytes(data)


class I2C(Instrument):
    name = "i2c"
    tools: ClassVar[dict[str, tuple[str, dict[str, Any]]]] = {
        "configure":  ("configure",  I2C_CONFIGURE_SCHEMA),
        "write":      ("write",      I2C_WRITE_SCHEMA),
        "read":       ("read",       I2C_READ_SCHEMA),
        "write_read": ("write_read", I2C_WRITE_READ_SCHEMA),
        "scan":       ("scan",       I2C_SCAN_SCHEMA),
    }

    def __init__(self, device: DwfDevice, artifacts: ArtifactWriter) -> None:
        self.device = device
        self.artifacts = artifacts
        self._configured = False
        self._sda_pin: str | None = None
        self._scl_pin: str | None = None
        self._clock_hz: float = 0
        self._pulled_bits: list[int] = []  # pull-ups switched on by configure

    def configure(
        self,
        sda_pin: str,
        scl_pin: str,
        clock_hz: float,
        pullups: bool = False,
        timeout_s: float = 0.1,
        stretch: bool = True,
    ) -> dict[str, Any]:
        if sda_pin == scl_pin:
            raise ValueError("sda_pin and scl_pin must be different")
        self.device.validate_pin(sda_pin)
        self.device.validate_pin(scl_pin)
        info = self.device.require_open()
        if pullups and not info.dio_pull_supported:
            raise ValueError(
                f"pullups not supported on {self.device._device_name()}: "
                "add pull-up resistors to the bus"
            )
        sda_idx = _dio_index(sda_pin)
        scl_idx = _dio_index(scl_pin)
        self.device.gate_protocol("i2c.configure", sda_pin, scl_pin)
        prior = self._claimed()
        self.device.allocator.claim("i2c", ["i2c_engine", sda_pin, scl_pin])
        self._configured = False
        self._sda_pin = None
        self._scl_pin = None
        try:
            self._reset()
            self.device.backend.i2c_configure(
                scl_pin_idx=scl_idx, sda_pin_idx=sda_idx,
                rate_hz=clock_hz, stretch=stretch, timeout_s=timeout_s,
            )
            if pullups:
                assert self.device.inventory is not None  # guaranteed by validate_pin
                for pin in (sda_pin, scl_pin):
                    bit = self.device.inventory.subsystem_bit(pin, "digitalio")
                    self._pulled_bits.append(bit)
                    self.device.backend.dio_pull_set(bit_idx=bit, mode="up")
        except Exception:
            self._undo_configure(self._reset, prior)
            raise
        self._configured = True
        self._stuck = False
        self._sda_pin = sda_pin
        self._scl_pin = scl_pin
        self._clock_hz = clock_hz
        result = {"configured": True, "sda_pin": sda_pin, "scl_pin": scl_pin,
                  "clock_hz": clock_hz, "pullups": pullups}
        if pullups and info.dio_pull_bank_global:
            result["note"] = "pull-ups are bank-global on this device; all dio pins are pulled up"
        return result

    def _reset(self) -> None:
        with ExitStack() as steps:  # try both, even if one fails
            steps.callback(self._pullups_off)
            steps.callback(self.device.backend.i2c_reset)

    def _pullups_off(self) -> None:
        while self._pulled_bits:
            self.device.backend.dio_pull_set(bit_idx=self._pulled_bits[-1], mode="none")
            self._pulled_bits.pop()

    def write(self, address: int, data: list[int] | bytes) -> dict[str, Any]:
        self._require_configured()
        self.device.gate_protocol("i2c.write")
        nak = self.device.backend.i2c_write(address=address, data=_to_bytes(data))
        return {"address": address, "ack": nak == 0, "nak_count": nak}

    def read(self, address: int, length: int) -> dict[str, Any]:
        self._require_configured()
        self.device.gate_protocol("i2c.read")
        data, nak = self.device.backend.i2c_read(address=address, length=length)
        return self._read_result(address, data, nak)

    def write_read(
        self, address: int, write: list[int] | bytes, read_length: int
    ) -> dict[str, Any]:
        self._require_configured()
        self.device.gate_protocol("i2c.write_read")
        data, nak = self.device.backend.i2c_write_read(
            address=address, write_data=_to_bytes(write), read_length=read_length,
        )
        return self._read_result(address, data, nak)

    @staticmethod
    def _read_result(address: int, data: bytes, nak: int) -> dict[str, Any]:
        if nak:
            data = b""  # the buffer is filled even if nothing answered
        return {"address": address, "ack": nak == 0, "nak_count": nak,
                "data_hex": data.hex(), "data": list(data)}

    def scan(self) -> dict[str, Any]:
        self._require_configured()
        self.device.gate_protocol("i2c.scan")
        found: list[int] = []
        for addr in range(0x08, 0x78):
            wait_for_hardware(0)
            # Address-only probe: a data byte would change state on simple devices.
            nak = self.device.backend.i2c_write(address=addr, data=b"")
            if nak == 0:
                found.append(addr)
        return {"found": found, "count": len(found)}

    def release(self) -> None:
        if self._configured or self._stuck:
            # If the reset fails, allow no more transfers: they would drive the pins again.
            self._configured, self._stuck = False, True
            self._reset()
        self.device.allocator.release("i2c")
        self._stuck = False
        self._sda_pin = None
        self._scl_pin = None

    def _require_configured(self) -> None:
        if not self._configured:
            raise InstrumentNotConfigured("i2c.configure must be called before any I/O operation")
