"""Pattern (DigitalOut) instrument. Per-pin accumulating claim model."""
from __future__ import annotations

import contextlib
import logging
from typing import Any, ClassVar

from dwf_mcp.artifacts import ArtifactWriter
from dwf_mcp.device import DwfDevice
from dwf_mcp.instrument import Instrument, InstrumentNotConfigured

log = logging.getLogger(__name__)

_Set = set

_VALID_FUNCTIONS = frozenset({"Pulse", "Clock", "Random", "Custom"})
_VALID_IDLE = frozenset({"low", "high", "hiz"})

PATTERN_CONFIGURE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["pin", "function", "frequency_hz", "duty", "idle_state"],
    "properties": {
        "pin": {"type": "string", "pattern": "^(din|dio)\\d+$"},
        "function": {"type": "string", "enum": sorted(_VALID_FUNCTIONS)},
        "frequency_hz": {"type": "number", "minimum": 0.0},
        "duty": {"type": "number", "minimum": 0.0, "maximum": 1.0},
        "idle_state": {"type": "string", "enum": sorted(_VALID_IDLE)},
    },
}

PATTERN_PIN_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["pin"],
    "properties": {"pin": {"type": "string", "pattern": "^(din|dio)\\d+$"}},
}


class Pattern(Instrument):
    name = "pattern"
    tools: ClassVar[dict[str, tuple[str, dict[str, Any]]]] = {
        "configure": ("configure", PATTERN_CONFIGURE_SCHEMA),
        "start":     ("start",     PATTERN_PIN_SCHEMA),
        "stop":      ("stop",      PATTERN_PIN_SCHEMA),
    }

    def __init__(self, device: DwfDevice, artifacts: ArtifactWriter) -> None:
        self.device = device
        self.artifacts = artifacts
        self._configured_pins: _Set[str] = set()
        self._running_pins: _Set[str] = set()
        # Running pins that would not switch off. Starting any pin restarts
        # the shared engine, so these must be off first.
        self._stuck_pins: _Set[str] = set()

    def _bit(self, pin: str) -> int:
        assert self.device.inventory is not None  # guaranteed by validate_pin
        return self.device.inventory.subsystem_bit(pin, "digitalout")

    def _switch_off(self, pin: str) -> None:
        self._stuck_pins.add(pin)  # until the stop succeeds
        self.device.backend.pattern_stop(bit_idx=self._bit(pin))
        self._running_pins.discard(pin)
        self._stuck_pins.discard(pin)

    def configure(
        self,
        pin: str,
        function: str,
        frequency_hz: float,
        duty: float,
        idle_state: str,
    ) -> dict[str, Any]:
        self.device.validate_output_pin(pin)
        if function not in _VALID_FUNCTIONS:
            raise ValueError(
                f"function must be one of {sorted(_VALID_FUNCTIONS)}, got {function!r}"
            )
        if idle_state not in _VALID_IDLE:
            raise ValueError(f"idle_state must be one of {sorted(_VALID_IDLE)}, got {idle_state!r}")
        self.device.allocator.claim("pattern", sorted(self._configured_pins | {pin}))
        try:
            self.device.backend.pattern_configure(
                bit_idx=self._bit(pin),
                function=function,
                freq_hz=frequency_hz,
                duty=duty,
                idle_state=idle_state,
            )
        except Exception:
            # Nothing reached the hardware, so earlier settings still stand.
            if self._configured_pins:
                self.device.allocator.claim("pattern", sorted(self._configured_pins))
            else:
                self.device.allocator.release("pattern")
            raise
        self._configured_pins.add(pin)
        if pin in self._running_pins:
            self._switch_off(pin)  # the new settings apply from the next start
        return {"configured": True, "pin": pin}

    def start(self, pin: str) -> dict[str, Any]:
        self.device.validate_pin(pin)
        if pin not in self._configured_pins:
            raise InstrumentNotConfigured(
                f"pattern.configure must be called for {pin!r} before start"
            )
        for stuck in sorted(self._stuck_pins):
            self._switch_off(stuck)
        self.device.gate_output("pattern_start", pin=pin, voltage=self.device.current_dio_voltage)
        self._running_pins.add(pin)
        try:
            self.device.backend.pattern_start(bit_idx=self._bit(pin))
        except Exception:
            try:
                self._switch_off(pin)
            except Exception:
                log.exception("pattern pin %s could not be switched off after a failed start", pin)
            raise
        return {"started": True, "pin": pin}

    def stop(self, pin: str) -> dict[str, Any]:
        self.device.validate_pin(pin)
        if pin in self._running_pins:
            self._switch_off(pin)
        return {"stopped": True, "pin": pin}

    def is_driving(self) -> bool:
        return bool(self._running_pins)

    def release(self) -> None:
        with contextlib.ExitStack() as stops:
            for pin in self._running_pins:
                stops.callback(self._switch_off, pin)
        self.device.allocator.release("pattern")
        self._configured_pins.clear()
