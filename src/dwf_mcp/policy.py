from __future__ import annotations

from dataclasses import dataclass


class SafetyViolation(Exception):
    """Raised when a tool call would exceed the active SafetyPolicy."""


@dataclass(frozen=True)
class SafetyPolicy:
    supply_max_voltage_pos: float = 3.3
    supply_max_voltage_neg: float = -3.3
    supply_max_current: float = 0.5
    awg_max_amplitude: float = 3.3
    require_explicit_enable: bool = True

    def check_supply_voltage(self, channel: str, voltage: float) -> None:
        if channel == "pos" and voltage > self.supply_max_voltage_pos:
            raise SafetyViolation(
                f"supply.pos voltage {voltage} V exceeds policy cap "
                f"{self.supply_max_voltage_pos} V"
            )
        if channel == "neg" and voltage < self.supply_max_voltage_neg:
            raise SafetyViolation(
                f"supply.neg voltage {voltage} V exceeds policy cap "
                f"{self.supply_max_voltage_neg} V"
            )

    def check_supply_current(self, current: float) -> None:
        if current > self.supply_max_current:
            raise SafetyViolation(
                f"supply current {current} A exceeds policy cap "
                f"{self.supply_max_current} A"
            )

    def check_awg_amplitude(self, amplitude: float, offset: float = 0.0) -> None:
        """The cap bounds the peak output voltage, so the offset counts toward it."""
        peak = abs(offset) + amplitude
        if peak > self.awg_max_amplitude + 1e-9:  # 1.1 + 2.2 must not trip a 3.3 V cap
            raise SafetyViolation(
                f"AWG peak {peak} V (amplitude {amplitude} V, offset {offset} V) exceeds "
                f"policy cap "
                f"{self.awg_max_amplitude} V"
            )

    def check_dio_voltage(self, voltage: float) -> None:
        if voltage > self.supply_max_voltage_pos:
            raise SafetyViolation(
                f"DIO voltage {voltage} V exceeds policy cap {self.supply_max_voltage_pos} V"
            )
