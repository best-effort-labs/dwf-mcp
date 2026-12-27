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
        # One engine drives every enabled pin, including any configured after the start.
        self._engine_on = False
        # Pins left enabled by a failed setup. The engine start would drive them too.
        self._stuck_pins: _Set[str] = set()

    def _bit(self, pin: str) -> int:
        assert self.device.inventory is not None  # guaranteed by validate_pin
        return self.device.inventory.subsystem_bit(pin, "digitalout")

    def _sync_claims(self) -> None:
        pins = self._configured_pins | self._stuck_pins
        if pins:
            self.device.allocator.claim("pattern", sorted(pins))
        else:
            self.device.allocator.release("pattern")

    def _disable_stuck_pins(self) -> None:
        try:
            for pin in sorted(self._stuck_pins):
                if self._engine_on and not self._configured_pins:
                    # Nothing left to run, and a later configure would drive at once.
                    self.device.backend.pattern_stop(bit_idx=self._bit(pin))
                    self._engine_on = False
                else:
                    self.device.backend.pattern_disable(bit_idx=self._bit(pin))
                self._stuck_pins.discard(pin)
        finally:
            self._sync_claims()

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
        bit_idx = self._bit(pin)
        self.device.allocator.claim(
            "pattern", sorted(self._configured_pins | self._stuck_pins | {pin})
        )
        was_configured = pin in self._configured_pins
        self._configured_pins.discard(pin)
        try:
            self.device.backend.pattern_configure(
                bit_idx=bit_idx,
                function=function,
                freq_hz=frequency_hz,
                duty=duty,
                idle_state=idle_state,
            )
        except ValueError:
            # The backend checks the settings before its first write, so nothing changed.
            if was_configured:
                self._configured_pins.add(pin)
            self._sync_claims()
            raise
        except Exception:
            # The pin may be enabled with half its settings, so do not keep using it.
            self._stuck_pins.add(pin)
            try:
                self._disable_stuck_pins()
            except Exception:
                log.exception("pattern pin %s could not be disabled after a failed setup", pin)
            raise
        self._stuck_pins.discard(pin)
        self._configured_pins.add(pin)
        return {"configured": True, "pin": pin}

    def start(self, pin: str) -> dict[str, Any]:
        self.device.validate_pin(pin)
        if pin not in self._configured_pins:
            raise InstrumentNotConfigured(
                f"pattern.configure must be called for {pin!r} before start"
            )
        self._disable_stuck_pins()
        self.device.gate_output("pattern_start", pin=pin, voltage=self.device.current_dio_voltage)
        bit_idx = self._bit(pin)
        # Treat an ambiguous SDK start failure as potentially running.
        self._engine_on = True
        self.device.backend.pattern_start(bit_idx=bit_idx)
        return {"started": True, "pin": pin}

    def stop(self, pin: str) -> dict[str, Any]:
        self.device.validate_pin(pin)
        bit_idx = self._bit(pin)
        self.device.backend.pattern_stop(bit_idx=bit_idx)
        self._engine_on = False
        if pin in self._stuck_pins:
            self._stuck_pins.discard(pin)
            self._sync_claims()
        return {"stopped": True, "pin": pin}

    def is_driving(self) -> bool:
        return bool(self._stuck_pins) or (self._engine_on and bool(self._configured_pins))

    def release(self) -> None:
        with contextlib.ExitStack() as stops:
            for pin in self._configured_pins | self._stuck_pins:
                stops.callback(self.stop, pin)
        self.device.allocator.release("pattern")
        self._configured_pins.clear()
        self._stuck_pins.clear()
