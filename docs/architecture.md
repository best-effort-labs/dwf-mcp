# Architecture

This document explains how `dwf-mcp` is put together — the layers, the
cross-cutting systems (safety, pin allocation, streaming), and the contracts
between them. It is aimed at developers extending the server and at LLM agents
that need a mental model deeper than the tool list in the README.

## Layered design

```
MCP client (LLM / SDK)
        │  <instrument>.<tool> calls
        ▼
DwfMcpApp (server.py)        — dispatch, error mapping, lifecycle gating
        ▼
Instrument (instruments/*)   — per-domain semantics: claims, gating, artifacts
        ▼
DwfDevice (device.py)        — session: lazy-open, idle close, safety gate
        ▼
DwfBackend (backend.py)      — ABC; FakeBackend (tests) | PydwfBackend (hardware)
        ▼
libdwf / Digilent device (AD3, ADP2230, Digital Discovery, …)
```

Each layer only knows about the one below it. A new instrument is one file under
`instruments/`; a different host device (another Digilent box, or a non-Digilent
analyzer) is one new `DwfBackend` implementation — everything above is reused.

## Server: `DwfMcpApp` (`server.py`)

The app holds the `DwfDevice`, the instrument registry, the lazily-instantiated
instrument instances, and the tool dispatch table. `call_tool(name, args)`:

1. Resolves `<instrument>.<tool>` to a handler.
2. If the idle timeout has passed and no background capture is open, closes the
   device through the same path as `waveforms.close`.
3. For non-lifecycle tools, calls `device.require_open()` — so a closed,
   idle-expired, or never-opened device returns a clean `DwfDeviceLost` instead
   of a raw backend error. The lifecycle tools (`waveforms.open`,
   `waveforms.close`, `waveforms.status`) run regardless of device state.
4. Gives every live instrument a `tick_idle()`
   to reap background state (e.g. orphan sniff sessions).
5. Dispatches, then maps known exceptions
   (`SafetyViolation`, `PinAllocationError`, `DwfDeviceLost`,
   `InstrumentNotConfigured`) to `{"error": {type, message, details}}` result
   dicts. MCP clients receive both structured content and `isError=true`.
   On `DwfDeviceLost` it also clears the instrument cache so a re-open
   starts clean. Unknown exceptions propagate unless the device is found to be
   gone (see [Device loss](troubleshooting.md#device-loss--unplug)).

The dispatcher serializes foreground calls. During a call, `waveforms.status`
returns a pre-call snapshot with the active tool in `busy`. Long acquisitions and
sweeps run in a worker. Background recording polls share the device lock during
SDK access and can run between acquisition waits. Cancellation interrupts these
waits and joins the worker before another tool can use the device. An SDK call
already in progress must return before cleanup can finish.

Instruments are instantiated on first use and cached. Each declares a class-level
`tools: dict[str, (method_name, json_schema)]` from which the tool surface is
auto-derived — adding a method + schema entry exposes a new MCP tool.

## Device & session lifecycle (`device.py`)

One device per server instance. `DwfDevice` is a thin session wrapper:

- **Lazy open.** `waveforms.open(workspace_dir?, device_serial?, device_config?,
  <safety policy kwargs>)` enumerates and opens the first AD3 (or a matching
  serial). Re-open is idempotent. Workspace defaults to an OS temp dir.
- **Idle close.** After `idle_timeout_s` (default 600 s) without instrument
  activity, the next call closes the handle unless a capture is outstanding.
  An instrument call then returns `DwfDeviceLost`. On reopen, omitted limits
  retain the stricter of the last session and the server defaults.
- **Output watchdog.** During the MCP server lifespan, `DWF_OUTPUT_TIMEOUT_S`
  defaults to the idle timeout and sets both this timer and the idle close. Zero
  disables both. `waveforms.keep_alive(duration_s)` holds both off until a deadline,
  up to `DWF_MAX_LEASE_S`. It is one lease for the whole bench, so a signal's
  hold cannot outlast the supply's. After inactivity it
  stops AWG and supply outputs, releases pattern and DIO drivers, and resets
  protocol engines, logging each as `output_timeout`. A running recording counts
  as activity; finished recordings remain collectible. The timer waits for
  foreground operations and retries failed disarms. Server shutdown also
  invokes the close path, including on transport disconnect.
- **Explicit close.** `waveforms.close()` releases the handle and clears all
  instrument + allocator state.
- **`require_open()`** raises `DwfDeviceLost` when `is_open` is false.
- **`gate_output(kind, **params)`** is the single safety choke point (below).

There is no on-disk session state; OS handle cleanup on process death is
sufficient. DWF access is single-threaded.

## Device profiles & configuration (`devices/profiles.py`, `devices/configs.py`)

The server supports three device families (classic Analog Discovery, Digital
Discovery, and the Analog Discovery Pro 2230). `resolve_profile(devid)` maps the
device-type id (**2 = AD1, 3 = AD2, 10 = AD3, 4 = Digital Discovery,
14 = ADP2230**) to a `DeviceProfile` (supported instruments, pin topology,
electrical properties);
the pin inventory is then refined from the live capability query at open. This
keeps instrument code device-agnostic.

### Classic Analog Discovery (AD1/AD2/AD3)

WaveForms devices expose several hardware **configurations** that partition the
FPGA's block RAM differently — a big DigitalIn record buffer at the cost of
smaller output buffers, and so on. On the shared-IO AD1/AD2 these are real
tradeoffs; the independent-IO AD3 can max everything in its default config. The
configuration is fixed at *open*, so the caller declares **intent** via a
`device_config` strategy and `resolve_config_index` picks the concrete index from
that device's config table — `max_digital_in` is config 7 on an AD2 but 3 on an
AD3, and the caller shouldn't have to know that.

| Strategy | Picks | Use when |
|----------|-------|----------|
| `default` (or omitted) | SDK default (returns `None`, doesn't force an index) | Self-stimulus tests (AWG+scope, pattern+logic). A balanced config is required — a max-*input* strategy shrinks the matching **output** buffer on shared-IO devices and starves the source. |
| `max_digital_in` | largest DigitalIn buffer (tie-broken by AnalogIn) | High-rate logic/sniff capture, to avoid DigitalIn overflow on the small-buffer AD1/AD2 (e.g. drove a sniff `lost_samples` 4096-overflow → 0). |
| `max_analog_in` | largest AnalogIn buffer (mirror image) | Long analog-only record. |

`DWF_DEVICE_CONFIG` is a raw-index override (env), device-specific — an escape
hatch for diagnostics, not a normal path. It bypasses strategy resolution
entirely, so an index a device lacks will fail the open.

### Digital Discovery (devid 4)

Digital Discovery is a digital-only logic analyzer. Supported instruments:
`dio`, `logic`, `pattern` (no analog scope, AWG, or supply). Pin topology is
dual-bank: `din0..din23` (input-only logic analyzer inputs) and
`dio24..dio39` (bidirectional general-purpose I/O). The `PinBank` model in
`devices/profiles.py` and `inventory.subsystem_bit(pin, subsystem)` implement
this topology.

**Subsystem-aware addressing:** DigitalIO/DigitalOut use bank-relative indexing
(e.g., `dio24` → bit 0 in the 16-bit DIO bank), while DigitalIn (logic)
uses the global inputOrder layout (e.g., `dio24` → bit 24, `din0` → bit 0).
The inventory's `subsystem_bit` method routes to the right coordinate space.

**Capability detection at open:** The device reports whether it has analog
capability (`has_analog_in`, always false for DD), input-rate limits
(`digital_in_rate_max_hz`, 800 MHz for DD), and electrical options
(`dio_pull_supported`, `dio_drive_supported`). The analog-less open path
skips analog subsystem initialization.

**Electrical configuration:** `dio.set_voltage` (1.2–3.3 V, set via AnalogIO
despite no analog channels) applies uniformly to all DIO pins. `dio.set_pull`
routes per-pin DIO RMW to bank 0 (pins 24–31) and bank 1 (pins 32–39), but
applies to DIN pins globally (DINPP register affects all 24 inputs together).
`dio.set_drive` is raw via `FDwfDigitalIODriveSet`. These paths are generic
across all devices (AD3, ADP2230, DD) with analog IO present.

**Logic: 24-channel DigitalIn @ 800 MHz.** The sample format (16-bit vs.
32-bit) is auto-selected: 16-bit if all captured pins are in `din0..din15` or
`dio24..dio31`, otherwise 32-bit. Captures spanning `dio32..dio39` are not yet
supported pending hardware verification.

### Analog Discovery Pro 2230 (devid 14)

A full mixed-signal instrument (`_ALL_INSTRUMENTS`): scope, AWG, supply, logic,
pattern, DIO, and protocols. Differences from the classic AD3 worth knowing:

- **One user AWG.** Only `W1` is user-accessible (one BNC); the SDK reports
  `analogOut.count() == 3`, but the other two channels are internal — the profile
  caps `user_awg_count` at 1.
- **Programmable analog supplies** (V+ 0.5–5 V, V− −0.5…−5 V), but a **fixed
  3.3 V LVCMOS DIO** rail (5 V-tolerant input). There is no adjustable DIO
  voltage here — that is a Digital Discovery feature.
- **Bank-global DIO pull.** `dio.set_pull` applies to the whole 16-pin DIO bank,
  not a single pin: the SDK expands a one-bit set to `0xFFFF`. `set_pull` detects
  this granularity from `pullInfo` and writes the whole bank (vs. the per-pin
  read-modify-write path on the Digital Discovery).

## Safety model (`policy.py` + `device.gate_output`)

A `SafetyPolicy` is latched at `waveforms.open` and is immutable until close —
changing limits requires close + reopen, with no escape hatch. Fields:

| Field | Bounds |
|-------|--------|
| `supply_max_voltage_pos` / `supply_max_voltage_neg` | programmable rails |
| `supply_max_current` | rail current limit |
| `awg_max_amplitude` | AWG peak output: \|offset\| + amplitude |
| `supply_max_voltage_pos` | DIO, pattern and protocol outputs at the active digital rail |
| `require_explicit_enable` | outputs never auto-energize |

**Every operation that can make an output go live routes through
`device.gate_output(kind, ...)`**, which checks the policy, raises
`SafetyViolation` on rejection, and appends a JSON line to
`<workspace>/dwf-safety.log` (accepted *and* rejected). Current gate kinds:
`supply_enable`, `awg_start`, `pattern_start`, `dio_set`, `dio_voltage`, `protocol_drive`.

Two subtleties worth knowing when adding output paths:

- **Staging vs. energizing.** `supply.set` stages a setpoint without gating while
  the rail is *disabled* (the gate fires at `enable`). But changing the setpoint
  of an *already-enabled* rail writes live hardware, so that path gates too. The
  AWG checks a live update before stopping the channel, writing the settings,
  and restarting on success. A partial supply write invalidates the setpoint.
  If the current setting is ambiguous, retry with an explicit current limit.
- **The invariant is "live output ⇒ gated."** If you add a method that enables or
  changes a live output, it must call `gate_output` before touching hardware.

## Pin allocation (`allocator.py`)

`PinAllocator` enforces mutual exclusion on physical DIO/analog pins **and** on
virtual resources (`digital_in`, `i2c_engine`, `uart_engine`, the W1/W2 clock
domain, …). Instruments `claim(instrument_name, [pins])` at configure time;
overlapping claims raise `PinAllocationError` *before* any DWF call. AD3 hardware
constraints (shared clock domains, co-sampled analog channels) are encoded as
`AD3_RESOURCE_GROUPS` that the allocator also checks.

DIO holds a claim on every driven pin until the driver is disabled. Reading
the level leaves the driver and other claims intact.

When an SDK call fails partway, the instrument undoes what it can. If the undo fails
too, it keeps the pins claimed, reports `is_driving()`, and retries on timeout, on
close, and before it next needs the hardware (protocol configure, `pattern.start`, a
new sweep). A pin that is still being driven must never look free.
If an output cannot be switched off on timeout or close, the others are still tried,
supply last, and the instrument is listed in `failed_to_switch_off` by
`waveforms.status` and `waveforms.close` and logged once as `switch_off_failed`.

Patterns, UART TX, SPI, I2C and CAN share one DigitalOut engine. Measured on an AD3:

- Any DigitalOut Set call stops the whole engine until `configure(True)`. So
  `pattern_configure` only stores settings, and `pattern_start`/`pattern_stop` resume
  the other running patterns.
- Protocols leave settings behind: after a CAN send, a pattern ends within a
  millisecond. So the first pattern to start resets the engine.
- Resetting a protocol leaves its pins driven. The backend records the pins each
  protocol may drive and disables them after the reset.
- A transmitting protocol stops running patterns, and a pattern start stops the
  protocol, so the server refuses whichever comes second. Protocols can run together.

`claim_observe(...)` is the key to concurrent master + sniff: a passive observer
(e.g. `sniff.spi_start`) can share the same wires as an exclusive writer (e.g.
`uart.configure`), because it claims the pins in observe mode rather than exclusively.
The hardware is less separate than the claims: protocol receivers use DigitalIn too, so
every logic configure resets it first (an I2C transfer leaves a trigger that never
fires), and the backend tracks who used it last (`_input_user`): the next UART or CAN call
restarts its receiver, and the next logic capture applies its setup again. Claims for the same instrument key are *replaced* (not
stacked), which is why instruments that own a singular engine (e.g. `logic`
record) carry their own "already running" guard.

## Streaming / record mode (`streaming.py`)

Scope and Logic share record-mode infrastructure for long captures that exceed a
single buffer:

- `RecordingSession` bundles the async poll task, an optional notification task,
  the chunk queue, accumulated chunks, and lost-sample counters.
- `record_loop` polls the backend, reads available samples, runs `process_chunk`
  (which appends to `session.chunks` or writes through to a sync consumer like a
  VCD writer), and enqueues the chunk for live notification.
- `notification_loop` drains the queue to the caller's async `on_chunk` callback.
- `record_stop` cancels the loops, drains the final hardware samples, and calls
  `flush_pending_notifications` so a live subscriber receives the tail of the
  capture (not just the artifact file).

## Observe-mode sniffing (`instruments/sniff.py` + `_async_sniff.py`)

Sniff tools (`spi`, `i2c`, `uart`, `can`) run a DigitalIn record in the
background and decode either after the fact (accumulation) or per-chunk
(`stream_decode: true`, which avoids holding the whole capture in RAM).

- **Memory cap.** `check_memory_cap` rejects a capture projected to exceed
  `MAX_RAW_BYTES` (32 MB). Record mode always stores the full 16-bit digital bank
  (`BYTES_PER_SAMPLE = 16`, one `uint8` per channel per sample), so the bound is
  width-independent — it does **not** scale with the number of decoded pins.
- **Session reaping.** A session that auto-completes but is never `*_stop`'d would
  otherwise leak its allocator claim. `reap_completed_sessions` releases such
  sessions after `SNIFF_REAP_AFTER_S` (300 s); it runs from `Sniff.tick_idle`,
  which the server calls on *every* tool dispatch, so cleanup happens even if the
  client switches to unrelated tools.

## Protocol decoders (`instruments/decoder/`)

Pure-software decoders for SPI/I2C/UART/CAN behind a `Decoder` ABC, with
per-protocol dataclasses for transactions. They run both as the engine behind
observe-mode sniff and as standalone `decoder.*` tools over an existing logic
capture, so the same decode logic serves live and post-hoc workflows.

## Artifacts (`artifacts.py`)

Captures are written to disk; tool results return **paths plus a summary, never
raw samples inline**. Formats: `.npz` (raw samples), `.parquet` (decoded
transactions, queryable with duckdb), optional `.vcd` (PulseView/GTKWave), and a
`.json` sidecar (full config + safety-policy snapshot + pin allocation +
summary) written alongside every capture.

## Backend contract (`backend.py`, `backends/`)

`DwfBackend` is the ABC both backends implement. `FakeBackend` is an in-memory
stand-in for unit tests with canned-data and status-sequence setters;
`PydwfBackend` talks to real hardware via `pydwf`. When adding a backend method,
keep the two in contract — a fake that diverges from real hardware lets tests
pass while hardware misbehaves (see the SPI `transfer_type`/chip-select handling
for a worked example of why the wire-level contract matters).

`is_open` reflects whether a handle is held, not live USB presence — see
[Device loss](troubleshooting.md#device-loss--unplug) for why a physical unplug
is *not* detected by a passive probe and what happens instead.
