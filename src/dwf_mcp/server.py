from __future__ import annotations

import asyncio
import dataclasses
import importlib.metadata
import logging
import math
import os
import tempfile
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, cast

from anyio import CancelScope

from dwf_mcp.allocator import PinAllocationError, PinAllocator
from dwf_mcp.artifacts import ArtifactWriter
from dwf_mcp.backend import DwfBackend, DwfDeviceLost
from dwf_mcp.backends.fake import FakeBackend
from dwf_mcp.device import DwfDevice
from dwf_mcp.devices.configs import CONFIG_STRATEGIES
from dwf_mcp.devices.profiles import UnsupportedDeviceError
from dwf_mcp.instrument import Instrument, InstrumentNotConfigured
from dwf_mcp.instruments.awg import AWG
from dwf_mcp.instruments.bode import Bode
from dwf_mcp.instruments.can import CAN
from dwf_mcp.instruments.decoder import Decoder as DecoderInstrument
from dwf_mcp.instruments.dio import DIO
from dwf_mcp.instruments.dmm import DMM
from dwf_mcp.instruments.i2c import I2C
from dwf_mcp.instruments.impedance import Impedance
from dwf_mcp.instruments.logic import Logic
from dwf_mcp.instruments.pattern import Pattern
from dwf_mcp.instruments.scope import Scope
from dwf_mcp.instruments.sniff import Sniff
from dwf_mcp.instruments.spectrum import Spectrum
from dwf_mcp.instruments.spi import SPI
from dwf_mcp.instruments.supply import Supply
from dwf_mcp.instruments.uart import UART
from dwf_mcp.policy import SafetyPolicy, SafetyViolation
from dwf_mcp.registry import InstrumentRegistry
from dwf_mcp.worker import run_blocking

log = logging.getLogger(__name__)


_ERROR_TYPES: dict[type[Exception], str] = {
    SafetyViolation: "SafetyViolation",
    PinAllocationError: "PinAllocationError",
    DwfDeviceLost: "DwfDeviceLost",
    InstrumentNotConfigured: "InstrumentNotConfigured",
    # Open-time validation failure (unknown devid) — surface cleanly rather than
    # letting the generic handler mislabel it as DwfDeviceLost after open cleanup.
    UnsupportedDeviceError: "UnsupportedDeviceError",
}

# Tools that manage or report device lifecycle — they must run regardless of
# whether a device is currently open, so they skip the pre-dispatch require_open.
_LIFECYCLE_TOOLS = frozenset({"waveforms.open", "waveforms.close", "waveforms.status"})


_BLOCKING_TOOLS = frozenset({
    "bode.measure", "impedance.measure", "spectrum.measure", "scope.capture",
    "logic.capture", "dmm.measure", "uart.read", "can.receive", "i2c.scan",
})
# Supply last: signals still driving an unpowered board feed current through its inputs.
_OUTPUT_INSTRUMENTS = (
    "awg", "bode", "impedance", "pattern", "dio", "spi", "i2c", "uart", "can", "supply",
)


def _env_seconds(name: str, default: float) -> float:
    value = float(os.environ.get(name, default))
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"{name} must be finite and non-negative")
    return value


def _build_backend(name: str) -> DwfBackend:
    if name == "fake":
        return FakeBackend()
    if name == "pydwf":
        # Imported lazily so unit tests don't require pydwf to import the module.
        from dwf_mcp.backends.pydwf_backend import PydwfBackend
        return PydwfBackend()
    raise ValueError(f"unknown backend {name!r}")


def _all_pins(device: DwfDevice) -> list[str]:
    if device.inventory is None:
        return []
    return device.inventory.all_physical_pins()


class DwfMcpApp:
    """Holds the device, registry, instruments, and tool dispatch. Tests call `call_tool`
    directly; production wires this up to the MCP SDK stdio transport in `main()`."""

    def __init__(self, device: DwfDevice, registry: InstrumentRegistry) -> None:
        self.device = device
        self.registry = registry
        self.instruments: dict[str, Instrument] = {}
        self.artifacts = ArtifactWriter(
            workspace=device.workspace if str(device.workspace) else None
        )
        # Sync device.workspace to whatever ArtifactWriter resolved (covers the temp-dir fallback).
        self.device.workspace = self.artifacts.workspace
        self._tools: dict[str, Any] = {}
        self._tool_schemas: dict[str, dict[str, Any]] = {}
        self._base_policy = device.policy
        self._dispatch_lock = asyncio.Lock()
        self._busy_status: dict[str, Any] | None = None
        self._idle_policy: SafetyPolicy | None = None
        self._failed_off: set[str] = set()  # outputs that would not switch off
        self._max_lease_s = _env_seconds("DWF_MAX_LEASE_S", 4 * 3600)
        self._register_meta_tools()
        self.device.on_close = self._on_device_close

    def _on_device_close(self) -> None:
        self.instruments.clear()

    def _register_meta_tools(self) -> None:
        meta_schema = {"type": "object", "properties": {}}
        defaults = self._base_policy
        open_schema: dict[str, Any] = {
            "type": "object",
            "properties": {
                "device_serial": {
                    "type": "string",
                    "description": "Open a specific device by serial; omit to use the first found.",
                },
                "device_config": {
                    "type": "string",
                    "enum": list(CONFIG_STRATEGIES),
                    "description": (
                        "Hardware configuration strategy. On shared-IO devices "
                        "(Analog Discovery 1/2) buffers trade off, so choose by intent: "
                        "'max_digital_in' before high-rate logic/protocol sniffing, "
                        "'max_analog_in' before long analog records, else 'default'. "
                        "Changing it later requires a close + re-open."
                    ),
                },
                "workspace_dir": {"type": "string"},
                "supply_max_voltage_pos": {
                    "type": "number", "default": defaults.supply_max_voltage_pos,
                    "minimum": 0,
                    "description": "Safety cap (V) for the positive supply and DIO levels.",
                },
                "supply_max_voltage_neg": {
                    "type": "number", "default": defaults.supply_max_voltage_neg,
                    "maximum": 0,
                    "description": "Safety cap (V) for the negative supply, e.g. -5.",
                },
                "supply_max_current": {
                    "type": "number", "default": defaults.supply_max_current,
                    "minimum": 0,
                    "description": "Safety cap (A) for supply current limits.",
                },
                "awg_max_amplitude": {
                    "type": "number", "default": defaults.awg_max_amplitude,
                    "minimum": 0,
                    "description": "Safety cap (V) for AWG peak output: |offset| + amplitude.",
                },
            },
            # A misspelled safety cap must fail, not silently leave the default in place.
            "additionalProperties": False,
        }
        keep_alive_schema: dict[str, Any] = {
            "type": "object",
            "required": ["duration_s"],
            "properties": {
                "duration_s": {
                    "type": "number", "minimum": 0, "maximum": self._max_lease_s,
                    "description": "Seconds from now to hold outputs on; 0 ends the lease.",
                },
            },
            "additionalProperties": False,
        }
        for name, handler, schema in [
            ("waveforms.open", self._tool_open, open_schema),
            ("waveforms.close", self._tool_close, meta_schema),
            ("waveforms.status", self._tool_status, meta_schema),
            ("waveforms.keep_alive", self._tool_keep_alive, keep_alive_schema),
            ("waveforms.list_pins", self._tool_list_pins, meta_schema),
        ]:
            self._tools[name] = self._wrap_meta_handler(handler)
            self._tool_schemas[name] = schema

    @staticmethod
    def _wrap_meta_handler(handler: Any) -> Any:
        """Wrap a meta-tool handler so it silently ignores on_record_chunk."""
        async def wrapper(on_record_chunk: Any = None, **kwargs: Any) -> Any:
            return await handler(**kwargs)
        return wrapper

    def register_instrument(self, cls: type[Instrument]) -> None:
        """Register an instrument class; the instance is created lazily on first tool call.
        Walks cls.tools to register `{instrument.name}.{suffix}` handlers + their schemas."""
        self.registry.register(cls)
        for suffix, (method_name, schema) in cls.tools.items():
            tool_name = f"{cls.name}.{suffix}"
            self._tools[tool_name] = self._make_instrument_handler(cls.name, method_name)
            self._tool_schemas[tool_name] = schema

    def _make_instrument_handler(self, instrument_name: str, method_name: str) -> Any:
        async def handler(
            on_record_chunk: Any = None,
            **kwargs: Any,
        ) -> Any:
            instrument = self._get_or_create_instrument(instrument_name)
            method = getattr(instrument, method_name)
            if method_name == "record_start" and on_record_chunk is not None:
                kwargs["on_chunk"] = on_record_chunk
            if f"{instrument_name}.{method_name}" in _BLOCKING_TOOLS:
                return await run_blocking(self.device.poll_lock, method, **kwargs)
            result = method(**kwargs)
            if asyncio.iscoroutine(result):
                return await result
            return result
        return handler

    def _get_or_create_instrument(self, name: str) -> Instrument:
        if name not in self.instruments:
            # Construction may touch hardware (e.g. Supply discovers nodes); ensure
            # the device is open so we surface a clean DwfDeviceLost rather than a
            # backend exception escaping from __init__.
            self.device.require_open()
            if (self.device.profile is not None
                    and name not in self.device.profile.supported_instruments):
                raise InstrumentNotConfigured(
                    f"instrument {name!r} is not available on this device "
                    f"({self.device.profile.name})"
                )
            cls = self.registry.get_class(name)
            self.instruments[name] = cls(device=self.device, artifacts=self.artifacts)
        return self.instruments[name]

    async def call_tool(
        self,
        name: str,
        args: dict[str, Any],
        on_record_chunk: Any = None,
    ) -> dict[str, Any]:
        # Status can report the pre-call snapshot without probing a busy SDK
        # handle or iterating claims that a worker may be updating.
        if name == "waveforms.status" and self._busy_status is not None:
            return {**self._busy_status, "idle_remaining_s": self.device.idle_remaining_s}
        async with self._dispatch_lock:
            return await self._dispatch(name, args, on_record_chunk)

    def _check_output_engine(self, name: str, args: dict[str, Any]) -> None:
        """Patterns and transmitting protocols share one output engine, and starting
        either silently stops the other. Refuse instead."""
        instrument, _, method = name.partition(".")
        if name == "pattern.start":
            for other in ("uart", "spi", "i2c", "can"):
                if other in self.instruments and self.instruments[other].is_driving():
                    raise PinAllocationError(
                        f"{other} is using the digital output engine, and a pattern would "
                        "stop it. Call waveforms.close to free the engine."
                    )
            return
        transmits = instrument in ("spi", "i2c", "can") or (
            instrument == "uart" and args.get("tx_pin")
        )
        pattern = self.instruments.get("pattern")
        if method == "configure" and transmits and pattern and pattern.is_driving():
            raise PinAllocationError(
                f"a pattern is running, and {instrument} would stop it: they share the "
                "digital output engine. Call pattern.stop on every running pin first."
            )

    async def _dispatch(
        self, name: str, args: dict[str, Any], on_record_chunk: Any
    ) -> dict[str, Any]:
        try:
            handler = self._tools[name]
        except KeyError:
            raise ValueError(f"unknown tool {name!r}") from None
        # Idle-close first: require_open() below stamps activity, which would hide
        # the idle time. Armed only for a positive timeout, and never while another
        # call is running or a background capture still holds data. Uses the full close path so that
        # outputs are switched off, not just the handle dropped.
        if (
            self.device.idle_timeout_s > 0
            and self.device.idle_expired
            and not any(i.has_open_session() for i in self.instruments.values())
        ):
            previous = self.device.policy
            await self._tool_close()
            # Preserve tighter limits across an implicit close, but never
            # silently carry elevated permissions into a new hardware session.
            base = self._base_policy
            self._idle_policy = SafetyPolicy(
                supply_max_voltage_pos=min(previous.supply_max_voltage_pos,
                                           base.supply_max_voltage_pos),
                supply_max_voltage_neg=max(previous.supply_max_voltage_neg,
                                           base.supply_max_voltage_neg),
                supply_max_current=min(previous.supply_max_current, base.supply_max_current),
                awg_max_amplitude=min(previous.awg_max_amplitude, base.awg_max_amplitude),
                require_explicit_enable=base.require_explicit_enable,
            )
        # Detect a closed/unplugged/idle-expired device before dispatching an
        # instrument tool, so it returns a clean DwfDeviceLost instead of a raw
        # backend error. is_open probes the live link; on loss DwfDevice clears
        # its info + allocator, and we drop instrument state here. Lifecycle tools
        # (open/close/status) must run regardless of device state.
        if name not in _LIFECYCLE_TOOLS:
            try:
                self.device.require_open()
            except DwfDeviceLost as exc:
                self._reset_after_device_lost()
                return self._error_payload(exc)
        # Give every live instrument a chance to reap idle/background state (e.g.
        # orphan sniff sessions) regardless of which tool was called.
        for instrument in list(self.instruments.values()):
            instrument.tick_idle()
        self._busy_status = {**self._status(), "busy": name}
        try:
            self._check_output_engine(name, args)
            result = await handler(on_record_chunk=on_record_chunk, **args)
            return cast(dict[str, Any], result)
        except tuple(_ERROR_TYPES.keys()) as exc:
            if isinstance(exc, DwfDeviceLost):
                self._reset_after_device_lost()
            return self._error_payload(exc)
        except Exception as exc:
            if name == "waveforms.open":  # it never opened, so it can't have been lost
                log.exception("waveforms.open failed")
                return self._error_payload(exc)
            # A handler raised something unexpected. If the device vanished
            # mid-call, surface it as a clean DwfDeviceLost and reset; otherwise
            # it's a genuine error — re-raise it unchanged (no false teardown).
            if not self.device.is_open:
                self._reset_after_device_lost()
                return self._error_payload(
                    DwfDeviceLost("device lost during operation (unplug or communication failure)")
                )
            raise
        finally:
            self._busy_status = None
            # A call that outlasts the timeout is activity, not idle time.
            if name not in _LIFECYCLE_TOOLS and self.device.is_open:
                self.device.mark_activity()

    def _reset_after_device_lost(self) -> None:
        """Drop server-side instrument state after the device disappears. The
        cached device info and allocator claims are already cleared by
        DwfDevice.is_open; this clears the instrument cache so a re-open is clean."""
        self.instruments.clear()

    @staticmethod
    def _error_payload(exc: Exception) -> dict[str, Any]:
        return {
            "error": {
                "type": _ERROR_TYPES.get(type(exc), type(exc).__name__),
                "message": str(exc),
                "details": getattr(exc, "details", {}),
            }
        }

    async def _tool_open(self, **kwargs: Any) -> dict[str, Any]:
        requested_serial = kwargs.get("device_serial")
        requested_config = kwargs.get("device_config")
        # Validate the strategy up front so a bad value is a clean error, not a
        # deep ValueError mislabeled as device-lost during open.
        if requested_config is not None and requested_config not in CONFIG_STRATEGIES:
            return self._error_payload(ValueError(
                f"unknown device_config {requested_config!r}; expected one of {CONFIG_STRATEGIES}"
            ))
        policy_fields = {
            f: kwargs.pop(f) for f in [
                "supply_max_voltage_pos", "supply_max_voltage_neg", "supply_max_current",
                "awg_max_amplitude", "require_explicit_enable",
            ] if f in kwargs
        }
        policy = dataclasses.replace(self._idle_policy or self._base_policy, **policy_fields)
        already_open = self.device.is_open
        if already_open:
            current_serial = self.device._info.serial if self.device._info else None
            if requested_serial not in (None, current_serial):
                return self._error_payload(DwfDeviceLost(
                    "a device is already open; close it before opening a different serial"
                ))
            # device_config is a hardware choice latched at open; a reopen is
            # idempotent and cannot change it, so reject a conflicting request
            # rather than silently returning the device on the old config.
            def _norm(c: str | None) -> str | None:
                return None if c in (None, "default") else c
            if (requested_config is not None
                    and _norm(requested_config) != _norm(self.device._config_request)):
                return self._error_payload(DwfDeviceLost(
                    "a device is already open; close it before changing device_config"
                ))
            if any(getattr(self.device.policy, f) != v for f, v in policy_fields.items()):
                return self._error_payload(SafetyViolation(
                    "a device is already open; close it before changing safety limits"
                ))
        workspace_dir = kwargs.pop("workspace_dir", None)
        if workspace_dir:
            self.device.workspace = Path(workspace_dir)
            self.artifacts = ArtifactWriter(workspace=self.device.workspace)
        serial = kwargs.pop("device_serial", None)
        device_config = kwargs.pop("device_config", None)
        info = self.device.open(serial=serial, device_config=device_config)
        if not already_open:
            self.device.policy = policy
            self._idle_policy = None
            self._failed_off.clear()
        return {
            "policy": dataclasses.asdict(self.device.policy),
            "device": {
                "serial": info.serial,
                "model": info.model,
                "firmware": info.firmware,
                "sample_rate_max_hz": info.sample_rate_max_hz,
                "dio_count": info.dio_count,
                "digital_in_buffer_max": info.digital_in_buffer_max,
                "analog_in_buffer_max": info.analog_in_buffer_max,
            },
            "workspace": str(self.device.workspace),
        }

    async def _tool_close(self) -> dict[str, Any]:
        self._idle_policy = None
        for name, instrument in sorted(
            self.instruments.items(), key=lambda item: item[0] == "supply"  # supply last
        ):
            self._switch_off(name, instrument, instrument.release)
        self.instruments.clear()
        self.device.close()
        if self._failed_off:
            return {"closed": True, "failed_to_switch_off": sorted(self._failed_off)}
        return {"closed": True}

    def _switch_off(self, name: str, instrument: Instrument, action: Callable[[], None]) -> bool:
        """Run one release or disarm. A failure must not keep the other outputs on, so
        it is reported in status and the safety log instead of raised."""
        try:
            action()
        except Exception as exc:
            if name not in self._failed_off:
                log.exception("Failed to switch off %s", name)
                if instrument.is_driving():
                    self._failed_off.add(name)
                    self.device.log_switch_off_failure(name, exc)
            return False
        self._failed_off.discard(name)
        return True

    def _status(self) -> dict[str, Any]:
        # Drop any that a later call switched off. After a close there is nothing to ask.
        self._failed_off -= {
            name for name, i in self.instruments.items() if not i.is_driving()
        }
        return {**self.device.status(), "failed_to_switch_off": sorted(self._failed_off)}

    async def output_watchdog(self, timeout: float) -> None:
        """Disarm idle outputs. A finished, uncollected capture does not hold them on."""
        disarmed_at = None
        while True:
            await asyncio.sleep(min(timeout, 1.0))
            async with self._dispatch_lock:
                if any(i.is_recording() for i in self.instruments.values()):
                    self.device.mark_activity()
                    continue
                last = self.device._last_activity
                if last is None or last == disarmed_at or not self.device.idle_expired:
                    continue
                disarmed_at = last
                for name in _OUTPUT_INSTRUMENTS:
                    if name in self.instruments:
                        instrument = self.instruments[name]
                        was_driving = instrument.is_driving()
                        if not self._switch_off(name, instrument, instrument.disarm):
                            disarmed_at = None  # retry on the next tick
                        elif was_driving:
                            self.device.log_output_timeout(name, timeout)

    @asynccontextmanager
    async def lifespan(self, server: Any) -> AsyncIterator[dict[str, Any]]:
        timeout = _env_seconds("DWF_OUTPUT_TIMEOUT_S", self.device.idle_timeout_s)
        # One setting for both, or the idle close would cut the power at its own default.
        self.device.idle_timeout_s = timeout
        watchdog = asyncio.create_task(self.output_watchdog(timeout)) if timeout else None
        try:
            yield {}
        finally:
            with CancelScope(shield=True):
                if watchdog is not None:
                    watchdog.cancel()
                    await asyncio.gather(watchdog, return_exceptions=True)
                async with self._dispatch_lock:
                    await self._tool_close()

    async def _tool_status(self) -> dict[str, Any]:
        return self._status()

    async def _tool_keep_alive(self, duration_s: float) -> dict[str, Any]:
        if type(duration_s) not in (float, int) or not 0 <= duration_s <= self._max_lease_s:
            raise SafetyViolation(
                f"duration_s must be a number from 0 to {self._max_lease_s:g} (DWF_MAX_LEASE_S)"
            )
        self.device.set_lease(duration_s)
        return {
            "outputs_off_in_s": self.device.idle_remaining_s,
            "max_duration_s": self._max_lease_s,
        }

    async def _tool_list_pins(self) -> dict[str, Any]:
        info = self.device.require_open()
        assert self.device.profile is not None  # guaranteed once the device is open
        return {
            "all_pins": _all_pins(self.device),
            "claimed": self.device.allocator.claimed_pins(),
            "resource_groups": [
                {"name": g.name, "pins": sorted(g.pins), "exclusive": g.exclusive}
                for g in self.device.allocator.resource_groups
            ],
            "limits": {
                "dio_count": info.dio_count,
                "analog_in_channels": info.analog_in_channels,
                "user_awg_channels": self.device.profile.user_awg_count,
                "sample_rate_max_hz": info.sample_rate_max_hz,
            },
        }


_SERVER_INSTRUCTIONS = (
    "dwf-mcp drives a Digilent WaveForms device (scope, AWG, supply, logic, "
    "protocol engines, and a spectrum/bode/impedance analyzer trio). Before any "
    "measurement, read resource `dwf://cookbook/index` to pick the tool + settings + "
    "wiring; hardware gotchas (settle-before-arm, stale first read, grounding) are in "
    "`dwf://cookbook/bench`. The cookbook writes tools as `scope.capture`; call them "
    "as `scope_capture`."
)

_COOKBOOK_URI_PREFIX = "dwf://cookbook/"


def cookbook_resource_handlers() -> tuple[Any, Any]:
    """Return (list_fn, read_fn) for cookbook resources, independent of MCP SDK URL
    types so they are unit-testable. list_fn() -> list[types.Resource];
    read_fn(uri_str) -> markdown."""
    from dwf_mcp import cookbook

    _titles = {
        "index": "Cookbook index — intent → tool/recipe",
        "freq-domain": "Frequency-domain recipes (spectrum/bode/impedance)",
        "time-domain": "Time-domain recipes (scope/awg/supply/dmm/dio/logic/pattern)",
        "protocols": "Protocol recipes (i2c/spi/uart/can)",
        "bench": "Bench reference (wiring/gating/gotchas)",
    }

    async def list_fn() -> list[Any]:
        from mcp import types
        return [
            types.Resource(
                uri=f"{_COOKBOOK_URI_PREFIX}{n}",  # type: ignore[arg-type]
                name=n,
                description=_titles[n],
                mimeType="text/markdown",
            )
            for n in cookbook.doc_names()
        ]

    async def read_fn(uri_str: str) -> str:
        if not uri_str.startswith(_COOKBOOK_URI_PREFIX):
            raise ValueError(f"not a cookbook resource: {uri_str}")
        name = uri_str[len(_COOKBOOK_URI_PREFIX):]
        return cookbook.read_doc(name)  # KeyError on unknown

    return list_fn, read_fn


def build_app(
    backend_name: str | None = None,
    workspace: str | None = None,
    idle_timeout_s: float = 600.0,
    enable_vcd: bool | None = None,
) -> DwfMcpApp:
    backend_name = backend_name or os.environ.get("DWF_BACKEND", "pydwf")
    workspace = workspace or os.environ.get("DWF_WORKSPACE")
    if not workspace and not os.access(".", os.W_OK):
        # Desktop clients may launch servers from "/", where captures/ can't be created.
        workspace = tempfile.mkdtemp(prefix="dwf-")
    backend = _build_backend(backend_name)
    allocator = PinAllocator()  # resource groups configured at device open
    device = DwfDevice(
        backend=backend,
        policy=SafetyPolicy(),
        allocator=allocator,
        workspace=workspace or "",
        idle_timeout_s=idle_timeout_s,
    )
    if enable_vcd is True:
        from dwf_mcp import vcd_writer as _vw
        if not _vw.HAS_VCD:
            raise ImportError(
                "enable_vcd=True but pyvcd is not installed: pip install dwf-mcp[vcd]"
            )
        device.vcd_enabled = True
    elif enable_vcd is False:
        device.vcd_enabled = False
    else:
        from dwf_mcp import vcd_writer as _vw
        device.vcd_enabled = _vw.HAS_VCD
    registry = InstrumentRegistry()
    app = DwfMcpApp(device, registry)
    app.register_instrument(Scope)
    app.register_instrument(Supply)
    app.register_instrument(I2C)
    app.register_instrument(AWG)
    app.register_instrument(Pattern)
    app.register_instrument(DIO)
    app.register_instrument(Logic)
    app.register_instrument(DMM)
    app.register_instrument(SPI)
    app.register_instrument(UART)
    app.register_instrument(CAN)
    app.register_instrument(Sniff)
    app.register_instrument(DecoderInstrument)
    app.register_instrument(Spectrum)
    app.register_instrument(Bode)
    app.register_instrument(Impedance)
    return app


def build_server(app: DwfMcpApp) -> Any:
    """Construct and return the MCP Server with all handlers registered."""
    import base64
    import json as _json

    from mcp import types  # imported lazily
    from mcp.server import Server

    try:
        version = importlib.metadata.version("dwf-mcp")
    except importlib.metadata.PackageNotFoundError:  # running from a source tree
        version = "unknown"
    server: Server = Server(
        "dwf-mcp", version=version, instructions=_SERVER_INSTRUCTIONS, lifespan=app.lifespan
    )

    from dwf_mcp.tool_descriptions import TOOL_DESCRIPTIONS

    # Claude Desktop rejects the whole server if any tool name contains a dot, so
    # clients see `scope_capture` for the internal `scope.capture`.
    wire_names = {name.replace(".", "_"): name for name in app._tools}  # noqa: SLF001

    @server.list_tools()  # type: ignore[no-untyped-call,untyped-decorator]
    async def _list_tools() -> list[types.Tool]:
        return [
            types.Tool(
                name=wire_name,
                description=TOOL_DESCRIPTIONS.get(name, ""),
                inputSchema=app._tool_schemas[name],  # noqa: SLF001
            )
            for wire_name, name in wire_names.items()
        ]

    @server.call_tool()  # type: ignore[untyped-decorator]
    async def _call_tool(name: str, arguments: dict[str, Any]) -> Any:
        if name not in wire_names:
            raise ValueError(f"unknown tool {name!r}")
        mcp_session = server.request_context.session

        async def on_chunk(record_id: str, chunk: Any) -> None:
            import numpy as np
            arr = np.asarray(chunk)
            await mcp_session.send_log_message(
                level="info",
                data=_json.dumps({
                    "event": "record_chunk",
                    "record_id": record_id,
                    "n_samples": int(arr.shape[0]),
                    "dtype": str(arr.dtype),
                    "shape": list(arr.shape),
                    "data_b64": base64.b64encode(arr.tobytes()).decode(),
                }),
            )

        result = await app.call_tool(wire_names[name], arguments, on_record_chunk=on_chunk)
        # Successful record_stop responses also have an "error" field.
        if isinstance(result.get("error"), dict) and "type" in result["error"]:
            return types.CallToolResult(
                isError=True, structuredContent=result,
                content=[types.TextContent(type="text", text=_json.dumps(result))],
            )
        return result

    _cb_list, _cb_read = cookbook_resource_handlers()

    @server.list_resources()  # type: ignore[no-untyped-call,untyped-decorator]
    async def _list_resources() -> list[types.Resource]:
        return cast(list[types.Resource], await _cb_list())

    @server.read_resource()  # type: ignore[no-untyped-call,untyped-decorator]
    async def _read_resource(uri: Any) -> str:
        return cast(str, await _cb_read(str(uri)))

    return server


def main() -> None:
    """Stdio MCP transport entry point. Wires DwfMcpApp into the mcp SDK."""
    logging.basicConfig(level=logging.INFO)
    from mcp.server.stdio import stdio_server

    _vcd_env = os.environ.get("DWF_ENABLE_VCD")
    _enable_vcd: bool | None = None
    if _vcd_env == "1":
        _enable_vcd = True
    elif _vcd_env == "0":
        _enable_vcd = False
    app = build_app(enable_vcd=_enable_vcd)
    server = build_server(app)

    async def _run() -> None:
        async with stdio_server() as (reader, writer):
            await server.run(reader, writer, server.create_initialization_options())

    asyncio.run(_run())


if __name__ == "__main__":
    main()
