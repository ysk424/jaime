"""Shared-mode Windows HID PTT listener (default: VKBsim Gladiator EVO R, Button 5)."""

from __future__ import annotations

from collections.abc import Callable
import ctypes
from ctypes import wintypes
import threading

DEFAULT_VID = 0x231D  # VKB
DEFAULT_PID = 0x0200  # VKBsim Gladiator EVO R
DEFAULT_BUTTON = 5

MOZA_MTQ_VID = 0x346E  # MOZA MTQ Throttle Panel
MOZA_MTQ_PID = 0x1101
DEFAULT_MODE_BUTTONS: tuple[int, ...] = (17, 18, 19, 20, 21)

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


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class _SP_DEVICE_INTERFACE_DATA(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("InterfaceClassGuid", _GUID),
        ("Flags", wintypes.DWORD),
        ("Reserved", ctypes.c_size_t),
    ]


class _HIDD_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("Size", wintypes.DWORD),
        ("VendorID", wintypes.USHORT),
        ("ProductID", wintypes.USHORT),
        ("VersionNumber", wintypes.USHORT),
    ]


class _HIDP_CAPS(ctypes.Structure):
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


class _OVERLAPPED(ctypes.Structure):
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

    hid.HidD_GetHidGuid.argtypes = [ctypes.POINTER(_GUID)]
    hid.HidD_GetHidGuid.restype = None

    setupapi.SetupDiGetClassDevsW.argtypes = [
        ctypes.POINTER(_GUID),
        wintypes.LPCWSTR,
        wintypes.HWND,
        wintypes.DWORD,
    ]
    setupapi.SetupDiGetClassDevsW.restype = wintypes.HANDLE

    setupapi.SetupDiEnumDeviceInterfaces.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        ctypes.POINTER(_GUID),
        wintypes.DWORD,
        ctypes.POINTER(_SP_DEVICE_INTERFACE_DATA),
    ]
    setupapi.SetupDiEnumDeviceInterfaces.restype = wintypes.BOOL

    setupapi.SetupDiGetDeviceInterfaceDetailW.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_SP_DEVICE_INTERFACE_DATA),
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
        ctypes.POINTER(_OVERLAPPED),
    ]
    kernel32.ReadFile.restype = wintypes.BOOL
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.GetOverlappedResult.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_OVERLAPPED),
        ctypes.POINTER(wintypes.DWORD),
        wintypes.BOOL,
    ]
    kernel32.GetOverlappedResult.restype = wintypes.BOOL
    kernel32.CancelIoEx.argtypes = [wintypes.HANDLE, ctypes.POINTER(_OVERLAPPED)]
    kernel32.CancelIoEx.restype = wintypes.BOOL

    hid.HidD_GetAttributes.argtypes = [wintypes.HANDLE, ctypes.POINTER(_HIDD_ATTRIBUTES)]
    hid.HidD_GetAttributes.restype = wintypes.BOOL
    hid.HidD_GetProductString.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.ULONG]
    hid.HidD_GetProductString.restype = wintypes.BOOL
    hid.HidD_GetPreparsedData.argtypes = [wintypes.HANDLE, ctypes.POINTER(ctypes.c_void_p)]
    hid.HidD_GetPreparsedData.restype = wintypes.BOOL
    hid.HidD_FreePreparsedData.argtypes = [ctypes.c_void_p]
    hid.HidD_FreePreparsedData.restype = wintypes.BOOL
    hid.HidP_GetCaps.argtypes = [ctypes.c_void_p, ctypes.POINTER(_HIDP_CAPS)]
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


def find_hid_device(vid: int = DEFAULT_VID, pid: int = DEFAULT_PID) -> tuple[str, str]:
    setupapi, hid, kernel32 = _load_win_apis()
    guid = _GUID()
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
            iface = _SP_DEVICE_INTERFACE_DATA()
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
                attrs = _HIDD_ATTRIBUTES(Size=ctypes.sizeof(_HIDD_ATTRIBUTES))
                if not hid.HidD_GetAttributes(handle, ctypes.byref(attrs)):
                    continue
                if attrs.VendorID != vid or attrs.ProductID != pid:
                    continue

                pp = ctypes.c_void_p()
                if not hid.HidD_GetPreparsedData(handle, ctypes.byref(pp)):
                    continue
                try:
                    caps = _HIDP_CAPS()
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
        f"HID デバイス VID=0x{vid:04X} PID=0x{pid:04X} が見つかりませんでした。USB 接続を確認してください。"
    )


class HidPttListener:
    """Blocks in run() dispatching on_push / on_release callbacks for the configured HID button."""

    def __init__(self, vid: int = DEFAULT_VID, pid: int = DEFAULT_PID, button: int = DEFAULT_BUTTON):
        self.vid = vid
        self.pid = pid
        self.button = button
        self.device_path, self.product_name = find_hid_device(vid, pid)

    def run(self, on_push: Callable[[], None], on_release: Callable[[], None]) -> None:
        _, hid, kernel32 = _load_win_apis()
        handle = kernel32.CreateFileW(
            self.device_path,
            _GENERIC_READ,
            _FILE_SHARE_READ | _FILE_SHARE_WRITE,
            None,
            _OPEN_EXISTING,
            _FILE_FLAG_OVERLAPPED,
            None,
        )
        if handle == _INVALID_HANDLE_VALUE:
            raise OSError(f"CreateFileW failed (err={ctypes.get_last_error()}): {self.device_path}")

        pp = ctypes.c_void_p()
        event = kernel32.CreateEventW(None, True, False, None)
        pending = False
        ov = _OVERLAPPED()
        ov.hEvent = event

        try:
            if not hid.HidD_GetPreparsedData(handle, ctypes.byref(pp)):
                raise OSError("HidD_GetPreparsedData failed")
            caps = _HIDP_CAPS()
            hid.HidP_GetCaps(pp, ctypes.byref(caps))
            report_len = caps.InputReportByteLength
            max_usages = hid.HidP_MaxUsageListLength(_HIDP_INPUT, _USAGE_PAGE_BUTTON, pp)

            report_buf = ctypes.create_string_buffer(report_len)
            usage_buf = (wintypes.USHORT * max_usages)()
            bytes_read = wintypes.DWORD(0)

            prev_pressed: set[int] = set()
            initialized = False

            while True:
                if not pending:
                    kernel32.ResetEvent(event)
                    ov.Offset = 0
                    ov.OffsetHigh = 0
                    ok = kernel32.ReadFile(
                        handle, report_buf, report_len, ctypes.byref(bytes_read), ctypes.byref(ov)
                    )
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
                    if not kernel32.GetOverlappedResult(
                        handle, ctypes.byref(ov), ctypes.byref(bytes_read), False
                    ):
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
                    continue

                pushed = self.button in (current_pressed - prev_pressed)
                released = self.button in (prev_pressed - current_pressed)
                prev_pressed = current_pressed

                if pushed:
                    on_push()
                elif released:
                    on_release()
        finally:
            if pending:
                kernel32.CancelIoEx(handle, ctypes.byref(ov))
            if pp:
                hid.HidD_FreePreparsedData(pp)
            if event:
                kernel32.CloseHandle(event)
            kernel32.CloseHandle(handle)


def select_rotary_button(active_buttons: set[int], target_buttons: tuple[int, ...]) -> int | None:
    """Return the active button when exactly one target rotary position is pressed, else None."""
    hits = [b for b in target_buttons if b in active_buttons]
    return hits[0] if len(hits) == 1 else None


class HidRotaryMonitor:
    """Background shared-mode HID watcher for an exclusive rotary mode switch (e.g. MOZA MTQ Buttons 17-21)."""

    def __init__(
        self,
        vid: int = MOZA_MTQ_VID,
        pid: int = MOZA_MTQ_PID,
        buttons: tuple[int, ...] = DEFAULT_MODE_BUTTONS,
        on_change: Callable[[int], None] | None = None,
    ):
        self.vid = vid
        self.pid = pid
        self.buttons = tuple(int(b) for b in buttons)
        self._on_change = on_change
        self.device_path, self.product_name = find_hid_device(vid, pid)
        self._stop_event = threading.Event()
        self._initial_ready = threading.Event()
        self._lock = threading.Lock()
        self._current_button: int | None = None
        self._thread: threading.Thread | None = None
        self._last_error: str | None = None

    @property
    def current_button(self) -> int | None:
        with self._lock:
            return self._current_button

    @property
    def last_error(self) -> str | None:
        return self._last_error

    def start(self, wait_initial_s: float = 0.5) -> int | None:
        if self._thread is not None and self._thread.is_alive():
            return self.current_button
        self._stop_event.clear()
        self._initial_ready.clear()
        self._thread = threading.Thread(target=self._run, name="jaime-moza-mode", daemon=True)
        self._thread.start()
        self._initial_ready.wait(timeout=max(0.05, wait_initial_s))
        return self.current_button

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def _run(self) -> None:
        _, hid, kernel32 = _load_win_apis()
        handle = _INVALID_HANDLE_VALUE
        pp = ctypes.c_void_p()
        event = None
        pending = False
        ov = _OVERLAPPED()
        try:
            handle = kernel32.CreateFileW(
                self.device_path,
                _GENERIC_READ,
                _FILE_SHARE_READ | _FILE_SHARE_WRITE,
                None,
                _OPEN_EXISTING,
                _FILE_FLAG_OVERLAPPED,
                None,
            )
            if handle == _INVALID_HANDLE_VALUE:
                raise OSError(f"CreateFileW failed (err={ctypes.get_last_error()}): {self.device_path}")
            event = kernel32.CreateEventW(None, True, False, None)
            ov.hEvent = event
            if not hid.HidD_GetPreparsedData(handle, ctypes.byref(pp)):
                raise OSError("HidD_GetPreparsedData failed")
            caps = _HIDP_CAPS()
            hid.HidP_GetCaps(pp, ctypes.byref(caps))
            report_len = caps.InputReportByteLength
            max_usages = hid.HidP_MaxUsageListLength(_HIDP_INPUT, _USAGE_PAGE_BUTTON, pp)

            report_buf = ctypes.create_string_buffer(report_len)
            usage_buf = (wintypes.USHORT * max_usages)()
            bytes_read = wintypes.DWORD(0)

            while not self._stop_event.is_set():
                if not pending:
                    kernel32.ResetEvent(event)
                    ov.Offset = 0
                    ov.OffsetHigh = 0
                    ok = kernel32.ReadFile(
                        handle, report_buf, report_len, ctypes.byref(bytes_read), ctypes.byref(ov)
                    )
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
                    if not kernel32.GetOverlappedResult(
                        handle, ctypes.byref(ov), ctypes.byref(bytes_read), False
                    ):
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

                pressed = {int(usage_buf[i]) for i in range(usage_len.value)}
                selected = select_rotary_button(pressed, self.buttons)
                if selected is None:
                    if not self._initial_ready.is_set():
                        self._initial_ready.set()
                    continue

                changed = False
                with self._lock:
                    if self._current_button != selected:
                        self._current_button = selected
                        changed = True
                if not self._initial_ready.is_set():
                    self._initial_ready.set()
                elif changed and self._on_change is not None:
                    try:
                        self._on_change(selected)
                    except Exception:
                        pass
        except Exception as exc:
            self._last_error = str(exc)
            self._initial_ready.set()
        finally:
            if pending and handle != _INVALID_HANDLE_VALUE:
                kernel32.CancelIoEx(handle, ctypes.byref(ov))
            if pp:
                hid.HidD_FreePreparsedData(pp)
            if event:
                kernel32.CloseHandle(event)
            if handle != _INVALID_HANDLE_VALUE:
                kernel32.CloseHandle(handle)
