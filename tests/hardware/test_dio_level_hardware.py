"""dio.set writes the level before enabling the driver. Confirm the output register
accepts a level while the pin is still an input, so the first level driven is right.

Drives dio0 on the device: disconnect anything attached to it first.
"""
from __future__ import annotations

import pytest


@pytest.mark.hardware
@pytest.mark.requires(instruments={"dio"})
def test_level_is_latched_before_the_driver_is_enabled(device, artifacts) -> None:
    backend = device.backend
    bit = device.inventory.subsystem_bit("dio0", "digitalio")
    try:
        for level in (True, False, True):
            backend.dio_set_direction(bit_idx=bit, output=False)
            backend.dio_set(bit_idx=bit, state=level)
            backend.dio_set_direction(bit_idx=bit, output=True)
            assert backend.dio_read(bit_idx=bit) is level
    finally:
        backend.dio_set_direction(bit_idx=bit, output=False)
