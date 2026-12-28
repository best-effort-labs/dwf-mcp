# Changelog

## 0.5.0

The first release on PyPI. Install it with `uvx dwf-mcp`. Checked on an Analog Discovery 3; the changes since 0.4.0 have not been run on other models.

### Changes to know about when upgrading

- **Tool names use underscores over MCP**: `scope_capture`, not `scope.capture`. Claude Desktop rejects names with dots.
- **Idle outputs switch off after 10 minutes**, including V+ and V-. Call `waveforms_keep_alive` before a long pause with a board powered, or change `DWF_OUTPUT_TIMEOUT_S`.
- **Safety limits are fixed until the device is closed.** The AWG limit covers offset plus amplitude, and unknown arguments to `waveforms_open` are rejected.
- **A pattern can't run while UART TX, SPI, I2C or CAN is set up**, and the other way round. They share one output engine, and one used to stop the other silently.
- **`logic_configure`, `uart_read` and `can_receive` are refused during a background logic recording or sniff.** The reads used to return made-up data.
- **I2C `pullups` is refused on devices without pull-ups.** It used to do nothing. On the AD3 it pulls up every DIO pin.
- **A capture whose trigger never fires waits up to `timeout_s`**, then captures anyway and reports `triggered: false`. With `timeout_s: 0` it fails instead.
- **I2C reads return `ack` and `nak_count`**, with no data if the device did not answer.

### Added

- A measurement cookbook, served as MCP resources (`dwf://cookbook/index`), and a description for every tool.
- `waveforms_keep_alive`, which holds outputs on through long pauses.
- `failed_to_switch_off` in `waveforms_status` and `waveforms_close`.

### Fixed

- CAN reception never returned a frame, and good frames were counted as errors.
- UART odd and even parity were swapped.
- The SPI decoder read modes 1 and 3 on the wrong clock edge.
- The UART and CAN decoders could miss back-to-back messages.
- Captures, spectra and decoders now use the actual sample rate, not the requested one.
- Logic captures and sniffers returned nothing after an I2C transfer.
- UART and CAN reception stopped after a sniff or logic capture.
- UART, SPI and CAN pins stayed at 3.3 V after being released.
- `dio_set_pull` stayed on after closing the device.
- `awg_upload_custom` did not output the custom waveform.
- Patterns at low frequencies gave no output.
- Logic edge triggers and trigger positions.
- The server starts without WaveForms installed, and `waveforms_open` says what is missing.
- A failed `waveforms_open` reports the real reason instead of "device lost".
- A failed setup could leave an output on without reporting it.
