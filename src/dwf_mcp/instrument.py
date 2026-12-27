from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, ClassVar

if TYPE_CHECKING:
    from dwf_mcp.artifacts import ArtifactWriter
    from dwf_mcp.device import DwfDevice

log = logging.getLogger(__name__)


class InstrumentNotConfigured(Exception):
    """Raised when a tool is called on an instrument that hasn't been configured."""


class Instrument(ABC):
    name: ClassVar[str]
    device: DwfDevice
    _stuck = False  # setup failed and so did the reset, so pins may still be driven
    # MCP tool suffix -> (method_name_on_instance, input_schema_dict)
    tools: ClassVar[dict[str, tuple[str, dict[str, Any]]]]

    @abstractmethod
    def __init__(self, device: DwfDevice, artifacts: ArtifactWriter) -> None: ...

    @abstractmethod
    def release(self) -> None: ...

    def disarm(self) -> None:
        """Stop idle outputs. Override if hardware retains staged settings."""
        self.release()

    def is_driving(self) -> bool:
        """True if outputs may be on. Protocol engines drive once configured."""
        return self._stuck or bool(getattr(self, "_configured", False))

    def _claimed(self) -> set[str]:
        pins = self.device.allocator.claimed_pins().items()
        return {pin for pin, owner in pins if owner == self.name}

    def _undo_configure(self, reset: Callable[[], None], prior: set[str]) -> None:
        """Reset an engine whose setup failed. If that fails too, old and new pins may
        still be driven: keep them all claimed, and let release() retry."""
        try:
            reset()
        except Exception:
            log.exception("%s could not be reset after a failed setup", self.name)
            self.device.allocator.claim(self.name, sorted(prior | self._claimed()))
            self._stuck = True
        else:
            self.device.allocator.release(self.name)
            self._stuck = False

    def has_open_session(self) -> bool:
        """True while a background capture is running or its result is uncollected.
        The server will not idle-close the device then, since that would lose data."""
        return False

    def is_recording(self) -> bool:
        """True only while a background capture is still acquiring. This counts as
        activity, so the output watchdog does not cut its stimulus partway through."""
        return False

    def tick_idle(self) -> None:  # noqa: B027  (intentional optional no-op hook, not abstract)
        """Optional per-tool-call hook to reap idle/background state (e.g. orphan
        sniff sessions whose owner never called *_stop). Default no-op; the server
        calls this on every tool dispatch for each live instrument."""
