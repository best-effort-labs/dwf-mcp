from __future__ import annotations

from typing import Any, ClassVar

from dwf_mcp.artifacts import ArtifactWriter
from dwf_mcp.device import DwfDevice
from dwf_mcp.instrument import Instrument, InstrumentNotConfigured
from dwf_mcp.pin_utils import dio_index as _dio_index

CAN_CONFIGURE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["tx_pin", "rx_pin", "bit_rate"],
    "properties": {
        "tx_pin": {"type": "string", "pattern": "^dio[0-9]+$"},
        "rx_pin": {"type": "string", "pattern": "^dio[0-9]+$"},
        "bit_rate": {"type": "integer", "minimum": 1000, "maximum": 1_000_000},
    },
}

CAN_SEND_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["id", "data"],
    "properties": {
        "id": {"type": "integer", "minimum": 0, "maximum": 0x1FFFFFFF},
        "data": {
            "type": "array",
            "items": {"type": "integer", "minimum": 0, "maximum": 255},
            "maxItems": 8,
        },
        "extended": {"type": "boolean", "default": False},
    },
}

CAN_RECEIVE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "timeout_s": {"type": "number", "minimum": 0.0, "default": 1.0},
    },
}


def can_error_name(code: int) -> str | None:
    """Name a backend CAN error code (0 = good frame)."""
    return {0: None, 2: "bit stuffing", 3: "CRC"}.get(code, f"unknown ({code})")


class CAN(Instrument):
    name = "can"
    tools: ClassVar[dict[str, tuple[str, dict[str, Any]]]] = {
        "configure": ("configure", CAN_CONFIGURE_SCHEMA),
        "send":      ("send",      CAN_SEND_SCHEMA),
        "receive":   ("receive",   CAN_RECEIVE_SCHEMA),
    }

    def __init__(self, device: DwfDevice, artifacts: ArtifactWriter) -> None:
        self.device = device
        self.artifacts = artifacts
        self._configured = False

    def configure(
        self,
        tx_pin: str,
        rx_pin: str,
        bit_rate: int,
    ) -> dict[str, Any]:
        self.device.validate_pin(tx_pin)
        self.device.validate_pin(rx_pin)
        tx_idx = _dio_index(tx_pin)
        rx_idx = _dio_index(rx_pin)
        self.device.gate_protocol("can.configure", tx_pin)
        prior = self._claimed()
        self.device.allocator.claim("can", ["can_engine", tx_pin, rx_pin])
        self._configured = False
        try:
            self.device.backend.can_configure(
                tx_idx=tx_idx, rx_idx=rx_idx, bit_rate=bit_rate,
            )
        except Exception:
            self._undo_configure(self.device.backend.can_reset, prior)
            raise
        self._configured = True
        self._stuck = False
        return {
            "configured": True,
            "tx_pin": tx_pin,
            "rx_pin": rx_pin,
            "bit_rate": bit_rate,
        }

    def send(self, id: int, data: list[int], extended: bool = False) -> dict[str, Any]:
        self._require_configured()
        self.device.gate_protocol("can.send")
        if not extended and id > 0x7FF:
            raise ValueError(
                f"standard CAN ID must be ≤ 0x7FF, got {id:#x}; use extended=True for 29-bit IDs"
            )
        self.device.backend.can_send(id=id, data=bytes(data), extended=extended)
        return {"sent": True}

    def receive(self, timeout_s: float = 1.0) -> dict[str, Any]:
        self._require_configured()
        self.device.gate_protocol("can.receive")
        frame_id, data, extended, code = self.device.backend.can_receive(timeout_s)
        error = can_error_name(code)
        if frame_id is None:
            return {"id": None, "data": [], "data_hex": "", "extended": False,
                    "error": None, "error_count": 0}
        return {
            "id": frame_id,
            "data": list(data),
            "data_hex": data.hex(),
            "extended": extended,
            "error": error,
            "error_count": 1 if error else 0,
        }

    def release(self) -> None:
        if self._configured or self._stuck:
            # If the reset fails, allow no more transfers: they would drive the pins again.
            self._configured, self._stuck = False, True
            self.device.backend.can_reset()
        self.device.allocator.release("can")
        self._stuck = False

    def _require_configured(self) -> None:
        if not self._configured:
            raise InstrumentNotConfigured("can.configure must be called before any I/O operation")
