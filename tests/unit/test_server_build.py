from __future__ import annotations

import importlib.metadata
import re

from mcp.shared.memory import create_connected_server_and_client_session

from dwf_mcp.server import build_app, build_server


def test_build_server_registers_all_tools():
    app = build_app(backend_name="fake")
    server = build_server(app)
    assert server.name == "dwf-mcp"
    assert app._tools, "app should have tools registered"


async def test_wire_tool_names_are_accepted_by_strict_clients():
    """Claude Desktop rejects the whole server if any tool name contains a dot."""
    app = build_app(backend_name="fake")
    async with create_connected_server_and_client_session(build_server(app)) as client:
        names = [t.name for t in (await client.list_tools()).tools]
        assert len(set(names)) == len(app._tools)
        assert all(re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", n) for n in names)

        result = await client.call_tool("waveforms_open", {})
        assert not result.isError
        assert "FAKE-AD3-0001" in result.content[0].text
        # Suffixes that already contain an underscore must still dispatch.
        result = await client.call_tool("waveforms_list_pins", {})
        assert not result.isError

        assert (await client.call_tool("no_such_tool", {})).isError


def test_build_app_starts_from_an_unwritable_directory(tmp_path, monkeypatch):
    monkeypatch.delenv("DWF_WORKSPACE", raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("os.access", lambda *a, **k: False)  # chmod wouldn't stop root
    app = build_app(backend_name="fake")
    assert app.device.workspace.is_absolute()
    assert not list(tmp_path.iterdir())
    assert (app.device.workspace / "captures").is_dir()


def test_server_reports_its_own_version(monkeypatch):
    app = build_app(backend_name="fake")
    options = build_server(app).create_initialization_options()
    assert options.server_version == importlib.metadata.version("dwf-mcp")

    def not_installed(_name):
        raise importlib.metadata.PackageNotFoundError

    monkeypatch.setattr(importlib.metadata, "version", not_installed)
    options = build_server(app).create_initialization_options()
    assert options.server_version == "unknown"
