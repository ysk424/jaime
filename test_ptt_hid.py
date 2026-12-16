"""MOZA MTQ Throttle Panel HID PTT button (PUSH / RELEASE) verification CLI.

Zero third-party dependencies: uses Windows standard hid.dll / setupapi.dll via ctypes
in shared read-only overlapped mode so it never conflicts with MSFS 2024 or MOZA Cockpit.
"""

from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
import sys
import time

DEFAULT_VID = 0x346E  # Gudsen / MOZA
DEFAULT_PID = 0x1101  # MOZA MTQ Throttle Panel
DEFAULT_BUTTON = 65

_DIGCF_PRESENT = 0x00000002
_DIGCF_DEVICEINTERFACE = 0x00000010
_GENERIC_READ = 0x80000000
_FILE_SHARE_READ = 0x00000001
_FILE_SHARE_WRITE = 0x00000002
_OPEN_EXISTING = 3
_FILE_FLAG_OVERLAPPED = 0x40000000
_INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value
_ERROR_IO_PENDING = 997
_WAIT_OBJECT_0 = 0x00000000
_WAIT_TIMEOUT = 0x00000102
_HIDP_INPUT = 0
_HIDP_STATUS_SUCCESS = 0x00110000
_USAGE_PAGE_BUTTON = 0x0009


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class SP_DEVICE_INTERFACE_DATA(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("InterfaceClassGuid", GUID),
        ("Flags", wintypes.DWORD),
        ("Reserved", ctypes.c_size_t),
    ]


class HIDD_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("Size", wintypes.DWORD),
        ("VendorID", wintypes.USHORT),
        ("ProductID", wintypes.USHORT),
        ("VersionNumber", wintypes.USHORT),
    ]


class HIDP_CAPS(ctypes.Structure):
    _fields_ = [
        ("Usage", wintypes.USHORT),
        ("UsagePage", wintypes.USHORT),
        ("InputReportByteLength", wintypes.USHORT),
        ("OutputReportByteLength", wintypes.USHORT),
        ("FeatureReportByteLength", wintypes.USHORT),
        ("Reserved", wintypes.USHORT * 17),
        ("NumberLinkCollectionNodes", wintypes.USHORT),
        ("NumberInputButtonCaps", wintypes.USHORT),
        ("NumberInputValueCaps", wintypes.USHORT),
        ("NumberInputDataIndices", wintypes.USHORT),
        ("NumberOutputButtonCaps", wintypes.USHORT),
        ("NumberOutputValueCaps", wintypes.USHORT),
        ("NumberOutputDataIndices", wintypes.USHORT),
        ("NumberFeatureButtonCaps", wintypes.USHORT),
        ("NumberFeatureValueCaps", wintypes.USHORT),
        ("NumberFeatureDataIndices", wintypes.USHORT),
    ]


class OVERLAPPED(ctypes.Structure):
    _fields_ = [
        ("Internal", ctypes.c_size_t),
        ("InternalHigh", ctypes.c_size_t),
        ("Offset", wintypes.DWORD),
        ("OffsetHigh", wintypes.DWORD),
        ("hEvent", wintypes.HANDLE),
    ]


def _load_win_apis():
    setupapi = ctypes.WinDLL("setupapi.dll", use_last_error=True)
    hid = ctypes.WinDLL("hid.dll", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32.dll", use_last_error=True)

    hid.HidD_GetHidGuid.argtypes = [ctypes.POINTER(GUID)]
    hid.HidD_GetHidGuid.restype = None

    setupapi.SetupDiGetClassDevsW.argtypes = [
        ctypes.POINTER(GUID),
        wintypes.LPCWSTR,
        wintypes.HWND,
        wintypes.DWORD,
    ]
    setupapi.SetupDiGetClassDevsW.restype = wintypes.HANDLE

    setupapi.SetupDiEnumDeviceInterfaces.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        ctypes.POINTER(GUID),
        wintypes.DWORD,
        ctypes.POINTER(SP_DEVICE_INTERFACE_DATA),
    ]
    setupapi.SetupDiEnumDeviceInterfaces.restype = wintypes.BOOL

    setupapi.SetupDiGetDeviceInterfaceDetailW.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(SP_DEVICE_INTERFACE_DATA),
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    ]
    setupapi.SetupDiGetDeviceInterfaceDetailW.restype = wintypes.BOOL

    setupapi.SetupDiDestroyDeviceInfoList.argtypes = [wintypes.HANDLE]
    setupapi.SetupDiDestroyDeviceInfoList.restype = wintypes.BOOL

    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel32.CreateFileW.restype = wintypes.HANDLE

    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    kernel32.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateEventW.restype = wintypes.HANDLE

    kernel32.ResetEvent.argtypes = [wintypes.HANDLE]
    kernel32.ResetEvent.restype = wintypes.BOOL

    kernel32.ReadFile.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(OVERLAPPED),
    ]
    kernel32.ReadFile.restype = wintypes.BOOL

    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD

    kernel32.GetOverlappedResult.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(OVERLAPPED),
        ctypes.POINTER(wintypes.DWORD),
        wintypes.BOOL,
    ]
    kernel32.GetOverlappedResult.restype = wintypes.BOOL

    kernel32.CancelIoEx.argtypes = [wintypes.HANDLE, ctypes.POINTER(OVERLAPPED)]
    kernel32.CancelIoEx.restype = wintypes.BOOL

    hid.HidD_GetAttributes.argtypes = [wintypes.HANDLE, ctypes.POINTER(HIDD_ATTRIBUTES)]
    hid.HidD_GetAttributes.restype = wintypes.BOOL

    hid.HidD_GetProductString.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.ULONG]
    hid.HidD_GetProductString.restype = wintypes.BOOL

    hid.HidD_GetPreparsedData.argtypes = [wintypes.HANDLE, ctypes.POINTER(ctypes.c_void_p)]
    hid.HidD_GetPreparsedData.restype = wintypes.BOOL

    hid.HidD_FreePreparsedData.argtypes = [ctypes.c_void_p]
    hid.HidD_FreePreparsedData.restype = wintypes.BOOL

    hid.HidP_GetCaps.argtypes = [ctypes.c_void_p, ctypes.POINTER(HIDP_CAPS)]
    hid.HidP_GetCaps.restype = wintypes.LONG

    hid.HidP_MaxUsageListLength.argtypes = [ctypes.c_int, wintypes.USHORT, ctypes.c_void_p]
    hid.HidP_MaxUsageListLength.restype = wintypes.ULONG

    hid.HidP_GetUsages.argtypes = [
        ctypes.c_int,
        wintypes.USHORT,
        wintypes.USHORT,
        ctypes.POINTER(wintypes.USHORT),
        ctypes.POINTER(wintypes.ULONG),
        ctypes.c_void_p,
        ctypes.c_char_p,
        wintypes.ULONG,
    ]
    hid.HidP_GetUsages.restype = wintypes.LONG

    return setupapi, hid, kernel32


def find_hid_device(vid: int, pid: int) -> tuple[str, str]:
    """Return (device_path, product_name) for the matching HID gamepad/joystick collection."""
    setupapi, hid, kernel32 = _load_win_apis()
    guid = GUID()
    hid.HidD_GetHidGuid(ctypes.byref(guid))
    devinfo = setupapi.SetupDiGetClassDevsW(
        ctypes.byref(guid), None, None, _DIGCF_PRESENT | _DIGCF_DEVICEINTERFACE
    )
    if devinfo == _INVALID_HANDLE_VALUE:
        raise OSError(f"SetupDiGetClassDevsW failed (err={ctypes.get_last_error()})")

    try:
        idx = 0
        cb_detail = 8 if ctypes.sizeof(ctypes.c_void_p) == 8 else 6
        while True:
            iface = SP_DEVICE_INTERFACE_DATA()
            iface.cbSize = ctypes.sizeof(iface)
            if not setupapi.SetupDiEnumDeviceInterfaces(
                devinfo, None, ctypes.byref(guid), idx, ctypes.byref(iface)
            ):
                break
            idx += 1

            req = wintypes.DWORD(0)
            setupapi.SetupDiGetDeviceInterfaceDetailW(
                devinfo, ctypes.byref(iface), None, 0, ctypes.byref(req), None
            )
            if req.value == 0:
                continue
            buf = ctypes.create_string_buffer(req.value)
            ctypes.cast(buf, ctypes.POINTER(wintypes.DWORD))[0] = cb_detail
            if not setupapi.SetupDiGetDeviceInterfaceDetailW(
                devinfo, ctypes.byref(iface), buf, req.value, None, None
            ):
                continue

            path = ctypes.wstring_at(ctypes.addressof(buf) + 4)
            handle = kernel32.CreateFileW(
                path,
                _GENERIC_READ,
                _FILE_SHARE_READ | _FILE_SHARE_WRITE,
                None,
                _OPEN_EXISTING,
                0,
                None,
            )
            if handle == _INVALID_HANDLE_VALUE:
                continue
            try:
                attrs = HIDD_ATTRIBUTES(Size=ctypes.sizeof(HIDD_ATTRIBUTES))
                if not hid.HidD_GetAttributes(handle, ctypes.byref(attrs)):
                    continue
                if attrs.VendorID != vid or attrs.ProductID != pid:
                    continue

                pp = ctypes.c_void_p()
                if not hid.HidD_GetPreparsedData(handle, ctypes.byref(pp)):
                    continue
                try:
                    caps = HIDP_CAPS()
                    hid.HidP_GetCaps(pp, ctypes.byref(caps))
                    if caps.NumberInputButtonCaps == 0:
                        continue
                finally:
                    hid.HidD_FreePreparsedData(pp)

                pbuf = ctypes.create_unicode_buffer(256)
                ok_name = hid.HidD_GetProductString(handle, pbuf, ctypes.sizeof(pbuf))
                return path, (pbuf.value if ok_name else f"VID_{vid:04X}&PID_{pid:04X}")
            finally:
                kernel32.CloseHandle(handle)
    finally:
        setupapi.SetupDiDestroyDeviceInfoList(devinfo)

    raise FileNotFoundError(
        f"HID device VID=0x{vid:04X} PID=0x{pid:04X} with buttons was not found. "
        "Check USB connection."
    )


def monitor_ptt(
    vid: int = DEFAULT_VID,
    pid: int = DEFAULT_PID,
    target_button: int = DEFAULT_BUTTON,
    show_all: bool = False,
    duration_seconds: float | None = None,
) -> int:
    _, hid, kernel32 = _load_win_apis()
    device_path, product_name = find_hid_device(vid, pid)

    handle = kernel32.CreateFileW(
        device_path,
        _GENERIC_READ,
        _FILE_SHARE_READ | _FILE_SHARE_WRITE,
        None,
        _OPEN_EXISTING,
        _FILE_FLAG_OVERLAPPED,
        None,
    )
    if handle == _INVALID_HANDLE_VALUE:
        raise OSError(f"CreateFileW failed (err={ctypes.get_last_error()}): {device_path}")

    pp = ctypes.c_void_p()
    event = kernel32.CreateEventW(None, True, False, None)
    try:
        if not hid.HidD_GetPreparsedData(handle, ctypes.byref(pp)):
            raise OSError("HidD_GetPreparsedData failed")

        caps = HIDP_CAPS()
        hid.HidP_GetCaps(pp, ctypes.byref(caps))
        report_len = caps.InputReportByteLength
        max_usages = hid.HidP_MaxUsageListLength(_HIDP_INPUT, _USAGE_PAGE_BUTTON, pp)
        if max_usages == 0:
            raise OSError("Device exposes no HID buttons on UsagePage 0x09")

        print("=== Jaime MOZA HID PTT テスト ===")
        print(f"デバイス : {product_name} (VID=0x{vid:04X}, PID=0x{pid:04X})")
        print(f"対象キー : Button {target_button} (検出可能ボタン上限: {max_usages})")
        if show_all:
            print("モード   : 全ボタン表示モード (--all)")
        print("小指の 65番ボタンを押して離してみてください（終了: Ctrl+C）")
        print("-" * 56)

        report_buf = ctypes.create_string_buffer(report_len)
        usage_buf = (wintypes.USHORT * max_usages)()
        ov = OVERLAPPED()
        ov.hEvent = event
        bytes_read = wintypes.DWORD(0)

        prev_pressed: set[int] = set()
        ptt_down_at: float | None = None
        initialized = False
        pending = False
        push_count = 0
        release_count = 0
        deadline = (time.monotonic() + duration_seconds) if duration_seconds else None

        while True:
            if deadline is not None and time.monotonic() >= deadline:
                break

            if not pending:
                kernel32.ResetEvent(event)
                ov.Offset = 0
                ov.OffsetHigh = 0
                ok = kernel32.ReadFile(handle, report_buf, report_len, ctypes.byref(bytes_read), ctypes.byref(ov))
                if ok:
                    got_report = True
                else:
                    err = ctypes.get_last_error()
                    if err != _ERROR_IO_PENDING:
                        raise OSError(f"ReadFile failed (err={err})")
                    pending = True
                    got_report = False
            else:
                got_report = False

            if pending:
                wait_rc = kernel32.WaitForSingleObject(event, 100)
                if wait_rc == _WAIT_TIMEOUT:
                    continue
                if wait_rc != _WAIT_OBJECT_0:
                    raise OSError(f"WaitForSingleObject failed (rc={wait_rc})")
                if not kernel32.GetOverlappedResult(handle, ctypes.byref(ov), ctypes.byref(bytes_read), False):
                    raise OSError(f"GetOverlappedResult failed (err={ctypes.get_last_error()})")
                pending = False
                got_report = True

            if not got_report or bytes_read.value == 0:
                continue

            usage_len = wintypes.ULONG(max_usages)
            status = hid.HidP_GetUsages(
                _HIDP_INPUT,
                _USAGE_PAGE_BUTTON,
                0,
                usage_buf,
                ctypes.byref(usage_len),
                pp,
                report_buf,
                bytes_read.value,
            )
            if (status & 0xFFFFFFFF) != _HIDP_STATUS_SUCCESS:
                continue

            current_pressed = {int(usage_buf[i]) for i in range(usage_len.value)}
            if not initialized:
                prev_pressed = current_pressed
                initialized = True
                if target_button in current_pressed:
                    print(f"[INFO] 開始時点で Button {target_button} が押下状態です")
                continue

            newly_pushed = sorted(current_pressed - prev_pressed)
            newly_released = sorted(prev_pressed - current_pressed)
            now_str = time.strftime("%H:%M:%S")

            if show_all:
                for b in newly_pushed:
                    tag = "  <-- PTT TARGET!" if b == target_button else ""
                    print(f"[{now_str}] PUSH    Button {b}{tag}", flush=True)
                for b in newly_released:
                    tag = "  <-- PTT TARGET!" if b == target_button else ""
                    print(f"[{now_str}] RELEASE Button {b}{tag}", flush=True)
            else:
                if target_button in newly_pushed:
                    ptt_down_at = time.monotonic()
                    push_count += 1
                    print(f"[{now_str}] [PUSH   ] Button {target_button} -> 録音開始トリガー (#{push_count})", flush=True)
                elif newly_pushed:
                    # Helpful hint if user presses a different button number than expected
                    print(
                        f"[{now_str}] (参考: 別のボタン押下を検出: {newly_pushed} / 対象={target_button})",
                        flush=True,
                    )

                if target_button in newly_released:
                    release_count += 1
                    held_ms = int((time.monotonic() - ptt_down_at) * 1000) if ptt_down_at is not None else 0
                    ptt_down_at = None
                    print(
                        f"[{now_str}] [RELEASE] Button {target_button} -> Gemini送信トリガー "
                        f"(保持: {held_ms} ms / #{release_count})",
                        flush=True,
                    )

            prev_pressed = current_pressed

        print(f"終了: PUSH={push_count}回 / RELEASE={release_count}回")
        return 0
    except KeyboardInterrupt:
        print("\nテストを終了しました。")
        return 0
    finally:
        if pending:
            kernel32.CancelIoEx(handle, ctypes.byref(ov))
        if pp:
            hid.HidD_FreePreparsedData(pp)
        if event:
            kernel32.CloseHandle(event)
        kernel32.CloseHandle(handle)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="MOZA MTQ Throttle Panel PTT (Button 65) PUSH/RELEASE テスト")
    parser.add_argument("--button", type=int, default=DEFAULT_BUTTON, help="監視するボタン番号 (デフォルト: 65)")
    parser.add_argument("--vid", type=lambda s: int(s, 0), default=DEFAULT_VID, help="USB VID (デフォルト: 0x346E)")
    parser.add_argument("--pid", type=lambda s: int(s, 0), default=DEFAULT_PID, help="USB PID (デフォルト: 0x1101)")
    parser.add_argument("--all", dest="show_all", action="store_true", help="全ボタンの PUSH/RELEASE を表示する")
    parser.add_argument("--duration", type=float, default=None, help="指定秒数後に自動終了（省略時は Ctrl+C まで継続）")
    args = parser.parse_args(argv)
    try:
        return monitor_ptt(
            vid=args.vid,
            pid=args.pid,
            target_button=args.button,
            show_all=args.show_all,
            duration_seconds=args.duration,
        )
    except (FileNotFoundError, OSError) as exc:
        print(f"[NG] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
