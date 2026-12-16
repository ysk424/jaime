"""MSFS 2024 <-> Python 3.13 SimConnect minimal connectivity & read/write test CLI."""

from __future__ import annotations

import argparse
import sys
import time
from typing import Any

from simconnect import MockSimConnect, SimConnect


def _angular_diff_deg(a: float, b: float) -> float:
    return abs((a - b + 180.0) % 360.0 - 180.0)


def _format_float(value: Any, unit: str) -> str:
    if isinstance(value, (int, float)):
        return f"{value:.2f} {unit}"
    return f"{value!r}"


def run_test(
    heading: int = 270,
    dll_path: str | None = None,
    timeout: float = 3.0,
    no_write: bool = False,
    use_mock: bool = False,
) -> int:
    target_heading = int(heading) % 360

    print("=== Jaime SimConnect 疎通確認テスト ===")
    print(f"Python: {sys.version.split()[0]} / Mode: {'MOCK (offline)' if use_mock else 'LIVE (MSFS 2024)'}")

    try:
        sc: SimConnect | MockSimConnect = (
            MockSimConnect(name="JaimeTest")
            if use_mock
            else SimConnect(name="JaimeTest", dll_path=dll_path)
        )
    except FileNotFoundError as exc:
        print(f"[NG] SimConnect.dll が見つかりません:\n{exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(
            f"[NG] MSFS 2024 への SimConnect 接続に失敗しました: {exc}\n"
            "MSFS 2024 が起動しており、フライト（またはメインメニュー）が立ち上がっているか確認してください。",
            file=sys.stderr,
        )
        return 1

    with sc:
        if isinstance(sc, SimConnect):
            print(f"[OK] 1. MSFS 2024 接続成功 (DLL: {sc.dll_path})")
        else:
            print("[OK] 1. MockSimConnect 接続成功 (オフライン検証モード)")

        # 2. Read TITLE, PLANE ALTITUDE, PLANE HEADING DEGREES MAGNETIC
        simvars = [
            {"name": "TITLE"},
            {"name": "PLANE ALTITUDE", "units": "feet"},
            {"name": "PLANE HEADING DEGREES MAGNETIC", "units": "degrees"},
            {"name": "AUTOPILOT HEADING LOCK DIR", "units": "degrees"},
        ]
        data = sc.get_simdata(simvars, timeout_seconds=timeout)
        if not data:
            print("[NG] 2. SimVar の読み取りがタイムアウトしました。", file=sys.stderr)
            return 3

        title = data.get("TITLE")
        altitude_ft = data.get("PLANE ALTITUDE")
        heading_mag = data.get("PLANE HEADING DEGREES MAGNETIC")
        hdg_bug_before = data.get("AUTOPILOT HEADING LOCK DIR")

        print("[OK] 2. 現在値読み取り成功:")
        print(f"       機体名 (TITLE)                       : {title}")
        print(f"       現在高度 (PLANE ALTITUDE)            : {_format_float(altitude_ft, 'ft')}")
        print(f"       現在ヘディング (HEADING MAGNETIC)    : {_format_float(heading_mag, 'deg')}")
        print(f"       現在のAPヘディングバグ               : {_format_float(hdg_bug_before, 'deg')}")

        if no_write:
            print("[SKIP] 3. --no-write 指定のため書き込みテストをスキップしました。")
            return 0

        # 3. Safe write test: HEADING_BUG_SET -> read back AUTOPILOT HEADING LOCK DIR
        print(f"[..] 3. HEADING_BUG_SET = {target_heading:03d}° を送信中...")
        sc.send_event("HEADING_BUG_SET", target_heading)

        deadline = time.monotonic() + max(0.5, timeout)
        hdg_bug_after = None
        verified = False
        while time.monotonic() < deadline:
            hdg_bug_after = sc.get_simdatum(
                "AUTOPILOT HEADING LOCK DIR", units="degrees", timeout_seconds=min(1.0, timeout)
            )
            if isinstance(hdg_bug_after, (int, float)) and _angular_diff_deg(float(hdg_bug_after), float(target_heading)) <= 1.0:
                verified = True
                break
            time.sleep(0.15)

        if verified:
            print(
                f"[OK] 3. 書き込み反映を確認: AUTOPILOT HEADING LOCK DIR = "
                f"{_format_float(hdg_bug_after, 'deg')} (目標: {target_heading:03d}°)"
            )
            print("=== すべての疎通テストに合格しました ===")
            return 0

        print(
            f"[NG] 3. HEADING_BUG_SET ({target_heading:03d}°) の反映を確認できませんでした "
            f"(再読み取り値: {_format_float(hdg_bug_after, 'deg')})。\n"
            "※ 機体によってはフライト開始前や独自オートパイロット実装で標準イベントが無視される場合があります。",
            file=sys.stderr,
        )
        return 4


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="MSFS 2024 SimConnect 疎通確認テスト (Python 3.13)"
    )
    parser.add_argument(
        "--heading",
        type=int,
        default=270,
        help="HEADING_BUG_SET で書き込むテスト方位 (0-359、デフォルト: 270)",
    )
    parser.add_argument(
        "--dll",
        dest="dll_path",
        default=None,
        help="SimConnect.dll のパスを明示指定（未指定時は SIMCONNECT_DLL_PATH / 標準SDKパスを探索）",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=3.0,
        help="読み取り・反映確認のタイムアウト秒数（デフォルト: 3.0）",
    )
    parser.add_argument(
        "--no-write",
        action="store_true",
        help="読み取りのみ実施し、HEADING_BUG_SET への書き込みを行わない",
    )
    parser.add_argument(
        "--mock",
        action="store_true",
        help="MSFS 2024 なしで MockSimConnect を使ったオフライン動作確認を行う",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return run_test(
        heading=args.heading,
        dll_path=args.dll_path,
        timeout=args.timeout,
        no_write=args.no_write,
        use_mock=args.mock,
    )


if __name__ == "__main__":
    raise SystemExit(main())
