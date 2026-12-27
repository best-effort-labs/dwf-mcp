"""Supply (AnalogIO) instrument. Safety-gated programmable rails: vpos / vneg."""
from __future__ import annotations

import contextlib
import math
from typing import Any, ClassVar

from dwf_mcp.artifacts import ArtifactWriter
from dwf_mcp.device import DwfDevice
from dwf_mcp.instrument import Instrument, InstrumentNotConfigured

# Alias because this module defines a method named `set` on Supply, which shadows
# the builtin in type annotations resolved from the class body (mypy issue).
_Set = set

_CHANNEL_TO_POLICY_KIND = {"vpos": "pos", "vneg": "neg"}

SUPPLY_SET_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["channel", "voltage"],
    "properties": {
        "channel": {"type": "string", "enum": ["vpos", "vneg"]},
        "voltage": {"type": "number"},
        "current_limit": {"type": "number", "minimum": 0.0},
    },
}

SUPPLY_CHANNEL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["channel"],
    "properties": {"channel": {"type": "string", "enum": ["vpos", "vneg"]}},
}


class Supply(Instrument):
    name = "supply"
    tools: ClassVar[dict[str, tuple[str, dict[str, Any]]]] = {
        "set":     ("set",     SUPPLY_SET_SCHEMA),
        "enable":  ("enable",  SUPPLY_CHANNEL_SCHEMA),
        "disable": ("disable", SUPPLY_CHANNEL_SCHEMA),
        "read":    ("read",    SUPPLY_CHANNEL_SCHEMA),
    }

    def __init__(self, device: DwfDevice, artifacts: ArtifactWriter) -> None:
        self.device = device
        self.artifacts = artifacts
        self._layout = device.backend.supply_discover_nodes()
        self._setpoints: dict[str, dict[str, float]] = {}  # channel -> {voltage, current_limit}
        self._unknown_current: _Set[str] = set()
        self._enabled: _Set[str] = set()

    def set(
        self, channel: str, voltage: float, current_limit: float | None = None
    ) -> dict[str, Any]:
        if channel not in self._layout:
            raise ValueError(f"unknown supply channel {channel!r}; have {sorted(self._layout)}")
        if not math.isfinite(voltage) or (
            current_limit is not None and (not math.isfinite(current_limit) or current_limit < 0)
        ):
            raise ValueError("Supply requires finite voltage and finite non-negative current")
        if current_limit is None and channel in self._unknown_current:
            raise InstrumentNotConfigured("Retry supply.set with an explicit current_limit")
        # Devices with fixed supplies (the original AD) only accept their rail's
        # fixed voltage; reject anything else before staging.
        self.device.validate_supply_voltage(channel, voltage)
        ch_idx, nodes = self._layout[channel]
        # If the channel is already energized, changing its setpoint writes live
        # hardware — route through the safety gate exactly like enable() so an
        # enabled rail can't be pushed above policy without a check. A disabled
        # channel is not live, so it keeps staging unchecked (gate fires at enable).
        if channel in self._enabled:
            resolved_current = (
                current_limit if current_limit is not None
                else self._setpoints.get(channel, {}).get("current_limit", 0.0)
            )
            self.device.gate_output(
                "supply_enable",
                channel=_CHANNEL_TO_POLICY_KIND[channel],
                voltage=voltage,
                current_limit=resolved_current,
            )
        # Restore claims on failure, but never authorize enable using a stale setpoint.
        prior_claims = sorted(self._claimed_channels())
        prior_setpoint = self._setpoints.get(channel)
        new_claims = sorted(set(prior_claims) | {channel})
        self.device.allocator.claim("supply", new_claims)
        self._setpoints.pop(channel, None)
        try:
            self.device.backend.supply_node_set(ch_idx, nodes["voltage"], voltage)
            if current_limit is not None:
                self._unknown_current.add(channel)
                self.device.backend.supply_node_set(ch_idx, nodes["current"], current_limit)
                self._unknown_current.discard(channel)
        except Exception:
            # Restore prior claim list (or fully release if there were no prior claims).
            if prior_claims:
                self.device.allocator.claim("supply", prior_claims)
            else:
                self.device.allocator.release("supply")
            if prior_setpoint is not None and prior_setpoint["current_limit"] != 0:
                self._unknown_current.add(channel)
            raise
        resolved_current = (
            current_limit if current_limit is not None
            else (prior_setpoint or {}).get("current_limit", 0.0)
        )
        self._setpoints[channel] = {"voltage": voltage, "current_limit": resolved_current}
        return {"set": True, "channel": channel, "voltage": voltage, "current_limit": current_limit}

    def enable(self, channel: str) -> dict[str, Any]:
        if channel not in self._setpoints:
            raise InstrumentNotConfigured(
                f"supply.set must be called for {channel!r} before enable"
            )
        ch_idx, nodes = self._layout[channel]
        sp = self._setpoints[channel]
        # Safety gate — raises SafetyViolation on rejection (also logs).
        self.device.gate_output(
            "supply_enable",
            channel=_CHANNEL_TO_POLICY_KIND[channel],
            voltage=sp["voltage"],
            current_limit=sp["current_limit"],
        )
        # A failed write can still have reached hardware.
        self._enabled.add(channel)
        self.device.backend.supply_node_set(ch_idx, nodes["enable"], 1.0)
        self.device.backend.supply_master_enable(True)
        return {"enabled": True, "channel": channel}

    def disable(self, channel: str) -> dict[str, Any]:
        if channel not in self._layout:
            raise ValueError(f"unknown supply channel {channel!r}")
        ch_idx, nodes = self._layout[channel]
        self.device.backend.supply_node_set(ch_idx, nodes["enable"], 0.0)
        if not self._enabled - {channel}:
            self.device.backend.supply_master_enable(False)
        self._enabled.discard(channel)
        return {"disabled": True, "channel": channel}

    def read(self, channel: str) -> dict[str, Any]:
        if channel not in self._layout:
            raise ValueError(f"unknown supply channel {channel!r}")
        ch_idx, nodes = self._layout[channel]
        measured_v = self.device.backend.supply_node_get(ch_idx, nodes["voltage"])
        measured_i = self.device.backend.supply_node_get(ch_idx, nodes["current"])
        requested = self._setpoints.get(channel, {"voltage": 0.0, "current_limit": 0.0})
        return {
            "channel": channel,
            "requested": requested,
            "measured": {"voltage": measured_v, "current": measured_i},
            "enabled": channel in self._enabled,
        }

    def disarm(self) -> None:
        with contextlib.ExitStack() as stops:
            for channel in self._enabled:
                stops.callback(self.disable, channel)

    def is_driving(self) -> bool:
        return bool(self._enabled)

    def release(self) -> None:
        self.disarm()
        self.device.allocator.release("supply")
        self._setpoints.clear()
        self._enabled.clear()

    def _claimed_channels(self) -> _Set[str]:
        claims = self.device.allocator.claimed_pins()
        return {pin for pin, instr in claims.items() if instr == "supply"}
