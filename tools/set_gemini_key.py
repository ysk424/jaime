"""Secure GUI helper to persist GEMINI_API_KEY in Windows User Environment (HKCU\\Environment).

Never prints or logs the API key. Verifies connectivity against the Google AI Studio Gemini API.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import sys
import tkinter as tk
from tkinter import ttk
import urllib.error
import urllib.parse
import urllib.request
import winreg

_HWND_BROADCAST = 0xFFFF
_WM_SETTINGCHANGE = 0x001A
_SMTO_ABORTIFHUNG = 0x0002


def save_user_env(name: str, value: str) -> None:
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_SET_VALUE) as key:
        winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)

    user32 = ctypes.WinDLL("user32.dll", use_last_error=True)
    user32.SendMessageTimeoutW.argtypes = [
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPCWSTR,
        wintypes.UINT,
        wintypes.UINT,
        ctypes.POINTER(ctypes.c_size_t),
    ]
    user32.SendMessageTimeoutW.restype = ctypes.c_ssize_t
    result = ctypes.c_size_t(0)
    user32.SendMessageTimeoutW(
        _HWND_BROADCAST,
        _WM_SETTINGCHANGE,
        0,
        "Environment",
        _SMTO_ABORTIFHUNG,
        5000,
        ctypes.byref(result),
    )


def verify_gemini_key(api_key: str) -> tuple[bool, str]:
    url = (
        "https://generativelanguage.googleapis.com/v1beta/models?pageSize=1&key="
        + urllib.parse.quote(api_key, safe="")
    )
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return True, f"Gemini API 認証成功 (HTTP {resp.status})"
    except urllib.error.HTTPError as exc:
        return False, f"Gemini API 認証エラー (HTTP {exc.code})"
    except Exception as exc:
        return False, f"通信エラー: {exc}"


def main() -> int:
    root = tk.Tk()
    root.title("Jaime — GEMINI_API_KEY 永続登録")
    root.geometry("540x240")
    root.resizable(False, False)
    root.attributes("-topmost", True)

    frame = ttk.Frame(root, padding=16)
    frame.pack(fill="both", expand=True)

    ttk.Label(
        frame,
        text="新しい Gemini API キーを貼り付けて「保存して確認」を押してください。",
        font=("Yu Gothic UI", 10, "bold"),
    ).pack(anchor="w")
    ttk.Label(
        frame,
        text="Windows ユーザー環境変数 GEMINI_API_KEY に永続保存されます（再起動後も保持）。",
    ).pack(anchor="w", pady=(2, 10))

    entry_row = ttk.Frame(frame)
    entry_row.pack(fill="x", pady=(0, 8))

    key_var = tk.StringVar()
    entry = ttk.Entry(entry_row, textvariable=key_var, show="*", width=52)
    entry.pack(side="left", fill="x", expand=True)

    status_var = tk.StringVar(value="待機中（Ctrl+V または右のボタンで貼り付け可能）")
    status_lbl = ttk.Label(frame, textvariable=status_var, wraplength=500)

    def paste_clipboard() -> None:
        try:
            clip = root.clipboard_get().strip()
        except tk.TclError:
            status_var.set("[NG] クリップボードにテキストがありません。")
            return
        if not clip:
            status_var.set("[NG] クリップボードが空です。")
            return
        key_var.set(clip)
        status_var.set(f"クリップボードから貼り付けました（{len(clip)} 文字）。「保存して確認」を押してください。")

    ttk.Button(entry_row, text="貼り付け", command=paste_clipboard).pack(side="left", padx=(8, 0))

    btn_row = ttk.Frame(frame)
    btn_row.pack(fill="x", pady=(6, 10))

    def on_save(_event=None) -> None:
        raw = key_var.get().strip()
        if not raw:
            status_var.set("[NG] API キーが空です。貼り付けてから実行してください。")
            return
        try:
            save_user_env("GEMINI_API_KEY", raw)
        except Exception as exc:
            status_var.set(f"[NG] 環境変数の保存に失敗しました: {exc}")
            print(f"[NG] save_user_env failed: {exc}", flush=True)
            return

        status_var.set(f"保存完了（{len(raw)} 文字）。Gemini API 疎通確認中...")
        root.update_idletasks()

        ok, msg = verify_gemini_key(raw)
        key_var.set("")
        if ok:
            status_var.set(f"[OK] 保存完了・{msg}。このウィンドウを閉じて完了です。")
            print(f"[OK] GEMINI_API_KEY saved ({len(raw)} chars) and verified: {msg}", flush=True)
        else:
            status_var.set(f"[警告] 環境変数へ保存しましたが疎通失敗: {msg}")
            print(f"[WARN] GEMINI_API_KEY saved ({len(raw)} chars) but verification failed: {msg}", flush=True)

    save_btn = ttk.Button(btn_row, text="保存して確認 (Enter)", command=on_save)
    save_btn.pack(side="left")
    ttk.Button(btn_row, text="閉じる", command=root.destroy).pack(side="right")

    status_lbl.pack(anchor="w", pady=(4, 0))

    entry.bind("<Return>", on_save)
    root.after(100, lambda: (root.lift(), entry.focus_force()))
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
