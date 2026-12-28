"""Without WaveForms installed, opening a device says what to install."""

import ctypes

import pytest

from dwf_mcp.backend import DwfBackendError
from dwf_mcp.backends.pydwf_backend import PydwfBackend


@pytest.mark.parametrize("platform", ["win32", "darwin", "linux"])
def test_missing_library_says_what_to_install(monkeypatch, platform):
    def missing(name):
        raise OSError(f"cannot find {name}")

    monkeypatch.setattr("pydwf.core.dwf_library.sys.platform", platform)
    monkeypatch.setattr(ctypes, "cdll", ctypes.LibraryLoader(missing))
    with pytest.raises(DwfBackendError, match=r"Install WaveForms: .*\(cause: cannot find .*dwf"):
        _ = PydwfBackend()._dwf
