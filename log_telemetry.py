"""Minimal periodic MSFS 2024 telemetry logger for Jaime foundation verification.

Samples aircraft telemetry via SimConnect every 30 seconds (configurable),
prints a concise 1-line summary to the console, and writes a CSV log under logs/.
"""

from __future__ import annotations

import argparse
import csv
from datetime import datetime
from pathlib import Path
import sys
import time
from typing import Any

from simconnect import MockSimConnect, SimConnect

DEFAULT_INTERVAL_SECONDS = 30.0

TELEMETRY_SIMVARS: list[dict[str, str]] = [
    {"name": "TITLE"},
    {"name": "PLANE LATITUDE", "units": "degrees"},
    {"name": "PLANE LONGITUDE", "units": "degrees"},
    {"name": "PLANE ALTITUDE", "units": "feet"},
    {"name": "PLANE ALT ABOVE GROUND", "units": "feet"},
    {"name": "AIRSPEED INDICATED", "units": "knots"},
    {"name": "GROUND VELOCITY", "units": "knots"},
    {"name": "VERTICAL SPEED", "units": "feet per minute"},
    {"name": "PLANE HEADING DEGREES MAGNETIC", "units": "degrees"},
    {"name": "PLANE PITCH DEGREES", "units": "degrees"},
    {"name": "PLANE BANK DEGREES", "units": "degrees"},
    {"name": "SIM ON GROUND", "units": "bool"},
    {"name": "AUTOPILOT MASTER", "units": "bool"},
    {"name": "AUTOPILOT HEADING LOCK", "units": "bool"},
    {"name": "AUTOPILOT HEADING LOCK DIR", "units": "degrees"},
    {"name": "AUTOPILOT ALTITUDE LOCK", "units": "bool"},
    {"name": "AUTOPILOT ALTITUDE LOCK VAR", "units": "feet"},
    {"name": "FLAPS HANDLE PERCENT", "units": "percent"},
    {"name": "GEAR HANDLE POSITION", "units": "bool"},
]

CSV_COLUMNS = [
    "timestamp",
    "elapsed_s",
    "title",
    "lat_deg",
    "lon_deg",
    "alt_msl_ft",
    "alt_agl_ft",
    "ias_kt",
    "gs_kt",
    "vs_fpm",
    "hdg_mag_deg",
    "pitch_deg",
    "bank_deg",
    "on_ground",
    "ap_master",
    "ap_hdg_lock",
    "ap_hdg_bug_deg",
    "ap_alt_lock",
    "ap_alt_bug_ft",
    "flaps_pct",
    "gear_down",
]


def _num(data: dict[str, Any], key: str, digits: int = 2) -> str:
    val = data.get(key)
    if isinstance(val, (int, float)):
        return f"{float(val):.{digits}f}"
    return ""


def _flag(data: dict[str, Any], key: str) -> int:
    val = data.get(key)
    return 1 if bool(val) else 0


def format_console_line(sample_no: int, ts_short: str, data: dict[str, Any]) -> str:
    alt = float(data.get("PLANE ALTITUDE") or 0.0)
    agl = float(data.get("PLANE ALT ABOVE GROUND") or 0.0)
    ias = float(data.get("AIRSPEED INDICATED") or 0.0)
    gs = float(data.get("GROUND VELOCITY") or 0.0)
    vs = float(data.get("VERTICAL SPEED") or 0.0)
    hdg = float(data.get("PLANE HEADING DEGREES MAGNETIC") or 0.0) % 360.0
    lat = float(data.get("PLANE LATITUDE") or 0.0)
    lon = float(data.get("PLANE LONGITUDE") or 0.0)
    gnd = "GND" if _flag(data, "SIM ON GROUND") else "AIR"
    ap = "ON" if _flag(data, "AUTOPILOT MASTER") else "OFF"
    hdg_bug = float(data.get("AUTOPILOT HEADING LOCK DIR") or 0.0) % 360.0
    alt_bug = float(data.get("AUTOPILOT ALTITUDE LOCK VAR") or 0.0)
    flaps = float(data.get("FLAPS HANDLE PERCENT") or 0.0)
    gear = "DN" if _flag(data, "GEAR HANDLE POSITION") else "UP"

    return (
        f"[{ts_short}] #{sample_no:03d} | {gnd} | "
        f"ALT {alt:6.0f}ft (AGL {agl:5.0f}ft) | "
        f"IAS {ias:5.1f}kt GS {gs:5.1f}kt | VS {vs:+6.0f}fpm | "
        f"HDG {hdg:05.1f}° | POS {lat:+.4f},{lon:+.4f} | "
        f"AP:{ap}(HDG {hdg_bug:03.0f}° ALT {alt_bug:.0f}ft) | "
        f"FLAP {flaps:3.0f}% GEAR:{gear}"
    )


def build_csv_row(timestamp_iso: str, elapsed_s: float, data: dict[str, Any]) -> dict[str, Any]:
    return {
        "timestamp": timestamp_iso,
        "elapsed_s": f"{elapsed_s:.1f}",
        "title": str(data.get("TITLE") or ""),
        "lat_deg": _num(data, "PLANE LATITUDE", 6),
        "lon_deg": _num(data, "PLANE LONGITUDE", 6),
        "alt_msl_ft": _num(data, "PLANE ALTITUDE", 1),
        "alt_agl_ft": _num(data, "PLANE ALT ABOVE GROUND", 1),
        "ias_kt": _num(data, "AIRSPEED INDICATED", 1),
        "gs_kt": _num(data, "GROUND VELOCITY", 1),
        "vs_fpm": _num(data, "VERTICAL SPEED", 0),
        "hdg_mag_deg": _num(data, "PLANE HEADING DEGREES MAGNETIC", 1),
        "pitch_deg": _num(data, "PLANE PITCH DEGREES", 2),
        "bank_deg": _num(data, "PLANE BANK DEGREES", 2),
        "on_ground": _flag(data, "SIM ON GROUND"),
        "ap_master": _flag(data, "AUTOPILOT MASTER"),
        "ap_hdg_lock": _flag(data, "AUTOPILOT HEADING LOCK"),
        "ap_hdg_bug_deg": _num(data, "AUTOPILOT HEADING LOCK DIR", 1),
        "ap_alt_lock": _flag(data, "AUTOPILOT ALTITUDE LOCK"),
        "ap_alt_bug_ft": _num(data, "AUTOPILOT ALTITUDE LOCK VAR", 0),
        "flaps_pct": _num(data, "FLAPS HANDLE PERCENT", 1),
        "gear_down": _flag(data, "GEAR HANDLE POSITION"),
    }


def default_log_path() -> Path:
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return Path("logs") / f"telemetry_{stamp}.csv"


def run_logger(
    interval_s: float = DEFAULT_INTERVAL_SECONDS,
    out_path: Path | None = None,
    dll_path: str | None = None,
    timeout_s: float = 3.0,
    max_samples: int | None = None,
    use_mock: bool = False,
) -> int:
    csv_path = out_path or default_log_path()
    csv_path.parent.mkdir(parents=True, exist_ok=True)

    try:
        sc: SimConnect | MockSimConnect = (
            MockSimConnect(name="JaimeTelemetryLogger")
            if use_mock
            else SimConnect(name="JaimeTelemetryLogger", dll_path=dll_path)
        )
    except FileNotFoundError as exc:
        print(f"[NG] SimConnect.dll が見つかりません:\n{exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(
            f"[NG] MSFS 2024 への接続に失敗しました: {exc}\n"
            "MSFS 2024 が起動しているか確認してください。",
            file=sys.stderr,
        )
        return 1

    print("=== Jaime MSFS 2024 テレメトリー記録ツール ===")
    if isinstance(sc, SimConnect):
        print(f"接続     : LIVE MSFS 2024 (DLL: {sc.dll_path})")
    else:
        print("接続     : MOCK (オフラインテスト)")
    print(f"記録間隔 : {interval_s:.1f} 秒ごと")
    print(f"保存先   : {csv_path.resolve()}")
    print("終了するには Ctrl+C を押してください。")
    print("-" * 100, flush=True)

    t_start = time.monotonic()
    sample_no = 0
    printed_title = False

    with sc, csv_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        fh.flush()

        try:
            while True:
                now = datetime.now()
                elapsed = time.monotonic() - t_start
                data = sc.get_simdata(TELEMETRY_SIMVARS, timeout_seconds=timeout_s)
                if data:
                    sample_no += 1
                    if not printed_title:
                        print(f"[INFO] 機体: {data.get('TITLE')}", flush=True)
                        printed_title = True
                    row = build_csv_row(now.isoformat(timespec="seconds"), elapsed, data)
                    writer.writerow(row)
                    fh.flush()
                    print(format_console_line(sample_no, now.strftime("%H:%M:%S"), data), flush=True)
                else:
                    print(
                        f"[{now.strftime('%H:%M:%S')}] [WARN] テレメトリー取得がタイムアウトしました（次の間隔で再試行）",
                        flush=True,
                    )

                if max_samples is not None and sample_no >= max_samples:
                    break

                # Sleep in short increments so Ctrl+C responds immediately
                next_tick = t_start + (sample_no if sample_no > 0 else 1) * interval_s
                while time.monotonic() < next_tick:
                    remaining = next_tick - time.monotonic()
                    time.sleep(min(0.25, max(0.0, remaining)))
        except KeyboardInterrupt:
            print("\n記録を停止しました。", flush=True)

    print(f"保存完了: {sample_no} サンプル -> {csv_path.resolve()}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="MSFS 2024 テレメトリーを一定間隔（デフォルト30秒）でコンソール表示＆CSV記録する"
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=DEFAULT_INTERVAL_SECONDS,
        help="記録間隔（秒、デフォルト: 30）",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="出力CSVパス（省略時: logs/telemetry_YYYYMMDD_HHMMSS.csv）",
    )
    parser.add_argument(
        "--dll",
        dest="dll_path",
        default=None,
        help="SimConnect.dll のパス（省略時は自動探索）",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=3.0,
        help="1回の読み取りタイムアウト秒数（デフォルト: 3.0）",
    )
    parser.add_argument(
        "--count",
        type=int,
        default=None,
        help="指定サンプル数で自動終了（省略時は Ctrl+C まで継続）",
    )
    parser.add_argument(
        "--mock",
        action="store_true",
        help="MSFS 2024 なしで MockSimConnect による動作確認を行う",
    )
    args = parser.parse_args(argv)
    return run_logger(
        interval_s=max(1.0, args.interval),
        out_path=args.out,
        dll_path=args.dll_path,
        timeout_s=args.timeout,
        max_samples=args.count,
        use_mock=args.mock,
    )


if __name__ == "__main__":
    raise SystemExit(main())
