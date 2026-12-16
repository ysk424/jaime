"""Offline unit tests for the Jaime Python 3.13 SimConnect foundation."""

from __future__ import annotations

import struct
from pathlib import Path

import pytest

from simconnect import (
    DATATYPE_STRING256,
    SIMCONNECT_DLL_ENV,
    MockSimConnect,
    default_dll_search_paths,
    resolve_simconnect_dll_path,
)
from simconnect.datadef import DataDefinition
from simconnect.dll import _PE_MACHINE_AMD64, _PE_MACHINE_I386, _read_pe_machine, load_simconnect_dll
from simconnect.scdefs import _decls
import test_simconnect


def _write_fake_pe(path: Path, machine: int) -> None:
    buf = bytearray(128)
    buf[0:2] = b"MZ"
    struct.pack_into("<I", buf, 60, 64)
    buf[64:68] = b"PE\x00\x00"
    struct.pack_into("<H", buf, 68, machine)
    path.write_bytes(bytes(buf))


def test_resolve_dll_explicit_and_env_priority(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    dll_a = tmp_path / "a" / "SimConnect.dll"
    dll_b = tmp_path / "b" / "SimConnect.dll"
    dll_a.parent.mkdir()
    dll_b.parent.mkdir()
    dll_a.write_bytes(b"MZ")
    dll_b.write_bytes(b"MZ")

    monkeypatch.setenv(SIMCONNECT_DLL_ENV, str(dll_b))
    assert resolve_simconnect_dll_path(dll_a) == dll_a.resolve()
    assert resolve_simconnect_dll_path() == dll_b.resolve()
    # Directory containing SimConnect.dll should also resolve cleanly
    assert resolve_simconnect_dll_path(dll_a.parent) == dll_a.resolve()


def test_resolve_dll_missing_raises_clear_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    missing = tmp_path / "does_not_exist.dll"
    monkeypatch.setenv(SIMCONNECT_DLL_ENV, str(missing))
    with pytest.raises(FileNotFoundError, match=SIMCONNECT_DLL_ENV):
        resolve_simconnect_dll_path()


def test_default_search_paths_include_msfs2024_sdk(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MSFS2024_SDK", r"D:\CustomMSFS2024SDK")
    paths = [str(p) for p in default_dll_search_paths()]
    assert any("CustomMSFS2024SDK" in p for p in paths)
    assert any("MSFS 2024 SDK" in p for p in paths)


def test_pe_architecture_detection_blocks_32bit_on_64bit_python(tmp_path: Path) -> None:
    dll32 = tmp_path / "SimConnect32.dll"
    dll64 = tmp_path / "SimConnect64.dll"
    _write_fake_pe(dll32, _PE_MACHINE_I386)
    _write_fake_pe(dll64, _PE_MACHINE_AMD64)

    assert _read_pe_machine(dll32) == _PE_MACHINE_I386
    assert _read_pe_machine(dll64) == _PE_MACHINE_AMD64

    with pytest.raises(OSError, match="32-bit SimConnect.dll"):
        load_simconnect_dll(dll32)


def test_decls_tolerates_missing_legacy_exports_but_enforces_core() -> None:
    class FakeFn:
        restype = None
        argtypes = None

    class MinimalCoreDll:
        SimConnect_Open = FakeFn()
        SimConnect_Close = FakeFn()
        SimConnect_CallDispatch = FakeFn()
        SimConnect_AddToDataDefinition = FakeFn()
        SimConnect_RequestDataOnSimObject = FakeFn()
        SimConnect_SetDataOnSimObject = FakeFn()
        SimConnect_MapClientEventToSimEvent = FakeFn()
        SimConnect_TransmitClientEvent = FakeFn()

    decls = _decls(MinimalCoreDll())
    assert "Open" in decls
    assert "TransmitClientEvent" in decls
    assert "Text" not in decls  # deprecated optional export omitted cleanly

    class BrokenDll:
        SimConnect_Open = FakeFn()

    with pytest.raises(OSError, match="missing required core exports"):
        _decls(BrokenDll())


def test_datadef_pack_string256_accepts_python_str() -> None:
    sc = MockSimConnect()
    dd = DataDefinition.create(sc, [{"name": "TITLE", "type": DATATYPE_STRING256}], settable=False)
    packed = dd._pack_data({"TITLE": "Cessna 172 Skyhawk"})
    assert getattr(packed, "TITLE") == b"Cessna 172 Skyhawk"


def test_cli_mock_end_to_end() -> None:
    rc = test_simconnect.main(["--mock", "--heading", "270", "--timeout", "1.0"])
    assert rc == 0
