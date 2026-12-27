"""AWG (AnalogOut) instrument. Channel count is device-dependent (W1/W2 on classic
AD, W1 only on ADP2230); validated per call via device.validate_channel. Accumulating
pin claim model."""
from __future__ import annotations

import contextlib
import math
from typing import Any, ClassVar

import numpy as np

from dwf_mcp.artifacts import ArtifactWriter
from dwf_mcp.device import DwfDevice
from dwf_mcp.instrument import Instrument, InstrumentNotConfigured

_Set = set  # alias — 'set' is a method name on this class

_VALID_FUNCTIONS = frozenset(
    {"Sine", "Square", "Triangle", "RampUp", "RampDown", "DC", "Noise", "Custom"}
)
_CHANNEL_TO_PIN = {1: "awg1", 2: "awg2"}

AWG_CONFIGURE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["channel", "function", "frequency_hz", "amplitude_v"],
    "properties": {
        "channel": {"type": "integer", "minimum": 1},
        "function": {
            "type": "string",
            "enum": sorted(_VALID_FUNCTIONS),
        },
        "frequency_hz": {"type": "number", "minimum": 0.0},
        "amplitude_v": {"type": "number", "minimum": 0.0},
        "offset_v": {"type": "number", "default": 0.0},
        "phase_deg": {"type": "number", "default": 0.0},
        "symmetry": {"type": "number", "minimum": 0.0, "maximum": 100.0, "default": 50.0},
        "run_time_s": {"type": "number", "minimum": 0.0},
    },
}

AWG_UPLOAD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["channel", "samples_npy_path"],
    "properties": {
        "channel": {"type": "integer", "minimum": 1},
        "samples_npy_path": {"type": "string"},
        "amplitude_v": {"type": "number", "minimum": 0.0, "default": 1.0},
    },
}

AWG_CHANNEL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["channel"],
    "properties": {"channel": {"type": "integer", "minimum": 1}},
}


class AWG(Instrument):
    name = "awg"
    tools: ClassVar[dict[str, tuple[str, dict[str, Any]]]] = {
        "configure":     ("configure",     AWG_CONFIGURE_SCHEMA),
        "upload_custom": ("upload_custom", AWG_UPLOAD_SCHEMA),
        "start":         ("start",         AWG_CHANNEL_SCHEMA),
        "stop":          ("stop",          AWG_CHANNEL_SCHEMA),
    }

    def __init__(self, device: DwfDevice, artifacts: ArtifactWriter) -> None:
        self.device = device
        self.artifacts = artifacts
        self._amplitude: dict[int, float] = {}
        # Last offset written per channel. Outlives a switch to upload_custom,
        # which leaves the hardware offset untouched.
        self._offset: dict[int, float] = {}
        self._configured_channels: _Set[int] = set()
        self._running_channels: _Set[int] = set()

    def configure(
        self,
        channel: int,
        function: str,
        frequency_hz: float,
        amplitude_v: float,
        offset_v: float = 0.0,
        phase_deg: float = 0.0,
        symmetry: float = 50.0,
        run_time_s: float | None = None,
    ) -> dict[str, Any]:
        if function not in _VALID_FUNCTIONS:
            raise ValueError(
                f"function must be one of {sorted(_VALID_FUNCTIONS)}, got {function!r}"
            )
        self.device.validate_channel(channel, "awg")
        if not math.isfinite(offset_v) or not math.isfinite(amplitude_v) or amplitude_v < 0:
            raise ValueError("Invalid AWG offset or amplitude")
        pin = _CHANNEL_TO_PIN[channel]
        # The SDK's DC function outputs the offset alone and ignores amplitude.
        peak_amplitude = 0.0 if function == "DC" else amplitude_v
        # Reconfiguring a running channel applies the new amplitude to live
        # hardware, so gate it like start() before any hardware write. Idle
        # channels stay ungated (the gate fires at start).
        restart = channel in self._running_channels
        if restart:
            self.device.gate_output(
                "awg_start", channel=channel, amplitude=peak_amplitude, offset=offset_v
            )
        prior_channels = _Set(self._configured_channels)
        prior_amplitude = self._amplitude.get(channel)
        new_pins = sorted(_CHANNEL_TO_PIN[c] for c in (prior_channels | {channel}))
        self.device.allocator.claim("awg", new_pins)
        # The SDK updates amplitude and offset separately. Stop before the
        # first write so even an interrupted update cannot drive a mixed state.
        if restart:
            self.stop(channel)
        self._configured_channels.discard(channel)
        self._amplitude.pop(channel, None)
        try:
            self.device.backend.awg_configure(
                channel=channel,
                function=function,
                freq_hz=frequency_hz,
                amplitude_v=peak_amplitude,
                offset_v=offset_v,
                phase_deg=phase_deg,
                symmetry=symmetry,
                run_time_s=run_time_s,
            )
        except Exception:
            if prior_channels:
                prior_pins = sorted(_CHANNEL_TO_PIN[c] for c in prior_channels)
                self.device.allocator.claim("awg", prior_pins)
            else:
                self.device.allocator.release("awg")
            # Some of the new values may already be in hardware, so gate the next
            # start on the worse of old and new.
            if prior_amplitude is not None:
                self._amplitude[channel] = max(prior_amplitude, amplitude_v)
            self._offset[channel] = max(self._offset.get(channel, 0.0), offset_v, key=abs)
            self._configured_channels = prior_channels
            raise
        self._configured_channels.add(channel)
        self._amplitude[channel] = peak_amplitude
        self._offset[channel] = offset_v
        if restart:
            self.start(channel)
        return {"configured": True, "channel": channel, "pin": pin}

    def upload_custom(
        self,
        channel: int,
        samples_npy_path: str | None,
        amplitude_v: float = 1.0,
        _samples: np.ndarray | None = None,  # for unit testing without a file
    ) -> dict[str, Any]:
        self.device.validate_channel(channel, "awg")
        if _samples is not None:
            samples = _samples
        else:
            if samples_npy_path is None:
                raise ValueError("samples_npy_path required")
            samples = np.load(samples_npy_path)
        if samples.ndim != 1:
            raise ValueError(f"samples must be 1-D, got shape {samples.shape}")
        samples = np.asarray(samples, dtype=np.float64)
        if not math.isfinite(amplitude_v) or amplitude_v < 0 or not np.isfinite(samples).all():
            raise ValueError("Invalid custom waveform amplitude or samples")
        if samples.size > 0 and (samples.min() < -1.0 or samples.max() > 1.0):
            raise ValueError(
                f"custom waveform samples must be in [-1.0, 1.0], "
                f"got range [{float(samples.min()):.3f}, {float(samples.max()):.3f}]"
            )
        self.device.validate_awg_samples(len(samples))
        # Re-uploading to a running channel applies the new amplitude to live
        # hardware — gate it like start() before any hardware write.
        restart = channel in self._running_channels
        if restart:
            self.device.gate_output(
                "awg_start", channel=channel, amplitude=amplitude_v,
                offset=self._offset.get(channel, 0.0),
            )
        pin = _CHANNEL_TO_PIN[channel]
        prior_channels = _Set(self._configured_channels)
        new_pins = sorted(_CHANNEL_TO_PIN[c] for c in (prior_channels | {channel}))
        self.device.allocator.claim("awg", new_pins)
        if restart:
            self.stop(channel)
        try:
            self.device.backend.awg_upload_custom(
                channel=channel, samples=samples, amplitude_v=amplitude_v
            )
        except Exception:
            if prior_channels:
                prior_pins = sorted(_CHANNEL_TO_PIN[c] for c in prior_channels)
                self.device.allocator.claim("awg", prior_pins)
            else:
                self.device.allocator.release("awg")
            if channel in self._amplitude:
                self._amplitude[channel] = max(self._amplitude[channel], amplitude_v)
            raise
        self._configured_channels.add(channel)
        self._amplitude[channel] = amplitude_v
        if restart:
            self.start(channel)
        return {"uploaded": True, "channel": channel, "n_samples": len(samples), "pin": pin}

    def start(self, channel: int) -> dict[str, Any]:
        self.device.validate_channel(channel, "awg")
        if channel not in self._configured_channels:
            raise InstrumentNotConfigured(
                f"awg.configure or awg.upload_custom must be called for channel "
                f"{channel} before start"
            )
        self.device.gate_output(
            "awg_start", channel=channel, amplitude=self._amplitude.get(channel, 0.0),
            offset=self._offset.get(channel, 0.0),
        )
        # Treat an ambiguous SDK start failure as potentially running.
        self._running_channels.add(channel)
        self.device.backend.awg_start(channel=channel)
        return {"started": True, "channel": channel}

    def stop(self, channel: int) -> dict[str, Any]:
        self.device.validate_channel(channel, "awg")
        self.device.backend.awg_stop(channel=channel)
        self._running_channels.discard(channel)
        return {"stopped": True, "channel": channel}

    def disarm(self) -> None:
        # Keep staged settings, especially offset, while this device stays open.
        with contextlib.ExitStack() as stops:
            for channel in self._configured_channels:
                stops.callback(self.stop, channel)

    def is_driving(self) -> bool:
        return bool(self._running_channels)

    def release(self) -> None:
        self.disarm()
        self.device.allocator.release("awg")
        self._configured_channels.clear()
        self._amplitude.clear()
        self._offset.clear()
        self._running_channels.clear()
