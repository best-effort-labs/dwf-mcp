from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import numpy as np


class DwfBackendError(Exception):
    """Raised for backend-level failures (enumeration, open, close)."""


class DwfDeviceLost(DwfBackendError):
    """Raised when the device disappears mid-session (unplug)."""


@dataclass(frozen=True)
class DeviceInfo:
    serial: str
    model: str
    firmware: str
    sample_rate_max_hz: float
    dio_count: int
    analog_in_channels: int
    analog_out_channels: int
    devid: int = 0
    analog_in_buffer_max: int = 0
    digital_in_buffer_max: int = 0
    digital_word_width: int = 16
    analog_out_buffer_max: int = 0
    digital_out_buffer_max: int = 0
    has_analog_in: bool = True
    digital_in_rate_max_hz: float = 0.0
    digital_in_channels: int = 0
    dio_pull_supported: bool = False
    # Pull is one bank-wide setting (can't be set per-pin) — e.g. ADP2230, where the
    # SDK expands any single-bit pull to the whole bank. Detected from pullInfo width.
    dio_pull_bank_global: bool = False
    dio_drive_supported: bool = False
    dio_drive_amp_min: float = 0.0
    dio_drive_amp_max: float = 0.0
    dio_drive_amp_steps: int = 0
    dio_drive_slew_steps: int = 0


class DwfBackend(ABC):
    @abstractmethod
    def enumerate(self) -> list[DeviceInfo]: ...

    @abstractmethod
    def open(self, serial: str | None = None, device_config: str | None = None) -> DeviceInfo:
        """Open a device. ``device_config`` is a config-selection strategy
        ("default" / "max_digital_in" / "max_analog_in"); see devices/configs.py."""
        ...

    @abstractmethod
    def close(self) -> None: ...

    @property
    @abstractmethod
    def is_open(self) -> bool: ...

    # Scope (AnalogIn) — added in stage 2.
    def scope_configure(
        self, channel: int, range_v: float, offset_v: float, coupling: str, enable: bool
    ) -> None:
        raise NotImplementedError

    def scope_set_acquisition(self, sample_rate_hz: float, buffer_size: int, mode: str) -> None:
        raise NotImplementedError

    def scope_set_trigger(self, source: str, channel: int | None, level_v: float,
                          condition: str, position_s: float, timeout_s: float) -> None:
        raise NotImplementedError

    def scope_arm(self) -> None:
        raise NotImplementedError

    def scope_status(self) -> str:
        raise NotImplementedError

    def scope_read(self, channel: int, count: int) -> np.ndarray[Any, Any]:
        raise NotImplementedError

    def scope_sample_rate_get(self) -> float:
        raise NotImplementedError

    def scope_auto_triggered(self) -> bool:
        """True if the last capture started by timeout, without a trigger."""
        raise NotImplementedError

    # Scope record-mode (AnalogIn streaming) — added in stage 3b.
    def scope_record_configure(
        self,
        channels: list[int],
        range_v: float,
        offset_v: float,
        coupling: str,
        sample_rate_hz: float,
        duration_s: float,
    ) -> None:
        raise NotImplementedError

    def scope_record_arm(self) -> None:
        raise NotImplementedError

    def scope_record_status(self) -> tuple[int, int, int]:
        raise NotImplementedError

    def scope_record_read(self, count: int) -> np.ndarray:
        raise NotImplementedError

    def scope_record_stop(self) -> None:
        raise NotImplementedError

    # Supply (AnalogIO) — added in stage 2.
    def supply_discover_nodes(self) -> dict[str, tuple[int, dict[str, int]]]:
        raise NotImplementedError

    def supply_node_set(self, channel: int, node: int, value: float) -> None:
        raise NotImplementedError

    def supply_node_get(self, channel: int, node: int) -> float:
        raise NotImplementedError

    def supply_master_enable(self, enabled: bool) -> None:
        raise NotImplementedError

    # I2C (ProtocolI2C) — added in stage 2.
    def i2c_configure(self, scl_pin_idx: int, sda_pin_idx: int, rate_hz: float,
                      stretch: bool, timeout_s: float) -> None:
        raise NotImplementedError

    def i2c_reset(self) -> None:
        raise NotImplementedError

    def i2c_write(self, address: int, data: bytes) -> int:
        raise NotImplementedError

    def i2c_read(self, address: int, length: int) -> tuple[bytes, int]:
        raise NotImplementedError

    def i2c_write_read(
        self, address: int, write_data: bytes, read_length: int
    ) -> tuple[bytes, int]:
        raise NotImplementedError

    # AWG (AnalogOut) — added in stage 3a.
    def awg_configure(
        self, channel: int, function: str, freq_hz: float,
        amplitude_v: float, offset_v: float, phase_deg: float,
        symmetry: float, run_time_s: float | None,
    ) -> None:
        raise NotImplementedError

    def awg_upload_custom(
        self, channel: int, samples: np.ndarray, amplitude_v: float
    ) -> None:
        raise NotImplementedError

    def awg_start(self, channel: int) -> None:
        raise NotImplementedError

    def awg_stop(self, channel: int) -> None:
        raise NotImplementedError

    def awg_frequency_get(self, channel: int) -> float:
        raise NotImplementedError

    # Pattern (DigitalOut) — added in stage 3a.
    def pattern_configure(
        self, bit_idx: int, function: str, freq_hz: float,
        duty: float, idle_state: str,
    ) -> None:
        raise NotImplementedError

    def pattern_start(self, bit_idx: int) -> None:
        raise NotImplementedError

    def pattern_stop(self, bit_idx: int) -> None:
        raise NotImplementedError

    # DIO (DigitalIO) — added in stage 3a.
    def dio_set_direction(self, bit_idx: int, output: bool) -> None:
        raise NotImplementedError

    def dio_set(self, bit_idx: int, state: bool) -> None:
        raise NotImplementedError

    def dio_read(self, bit_idx: int) -> bool:
        raise NotImplementedError

    def dio_set_voltage(self, volts: float) -> None:
        raise NotImplementedError

    def dio_pull_set(self, bit_idx: int, mode: str) -> None:
        raise NotImplementedError

    def din_pull_set(self, mode: str) -> None:
        raise NotImplementedError

    def dio_drive_set(self, bank: int, amps: float, slew: int) -> None:
        raise NotImplementedError

    # Logic buffer-mode (DigitalIn) — added in stage 3a.
    def logic_configure(
        self, pin_mask: int, sample_rate_hz: float, buffer_size: int
    ) -> None:
        raise NotImplementedError

    def logic_sample_rate_get(self) -> float:
        """Actual rate of the last configure: the device rounds it to a clock divider."""
        raise NotImplementedError

    def logic_set_trigger(
        self, source: str, pin_idx: int | None, level: float | None,
        condition: str | None, position_s: float | None, timeout_s: float | None,
    ) -> None:
        raise NotImplementedError

    def logic_auto_triggered(self) -> bool:
        """True if the last capture started by timeout, without a trigger."""
        raise NotImplementedError

    def logic_arm(self) -> None:
        raise NotImplementedError

    def logic_status(self) -> str:
        raise NotImplementedError

    def logic_read(self, count: int) -> np.ndarray:
        raise NotImplementedError

    # Logic record-mode (DigitalIn streaming) — added in stage 3a.
    def logic_record_configure(
        self, pin_mask: int, sample_rate_hz: float, duration_s: float
    ) -> None:
        raise NotImplementedError

    def logic_record_arm(self) -> None:
        raise NotImplementedError

    def logic_record_status(self) -> tuple[int, int, int]:
        raise NotImplementedError

    def logic_record_read(self, count: int) -> np.ndarray:
        raise NotImplementedError

    def logic_record_stop(self) -> None:
        raise NotImplementedError

    # DMM (AnalogIn measurement) — added in stage 3b.
    def dmm_configure(self, channel: int, range_v: float, coupling: str, n_averages: int) -> None:
        raise NotImplementedError

    def dmm_arm(self) -> None:
        raise NotImplementedError

    def dmm_status(self) -> str:
        raise NotImplementedError

    def dmm_read(self, channel: int, count: int) -> np.ndarray:
        raise NotImplementedError

    def dmm_stop(self) -> None:
        raise NotImplementedError

    # SPI (ProtocolSPI) — added in stage 3b.
    def spi_reset(self) -> None:
        raise NotImplementedError

    def spi_configure(
        self, clk_idx: int, freq_hz: float, mode: int,
        mosi_idx: int | None, miso_idx: int | None, cs_idx: int | None,
        cs_polarity: str, bit_order: str,
    ) -> None:
        raise NotImplementedError

    def spi_transfer(self, data: bytes, assert_cs: bool) -> bytes:
        raise NotImplementedError

    def spi_write(self, data: bytes, assert_cs: bool) -> None:
        raise NotImplementedError

    def spi_read(self, length: int, assert_cs: bool) -> bytes:
        raise NotImplementedError

    # UART (ProtocolUART) — added in stage 3b.
    def uart_reset(self) -> None:
        raise NotImplementedError

    def uart_configure(
        self, baud_rate: int, tx_idx: int | None, rx_idx: int | None,
        data_bits: int, parity: str, stop_bits: int,
    ) -> None:
        raise NotImplementedError

    def uart_write(self, data: bytes) -> None:
        raise NotImplementedError

    def uart_read(self, length: int, timeout_s: float) -> tuple[bytes, bool]:
        raise NotImplementedError

    # CAN (ProtocolCAN) — added in stage 3b.
    def can_reset(self) -> None:
        raise NotImplementedError

    def can_configure(self, tx_idx: int, rx_idx: int, bit_rate: int) -> None:
        raise NotImplementedError

    def can_send(self, id: int, data: bytes, extended: bool) -> None:
        raise NotImplementedError

    def can_receive(self, timeout_s: float) -> tuple[int | None, bytes, bool, int]:
        raise NotImplementedError

    # Sniff — stage 4.

    def i2c_spy_start(self) -> None:
        raise NotImplementedError

    def i2c_spy_status(self, max_data_size: int) -> tuple[int, int, list[int], int]:
        """Returns (start, stop, data_bytes, nak)."""
        raise NotImplementedError

    def i2c_spy_stop(self) -> None:
        raise NotImplementedError

    def uart_sniff(
        self,
        rx_pin_idx: int,
        baud: int,
        data_bits: int,
        parity: str,
        stop_bits: int,
        duration_s: float,
        poll_interval_s: float,
        polarity: int,
    ) -> list[tuple[float, bytes, bool]]:
        """Returns list of (timestamp_s, data, parity_error).

        polarity: passed to pydwf protocol.uart.polaritySet. Empirically 0 matches
        standard TTL UART (idle HIGH, start LOW); 1 is the inverted convention.
        """
        raise NotImplementedError

    def can_sniff(
        self,
        rx_pin_idx: int,
        bitrate: int,
        duration_s: float,
        poll_interval_s: float,
    ) -> list[tuple[float, int, bytes, bool, int]]:
        """Returns list of (timestamp_s, frame_id, data, extended, error_code).
        error_code: 0 = good frame, 2 = bit stuffing error, 3 = CRC error.."""
        raise NotImplementedError
