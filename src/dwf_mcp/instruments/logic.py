"""Logic (DigitalIn) instrument: buffer-mode capture and streaming record."""
from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable
from contextlib import suppress
from pathlib import Path
from typing import Any, ClassVar

import numpy as np

from dwf_mcp import vcd_writer
from dwf_mcp.artifacts import ArtifactWriter, CaptureSummary
from dwf_mcp.device import DwfDevice
from dwf_mcp.instrument import Instrument, InstrumentNotConfigured
from dwf_mcp.streaming import (
    RecordingSession,
    compute_poll_interval,
    flush_pending_notifications,
    notification_loop,
    process_chunk,
    record_loop,
)
from dwf_mcp.worker import wait_for_hardware

log = logging.getLogger(__name__)

_VALID_SOURCES = frozenset({"none", "detector_digital_in", "external1", "external2"})
_VALID_FORMATS = frozenset({"npz", "vcd"})


LOGIC_CONFIGURE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["pins", "sample_rate_hz", "buffer_size"],
    "properties": {
        "pins": {
            "type": "array",
            "items": {"type": "string", "pattern": "^(din|dio)\\d+$"},
            "minItems": 1,
            "uniqueItems": True,
        },
        "sample_rate_hz": {"type": "number", "minimum": 1.0, "maximum": 1_000_000_000.0},
        "buffer_size": {"type": "integer", "minimum": 16, "maximum": 1_048_576},
    },
}

LOGIC_TRIGGER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["source"],
    "properties": {
        "source": {"type": "string", "enum": sorted(_VALID_SOURCES)},
        "pin": {"type": "string", "pattern": "^(din|dio)\\d+$"},
        "level": {"type": "number"},
        "condition": {"type": "string", "enum": ["Rising", "Falling", "Either"]},
        "position_s": {"type": "number", "minimum": 0.0, "default": 0.0},
        "timeout_s": {"type": "number", "minimum": 0.0, "default": 1.0},
    },
}

LOGIC_CAPTURE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "output_path": {"type": "string"},
        "format": {"type": "string", "enum": ["npz", "vcd"], "default": "npz"},
    },
}

LOGIC_RECORD_START_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["pins", "sample_rate_hz", "duration_s"],
    "properties": {
        "pins": {
            "type": "array",
            "items": {"type": "string", "pattern": "^(din|dio)\\d+$"},
            "minItems": 1,
            "uniqueItems": True,
        },
        "sample_rate_hz": {"type": "number", "minimum": 1.0, "maximum": 1_000_000_000.0},
        "duration_s": {"type": "number", "minimum": 0.001},
        "output_path": {"type": "string"},
        "format": {"type": "string", "enum": ["npz", "vcd"], "default": "npz"},
    },
}

LOGIC_RECORD_ID_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["record_id"],
    "properties": {"record_id": {"type": "string"}},
}


class Logic(Instrument):
    name = "logic"
    tools: ClassVar[dict[str, tuple[str, dict[str, Any]]]] = {
        "configure":     ("configure",     LOGIC_CONFIGURE_SCHEMA),
        "set_trigger":   ("set_trigger",   LOGIC_TRIGGER_SCHEMA),
        "capture":       ("capture",       LOGIC_CAPTURE_SCHEMA),
        "record_start":  ("record_start",  LOGIC_RECORD_START_SCHEMA),
        "record_status": ("record_status", LOGIC_RECORD_ID_SCHEMA),
        "record_stop":   ("record_stop",   LOGIC_RECORD_ID_SCHEMA),
    }

    def __init__(self, device: DwfDevice, artifacts: ArtifactWriter) -> None:
        self.device = device
        self.artifacts = artifacts
        self._config: dict[str, Any] | None = None
        self._trigger_timeout_s: float | None = None  # None = no trigger set
        self._sessions: dict[str, RecordingSession] = {}

    def _mask(self, pins: list[str]) -> int:
        """Resolve pins to a DigitalIn global-bit mask, raising for bits >= 32."""
        assert self.device.inventory is not None
        m = 0
        for p in pins:
            bit = self.device.inventory.subsystem_bit(p, "digitalin")
            if bit >= 32:
                raise ValueError(
                    "logic capture of pins above bit 31 (dio32..dio39) is not yet "
                    "supported pending hardware verification"
                )
            m |= 1 << bit
        return m

    def _pin_bits(self, pins: list[str]) -> list[int]:
        """Resolve pins to their DigitalIn global bit positions."""
        assert self.device.inventory is not None
        return [self.device.inventory.subsystem_bit(p, "digitalin") for p in pins]

    def _validate_format(self, format: str) -> None:
        if format not in _VALID_FORMATS:
            raise ValueError(f"format must be one of {sorted(_VALID_FORMATS)}, got {format!r}")
        if format == "vcd" and not self.device.vcd_enabled:
            raise ValueError(
                "VCD output is disabled (set DWF_ENABLE_VCD=1 or install dwf-mcp[vcd])"
            )

    # --- Buffer-mode ---

    def configure(
        self,
        pins: list[str],
        sample_rate_hz: float,
        buffer_size: int,
    ) -> dict[str, Any]:
        if self._sessions:
            raise RuntimeError(
                "logic is in record mode — call logic.record_stop() before reconfiguring"
            )
        for pin in pins:
            self.device.validate_pin(pin)
        self.device.validate_logic_rate(sample_rate_hz)
        pin_mask = self._mask(pins)
        self.device.allocator.claim("logic", ["digital_in"] + pins)
        self._config = None
        self._trigger_timeout_s = None
        try:
            self.device.backend.logic_configure(
                pin_mask=pin_mask,
                sample_rate_hz=sample_rate_hz,
                buffer_size=buffer_size,
            )
            # The device rounds the rate to a whole clock divider.
            sample_rate_hz = self.device.backend.logic_sample_rate_get()
        except Exception:
            self.device.allocator.release("logic")
            raise
        self._config = {
            "pins": list(pins),
            "sample_rate_hz": sample_rate_hz,
            "buffer_size": buffer_size,
        }
        return {"configured": True, "pins": pins, "sample_rate_hz": sample_rate_hz}

    def set_trigger(
        self,
        source: str,
        pin: str | None = None,
        level: float | None = None,
        condition: str | None = None,
        position_s: float = 0.0,
        timeout_s: float = 1.0,
    ) -> dict[str, Any]:
        if self._config is None:
            raise InstrumentNotConfigured("logic.configure must be called before set_trigger")
        if source == "detector_digital_in" and (pin is None or condition is None):
            # The digital-in edge detector needs both a pin and an edge, or it
            # silently arms nothing and the capture never triggers.
            raise ValueError(
                "source 'detector_digital_in' requires both pin and condition"
            )
        if pin is not None:
            self.device.validate_pin(pin)
            assert self.device.inventory is not None
            bit = self.device.inventory.subsystem_bit(pin, "digitalin")
            if bit >= 32:
                raise ValueError(
                    "logic trigger on pins above bit 31 (dio32..dio39) is not yet "
                    "supported pending hardware verification"
                )
            pin_idx: int | None = bit
        else:
            pin_idx = None
        self.device.backend.logic_set_trigger(
            source=source,
            pin_idx=pin_idx,
            level=level,
            condition=condition,
            position_s=position_s,
            timeout_s=timeout_s,
        )
        self._trigger_timeout_s = None if source == "none" else timeout_s
        return {"trigger_set": True}

    def capture(
        self,
        output_path: str | None = None,
        format: str = "npz",
    ) -> dict[str, Any]:
        if self._config is None:
            raise InstrumentNotConfigured("logic.configure must be called before capture")
        self._validate_format(format)
        cfg = self._config
        self.device.backend.logic_arm()
        deadline_s = max(cfg["buffer_size"] / cfg["sample_rate_hz"] * 10 + 1.0, 2.0)
        deadline_s += self._trigger_timeout_s or 0.0  # the trigger wait comes first
        import time
        deadline = time.monotonic() + deadline_s
        while time.monotonic() < deadline:
            if self.device.backend.logic_status() == "Done":
                break
            wait_for_hardware(0.002)  # yield the core instead of busy-waiting
        else:
            raise RuntimeError("logic capture did not complete before deadline")

        triggered = {} if self._trigger_timeout_s is None else {
            "triggered": not self.device.backend.logic_auto_triggered()}
        raw = self.device.backend.logic_read(count=cfg["buffer_size"])
        pin_indices = self._pin_bits(cfg["pins"])
        samples = raw[:, pin_indices].astype(np.uint8)

        return triggered | self._write_artifact(
            samples=samples,
            pin_names=cfg["pins"],
            sample_rate_hz=cfg["sample_rate_hz"],
            output_path=output_path,
            format=format,
        )

    def _write_artifact(
        self,
        samples: np.ndarray,
        pin_names: list[str],
        sample_rate_hz: float,
        output_path: str | None,
        format: str,
    ) -> dict[str, Any]:
        if format == "vcd":
            path = Path(output_path) if output_path else (
                self.artifacts.workspace / "captures" / f"logic_{uuid.uuid4().hex[:8]}.vcd"
            )
            vcd_writer.write(path, samples, pin_names, sample_rate_hz)
            return {"path": str(path), "format": "vcd", "n_samples": samples.shape[0]}

        arrays = {name: samples[:, i] for i, name in enumerate(pin_names)}
        summary = CaptureSummary(
            instrument="logic",
            sample_count=len(samples),
            sample_rate_hz=sample_rate_hz,
        )
        result = self.artifacts.write_npz(
            instrument="logic",
            arrays=arrays,
            config={"pins": pin_names, "sample_rate_hz": sample_rate_hz},
            summary=summary,
            output_path=Path(output_path) if output_path else None,
        )
        return {
            "path": result.path,
            "sidecar_path": result.sidecar_path,
            "format": "npz",
            "n_samples": samples.shape[0],
        }

    # --- Streaming (record) ---

    async def record_start(
        self,
        pins: list[str],
        sample_rate_hz: float,
        duration_s: float,
        output_path: str | None = None,
        format: str = "npz",
        on_chunk: Callable[[str, np.ndarray], Awaitable[None]] | None = None,
    ) -> dict[str, Any]:
        self._validate_format(format)
        for pin in pins:
            self.device.validate_pin(pin)
        self.device.validate_logic_rate(sample_rate_hz)
        pin_mask = self._mask(pins)
        # The DigitalIn engine is singular: a second record while a prior session is
        # still open would re-arm the same hardware under the first session's running
        # poll task. Require the previous session be stopped first (mirrors Scope).
        if self._sessions:
            raise RuntimeError(
                "logic is already in record mode — call logic.record_stop() "
                f"for {sorted(self._sessions)} first"
            )
        self.device.allocator.claim("logic", ["digital_in"] + pins)
        self._config = None  # recording replaces the buffered setup in the hardware
        vcd_w: vcd_writer.VcdStreamWriter | None = None
        vcd_path: str | None = None
        try:
            self.device.backend.logic_record_configure(
                pin_mask=pin_mask,
                sample_rate_hz=sample_rate_hz,
                duration_s=duration_s,
            )
            sample_rate_hz = self.device.backend.logic_sample_rate_get()
            if format == "vcd":
                if output_path:
                    resolved_path = Path(output_path)
                else:
                    resolved_path = (
                        self.artifacts.workspace / "captures"
                        / f"logic_{uuid.uuid4().hex[:8]}.vcd"
                    )
                resolved_path.parent.mkdir(parents=True, exist_ok=True)
                vcd_w = vcd_writer.VcdStreamWriter(resolved_path, pins, sample_rate_hz)
                vcd_path = str(resolved_path)
            self.device.backend.logic_record_arm()
        except Exception:
            if vcd_w is not None:
                try:
                    vcd_w.close()
                except Exception as exc:
                    log.warning("vcd_w.close during record_start cleanup failed: %s", exc)
            self.device.allocator.release("logic")
            raise

        record_id = str(uuid.uuid4())
        queue: asyncio.Queue[np.ndarray | None] = asyncio.Queue(maxsize=32)

        on_chunk_sync_fn: Callable[[np.ndarray], None] | None = None
        if vcd_w is not None:
            pin_bits = self._pin_bits(pins)
            _vcd_w = vcd_w
            def on_chunk_sync_fn(raw_chunk: np.ndarray) -> None:  # noqa: E306
                sliced = raw_chunk[:, pin_bits].astype(np.uint8)
                _vcd_w.write_chunk(sliced)

        session = RecordingSession(
            record_id=record_id,
            task=None,
            notification_task=None,
            queue=queue,
            chunks=[],
            lost_samples=0,
            done=False,
            error=None,
            on_chunk=on_chunk,
            on_chunk_sync=on_chunk_sync_fn,
            meta={
                "pins": list(pins),
                "sample_rate_hz": sample_rate_hz,
                "output_path": output_path,
                "format": format,
                "vcd_writer": vcd_w,
                "vcd_path": vcd_path,
            },
        )
        poll_interval_s = compute_poll_interval(
            self.device.require_open().digital_in_buffer_max, sample_rate_hz
        )
        try:
            session.task = asyncio.create_task(
                record_loop(
                    session,
                    self.device.backend.logic_record_status,
                    self.device.backend.logic_record_read,
                    poll_lock=self.device.poll_lock,
                    poll_interval_s=poll_interval_s,
                )
            )
            if on_chunk is not None:
                session.notification_task = asyncio.create_task(
                    notification_loop(session, on_chunk)
                )
        except Exception:
            if session.task is not None:
                session.task.cancel()
            try:
                self.device.backend.logic_record_stop()
            except Exception as exc:
                log.warning("logic_record_stop during record_start cleanup failed: %s", exc)
            if vcd_w is not None:
                try:
                    vcd_w.close()
                except Exception as exc:
                    log.warning("vcd_w.close during record_start cleanup failed: %s", exc)
            self.device.allocator.release("logic")
            raise

        self._sessions[record_id] = session
        return {"record_id": record_id, "sample_rate_hz": sample_rate_hz}

    def record_status(self, record_id: str) -> dict[str, Any]:
        session = self._sessions.get(record_id)
        if session is None:
            raise ValueError(f"unknown record_id {record_id!r}")
        return {
            "record_id": record_id,
            "done": session.done,
            "chunks_received": len(session.chunks),
            "lost_samples": session.lost_samples,
            "error": session.error,
        }

    async def record_stop(self, record_id: str) -> dict[str, Any]:
        session = self._sessions.get(record_id)
        if session is None:
            raise ValueError(f"unknown record_id {record_id!r}")
        try:
            # 1. Cancel background tasks.
            if session.task is not None:
                session.task.cancel()
                with suppress(asyncio.CancelledError):
                    await session.task
            if session.notification_task is not None:
                session.notification_task.cancel()
                with suppress(asyncio.CancelledError):
                    await session.notification_task
            # 2. Stop hardware acquisition.
            try:
                self.device.backend.logic_record_stop()
            except Exception as exc:
                log.warning("logic_record_stop failed: %s", exc)
            # 3. Drain any remaining available samples.
            final_chunks: list[np.ndarray] = []
            try:
                available, lost, _ = self.device.backend.logic_record_status()
                session.lost_samples += lost
                if available > 0:
                    chunk = self.device.backend.logic_record_read(available)
                    try:
                        process_chunk(session, chunk)
                        final_chunks.append(chunk)
                    except Exception as exc:
                        log.warning("drain process_chunk failed: %s", exc)
            except Exception as exc:
                log.warning("drain after logic_record_stop failed: %s", exc)
            # Deliver leftover queued notifications + the final drained chunk to
            # on_chunk (its task was cancelled above) so a live subscriber gets
            # the tail of the capture, not just the artifact file.
            try:
                await flush_pending_notifications(session, final_chunks)
            except Exception as exc:
                log.warning("flush_pending_notifications failed: %s", exc)
            # 4. Write artifact (best-effort).
            artifact_path: str | None = None
            artifact_error: str | None = None
            fmt = session.meta.get("format", "npz")
            if fmt == "vcd":
                artifact_path = session.meta.get("vcd_path")
            elif session.chunks:
                try:
                    pins = session.meta["pins"]
                    pin_indices = self._pin_bits(pins)
                    all_raw = np.concatenate(session.chunks, axis=0)
                    samples = all_raw[:, pin_indices].astype(np.uint8)
                    result_dict = self._write_artifact(
                        samples=samples,
                        pin_names=pins,
                        sample_rate_hz=session.meta["sample_rate_hz"],
                        output_path=session.meta.get("output_path"),
                        format="npz",
                    )
                    artifact_path = result_dict.get("path")
                except Exception as exc:
                    log.exception("artifact write failed for record_id=%r", record_id)
                    artifact_error = str(exc)
        finally:
            # Close VCD writer if present (Task 6 sets this).
            vcd_w = session.meta.get("vcd_writer")
            if vcd_w is not None:
                with suppress(Exception):
                    vcd_w.close()
            del self._sessions[record_id]
            self.device.allocator.release("logic")

        return {
            "record_id": record_id,
            "artifact_path": artifact_path,
            "lost_samples": session.lost_samples,
            "error": session.error,
            "artifact_error": artifact_error,
        }

    def has_open_session(self) -> bool:
        return bool(self._sessions)

    def is_recording(self) -> bool:
        return any(not s.done for s in self._sessions.values())

    def release(self) -> None:
        for session in list(self._sessions.values()):
            if session.task is not None:
                session.task.cancel()
            if session.notification_task is not None:
                session.notification_task.cancel()
        if self._sessions:
            with suppress(Exception):
                self.device.backend.logic_record_stop()
        self._sessions.clear()
        self.device.allocator.release("logic")
        self._config = None
