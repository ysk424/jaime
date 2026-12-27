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


def test_resolve_dll_prefers_msfs2024_input_event_capable_dll(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import simconnect.dll as dll_mod

    legacy_dll = tmp_path / "legacy" / "SimConnect.dll"
    modern_dll = tmp_path / "modern" / "SimConnect.dll"
    legacy_dll.parent.mkdir()
    modern_dll.parent.mkdir()
    legacy_dll.write_bytes(b"MZ_LEGACY_SIMCONNECT")
    modern_dll.write_bytes(b"MZ_MSFS2024_SimConnect_EnumerateInputEvents_SimConnect_SetInputEvent")

    monkeypatch.delenv(SIMCONNECT_DLL_ENV, raising=False)
    monkeypatch.setattr(dll_mod, "default_dll_search_paths", lambda: [legacy_dll, modern_dll])

    assert resolve_simconnect_dll_path() == modern_dll.resolve()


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


def test_get_simdata_fetches_fresh_value_on_repeated_calls() -> None:
    """Regression test: repeated get_simdata() calls must wait for a fresh reply, not return cached data."""
    import itertools
    from simconnect.sc import SimConnect

    sc = object.__new__(SimConnect)
    sc._datadefs = {}
    sc._reqid_iter = itertools.count()
    sc._receivers = []
    sc.verbose = False
    sc.AddToDataDefinition = lambda *args, **kwargs: None

    values = [1000.0, 2500.0]
    last_req_id: list[int] = []

    def fake_request(req_id, *args):
        last_req_id.append(req_id)

    # Test real callback path via DataDefinition.add_receiver
    sc.RequestDataOnSimObject = fake_request
    receive_calls = 0

    def fake_receive_with_packet(timeout_seconds=None):
        nonlocal receive_calls
        receive_calls += 1
        if not values:
            return False
        import ctypes
        from simconnect.scdefs import RECV_SIMOBJECT_DATA

        class FakePacket(ctypes.Structure):
            _pack_ = 1
            _fields_ = [
                ("dwSize", ctypes.c_uint32),
                ("dwVersion", ctypes.c_uint32),
                ("dwID", ctypes.c_uint32),
                ("dwRequestID", ctypes.c_uint32),
                ("dwObjectID", ctypes.c_uint32),
                ("dwDefineID", ctypes.c_uint32),
                ("dwFlags", ctypes.c_uint32),
                ("dwentrynumber", ctypes.c_uint32),
                ("dwoutof", ctypes.c_uint32),
                ("dwDefineCount", ctypes.c_uint32),
                ("val", ctypes.c_double),
            ]

        pkt = FakePacket(
            dwSize=ctypes.sizeof(FakePacket),
            dwVersion=4,
            dwID=8,
            dwRequestID=last_req_id[-1],
            dwObjectID=0,
            dwDefineID=0,
            dwFlags=0,
            dwentrynumber=1,
            dwoutof=1,
            dwDefineCount=1,
            val=values.pop(0),
        )
        recv = ctypes.cast(ctypes.byref(pkt), ctypes.POINTER(RECV_SIMOBJECT_DATA)).contents
        handled = sum(r.receive(recv) for r in list(sc._receivers))
        return handled > 0

    sc.receive = fake_receive_with_packet

    first = sc.get_simdata([{"name": "PLANE ALTITUDE", "units": "feet"}], timeout_seconds=0.2)
    second = sc.get_simdata([{"name": "PLANE ALTITUDE", "units": "feet"}], timeout_seconds=0.2)
    timed_out = sc.get_simdata([{"name": "PLANE ALTITUDE", "units": "feet"}], timeout_seconds=0.1)

    assert first["PLANE ALTITUDE"] == 1000.0
    assert second["PLANE ALTITUDE"] == 2500.0
    assert receive_calls >= 3
    assert not timed_out  # Must not return stale 2500.0 on timeout

