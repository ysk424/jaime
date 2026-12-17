"""Runway ground test: press MOZA Button 65 to write AP bugs (HDG / ALT / VS) via SimConnect.

Does NOT engage AP Master and does NOT require takeoff.
Logs every write + read-back result to both stdout and logs/ap_test_YYYYMMDD_HHMMSS.log.
"""

from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
from datetime import datetime
from pathlib import Path
import sys
import time
from typing import Any

from simconnect import SimConnect
from test_ptt_hid import (
    DEFAULT_BUTTON,
    DEFAULT_PID,
    DEFAULT_VID,
    HIDP_CAPS,
    OVERLAPPED,
    _ERROR_IO_PENDING,
    _FILE_FLAG_OVERLAPPED,
    _FILE_SHARE_READ,
    _FILE_SHARE_WRITE,
    _GENERIC_READ,
    _HIDP_INPUT,
    _HIDP_STATUS_SUCCESS,
    _INVALID_HANDLE_VALUE,
    _OPEN_EXISTING,
    _USAGE_PAGE_BUTTON,
    _WAIT_OBJECT_0,
    _WAIT_TIMEOUT,
    _load_win_apis,
    find_hid_device,
)

AP_SIMVARS: list[dict[str, str]] = [
    {"name": "TITLE"},
    {"name": "SIM ON GROUND", "units": "bool"},
    {"name": "AUTOPILOT MASTER", "units": "bool"},
    {"name": "AUTOPILOT HEADING LOCK DIR", "units": "degrees"},
    {"name": "AUTOPILOT ALTITUDE LOCK VAR", "units": "feet"},
    {"name": "AUTOPILOT VERTICAL HOLD VAR", "units": "feet per minute"},
]

# Safe pre-departure AP bug presets (cycled on each Button 65 push)
AP_PRESETS: list[dict[str, int]] = [
    {"hdg": 270, "alt": 5000, "vs": 1000},
    {"hdg": 90, "alt": 8000, "vs": 1500},
    {"hdg": 180, "alt": 3000, "vs": 500},
    {"hdg": 360, "alt": 6000, "vs": 1200},
]


def _ang_diff(a: float, b: float) -> float:
    return abs((a - b + 180.0) % 360.0 - 180.0)


def _fmt_ap(data: dict[str, Any]) -> str:
    hdg = float(data.get("AUTOPILOT HEADING LOCK DIR") or 0.0) % 360.0
    alt = float(data.get("AUTOPILOT ALTITUDE LOCK VAR") or 0.0)
    vs = float(data.get("AUTOPILOT VERTICAL HOLD VAR") or 0.0)
    ap_on = "ON" if bool(data.get("AUTOPILOT MASTER")) else "OFF"
    return f"HDG={hdg:05.1f}° | ALT={alt:6.0f} ft | VS={vs:+6.0f} fpm | AP Master={ap_on}"


def run_ground_ap_test(
    button: int = DEFAULT_BUTTON,
    vid: int = DEFAULT_VID,
    pid: int = DEFAULT_PID,
    dll_path: str | None = None,
    timeout_s: float = 3.0,
) -> int:
    log_path = Path("logs") / f"ap_test_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)

    def emit(line: str, fh) -> None:
        print(line, flush=True)
        fh.write(line + "\n")
        fh.flush()

    try:
        sc = SimConnect(name="JaimeAPGroundTest", dll_path=dll_path)
    except Exception as exc:
        print(f"[NG] MSFS 2024 SimConnect 接続失敗: {exc}", file=sys.stderr)
        return 1

    _, hid, kernel32 = _load_win_apis()
    try:
        device_path, product_name = find_hid_device(vid, pid)
    except Exception as exc:
        sc.Close()
        print(f"[NG] MOZA HID 検出失敗: {exc}", file=sys.stderr)
        return 1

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
        sc.Close()
        print(f"[NG] HID オープン失敗 (err={ctypes.get_last_error()})", file=sys.stderr)
        return 1

    pp = ctypes.c_void_p()
    event = kernel32.CreateEventW(None, True, False, None)
    pending = False

    with sc, log_path.open("w", encoding="utf-8") as log_fh:
        try:
            if not hid.HidD_GetPreparsedData(handle, ctypes.byref(pp)):
                raise OSError("HidD_GetPreparsedData failed")
            caps = HIDP_CAPS()
            hid.HidP_GetCaps(pp, ctypes.byref(caps))
            report_len = caps.InputReportByteLength
            max_usages = hid.HidP_MaxUsageListLength(_HIDP_INPUT, _USAGE_PAGE_BUTTON, pp)

            before = sc.get_simdata(AP_SIMVARS, timeout_seconds=timeout_s)
            emit("========================================================================", log_fh)
            emit("  Jaime 滑走路上 Autopilot 書き込みテスト (MOZA Button 65)", log_fh)
            emit("========================================================================", log_fh)
            emit(f"機体       : {before.get('TITLE', '(unknown)')}", log_fh)
            emit(f"SimConnect : {sc.dll_path}", log_fh)
            emit(f"HID        : {product_name} / Button {button}", log_fh)
            emit(f"ログ保存先 : {log_path.resolve()}", log_fh)
            emit(f"初期値     : {_fmt_ap(before)}", log_fh)
            emit("------------------------------------------------------------------------", log_fh)
            emit(
                f"Button {button} を押すたびに AP 目標値（HDG / ALT / VS）を書き込みます。",
                log_fh,
            )
            emit(
                "コックピット計器（PFD）に表示された値と一致するか確認してください（終了: Ctrl+C）。",
                log_fh,
            )
            emit("------------------------------------------------------------------------", log_fh)

            report_buf = ctypes.create_string_buffer(report_len)
            usage_buf = (wintypes.USHORT * max_usages)()
            ov = OVERLAPPED()
            ov.hEvent = event
            bytes_read = wintypes.DWORD(0)

            prev_pressed: set[int] = set()
            initialized = False
            preset_idx = 0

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

                pushed = button in (current_pressed - prev_pressed)
                prev_pressed = current_pressed

                if not pushed:
                    continue

                preset = AP_PRESETS[preset_idx % len(AP_PRESETS)]
                preset_idx += 1
                ts = datetime.now().strftime("%H:%M:%S")
                tgt_hdg = preset["hdg"]
                tgt_alt = preset["alt"]
                tgt_vs = preset["vs"]

                emit(
                    f"\n[{ts}] [PUSH #{preset_idx}] 書き込み送信 -> "
                    f"HDG={tgt_hdg:03d}° | ALT={tgt_alt} ft | VS={tgt_vs:+d} fpm",
                    log_fh,
                )

                sc.send_event("HEADING_BUG_SET", tgt_hdg % 360)
                sc.send_event("AP_ALT_VAR_SET_ENGLISH", tgt_alt)
                sc.send_event("AP_VS_VAR_SET_ENGLISH", tgt_vs)

                # Wait briefly for MSFS avionics (G3000) to apply the events, then read back
                time.sleep(0.6)
                after = sc.get_simdata(AP_SIMVARS, timeout_seconds=timeout_s)
                if not after:
                    emit(f"[{ts}] [WARN] 再読み取りがタイムアウトしました。", log_fh)
                    continue

                act_hdg = float(after.get("AUTOPILOT HEADING LOCK DIR") or 0.0) % 360.0
                act_alt = float(after.get("AUTOPILOT ALTITUDE LOCK VAR") or 0.0)
                act_vs = float(after.get("AUTOPILOT VERTICAL HOLD VAR") or 0.0)

                hdg_ok = _ang_diff(act_hdg, float(tgt_hdg % 360)) <= 1.0
                alt_ok = abs(act_alt - float(tgt_alt)) <= 50.0
                vs_ok = abs(act_vs - float(tgt_vs)) <= 50.0

                emit(f"[{ts}] [READBACK] {_fmt_ap(after)}", log_fh)
                emit(
                    f"[{ts}] [CHECK   ] "
                    f"HDG:{'OK' if hdg_ok else 'NG'}  "
                    f"ALT:{'OK' if alt_ok else 'NG'}  "
                    f"VS:{'OK' if vs_ok else 'NG'}",
                    log_fh,
                )

        except KeyboardInterrupt:
            emit("\nテストを終了しました。", log_fh)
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
    parser = argparse.ArgumentParser(description="滑走路上 MOZA Button 65 -> SimConnect AP 設定テスト")
    parser.add_argument("--button", type=int, default=DEFAULT_BUTTON, help="トリガーボタン番号 (デフォルト: 65)")
    parser.add_argument("--dll", dest="dll_path", default=None, help="SimConnect.dll のパス（省略時は自動探索）")
    parser.add_argument("--timeout", type=float, default=3.0, help="読み取りタイムアウト秒数 (デフォルト: 3.0)")
    args = parser.parse_args(argv)
    return run_ground_ap_test(button=args.button, dll_path=args.dll_path, timeout_s=args.timeout)


if __name__ == "__main__":
    raise SystemExit(main())
