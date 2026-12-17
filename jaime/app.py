"""Jaime v0.1 main always-on co-pilot runtime (PTT + Glass Cockpit Telemetry + Flight Plan + AP Control)."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys
import time
import urllib.error

import sounddevice as sd

from .audio import DEFAULT_MIC_QUERY, MicRecorder, find_input_device, list_audio_devices, play_audio, play_beep
from .autopilot import AutopilotController
from .brain import DEFAULT_CHAT_MODEL, DEFAULT_TTS_MODEL, DEFAULT_VOICE, JaimeBrain, load_gemini_api_key
from .flight_plan import FlightPlanStore
from .ptt import DEFAULT_BUTTON, DEFAULT_PID, DEFAULT_VID, HidPttListener
from .telemetry import TelemetryMonitor

MIN_HOLD_SECONDS = 0.25


def run_jaime(args: argparse.Namespace) -> int:
    if args.list_devices:
        list_audio_devices()
        return 0

    api_key = load_gemini_api_key()
    mic_idx, mic_dev = find_input_device(args.mic)
    mic_api = sd.query_hostapis(mic_dev["hostapi"])["name"]
    recorder = MicRecorder(mic_idx, mic_dev)

    pln_store = FlightPlanStore(pln_path=args.pln, auto_desktop=not args.no_auto_pln)
    plan = pln_store.get_plan()

    monitor = TelemetryMonitor(
        poll_interval_s=args.poll_interval,
        dll_path=args.dll_path,
        use_mock=args.mock,
    )
    monitor.start()
    autopilot = AutopilotController(monitor=monitor)
    brain = JaimeBrain(
        api_key=api_key,
        autopilot=autopilot,
        chat_model=args.chat_model,
        tts_model=args.tts_model,
        voice_name=args.voice,
    )

    ptt = HidPttListener(vid=args.vid, pid=args.pid, button=args.button)

    print("========================================================================")
    print("  副操縦士 Jaime Sommers（ジェイミー） v0.1 起動")
    print("========================================================================")
    print(f"SimConnect  : {'MOCK' if args.mock else ('接続済' if monitor.connected else '待機中（MSFS起動で自動接続）')}")
    if plan is not None:
        print(f"フライトプラン: {plan.source_path.name} ({plan.departure_id} -> {plan.destination_id}, {plan.fp_type})")
    else:
        print("フライトプラン: 未検出（デスクトップに .pln を保存すると自動読込）")
    print(f"PTTデバイス : {ptt.product_name} / Button {args.button}")
    print(f"使用マイク  : [{mic_idx}] {mic_dev['name']} ({mic_api})")
    print(f"Gemini      : {args.chat_model} + TTS {args.tts_model} (voice={args.voice})")
    print("------------------------------------------------------------------------")
    print(f"Button {args.button} を押したまま話しかけ、離すとジェイミーが応答します。")
    print("AP操作は 1) 指示 -> 2) ジェイミー復唱 -> 3) 「チェック / OK / コレクト」で実行されます。")
    print("終了するには Ctrl+C を押してください。")
    print("------------------------------------------------------------------------", flush=True)

    recording = False
    busy = False
    ptt_down_at = 0.0

    def on_push() -> None:
        nonlocal recording, ptt_down_at
        if recording or busy:
            return
        play_beep(1050.0, 0.04)
        recorder.start()
        recording = True
        ptt_down_at = time.monotonic()
        pending_tag = " [AP承認待ち]" if brain.pending_proposal is not None else ""
        print(f"\n[{time.strftime('%H:%M:%S')}] [PTT ON ]{pending_tag} 録音中...", flush=True)

    def on_release() -> None:
        nonlocal recording, busy
        if not recording:
            return
        recording = False
        held_s = time.monotonic() - ptt_down_at
        wav_bytes, rec_sec, rms = recorder.stop_to_wav()
        play_beep(720.0, 0.04)

        if held_s < MIN_HOLD_SECONDS or not wav_bytes:
            print(f"[{time.strftime('%H:%M:%S')}] [SKIP   ] 押下が短すぎます ({held_s:.2f}s)", flush=True)
            return

        print(
            f"[{time.strftime('%H:%M:%S')}] [PTT OFF] 録音完了 ({rec_sec:.2f}s, RMS={rms:.4f}) -> 思考中...",
            flush=True,
        )
        busy = True
        try:
            # Refresh glass cockpit & flight plan immediately before reasoning
            snapshot = monitor.refresh_now(timeout_s=1.0) or monitor.get_snapshot()
            current_plan = pln_store.get_plan()
            turn = brain.handle_audio(wav_bytes, snapshot=snapshot, flight_plan=current_plan)

            if turn.action_log:
                print(f"[{time.strftime('%H:%M:%S')}] {turn.action_log}", flush=True)
            print(
                f"[{time.strftime('%H:%M:%S')}] Jaime ({turn.chat_seconds:.2f}s): {turn.reply_text}",
                flush=True,
            )

            if not args.no_tts:
                t_tts0 = time.monotonic()
                audio, sr = brain.synthesize_speech(turn.reply_text)
                t_tts = time.monotonic() - t_tts0
                print(f"[{time.strftime('%H:%M:%S')}] [SPEAK  ] 再生中 (TTS {t_tts:.2f}s)...", flush=True)
                play_audio(audio, sr)

            ready_note = "（AP承認待ち: 「チェック / OK / コレクト」または「キャンセル」）" if brain.pending_proposal else ""
            print(f"[{time.strftime('%H:%M:%S')}] [READY  ] 待機中 {ready_note}", flush=True)
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")[:240]
            print(f"[NG] Gemini API エラー (HTTP {exc.code}): {body}", file=sys.stderr, flush=True)
        except Exception as exc:
            print(f"[NG] 処理エラー: {exc}", file=sys.stderr, flush=True)
        finally:
            busy = False

    try:
        ptt.run(on_push=on_push, on_release=on_release)
    except KeyboardInterrupt:
        print("\nジェイミーを終了しました。")
    finally:
        if recording:
            recorder.stop_to_wav()
        monitor.stop()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="副操縦士 Jaime Sommers（ジェイミー）v0.1 — MSFS 2024 音声コパイロット"
    )
    parser.add_argument("--pln", type=Path, default=None, help="読み込む .PLN フライトプランのパス（省略時はデスクトップの最新 .pln を自動読込）")
    parser.add_argument("--no-auto-pln", action="store_true", help="デスクトップの .pln 自動探索を無効化")
    parser.add_argument("--dll", dest="dll_path", default=None, help="SimConnect.dll のパス（省略時は自動探索）")
    parser.add_argument("--poll-interval", type=float, default=1.0, help="SimConnect 監視間隔秒数 (デフォルト: 1.0)")
    parser.add_argument("--mic", default=DEFAULT_MIC_QUERY, help=f"マイク検索語 (デフォルト: {DEFAULT_MIC_QUERY})")
    parser.add_argument("--button", type=int, default=DEFAULT_BUTTON, help=f"PTT ボタン番号 (デフォルト: {DEFAULT_BUTTON})")
    parser.add_argument("--vid", type=lambda s: int(s, 0), default=DEFAULT_VID, help=f"HID VID (デフォルト: 0x{DEFAULT_VID:04X})")
    parser.add_argument("--pid", type=lambda s: int(s, 0), default=DEFAULT_PID, help=f"HID PID (デフォルト: 0x{DEFAULT_PID:04X})")
    parser.add_argument("--chat-model", default=DEFAULT_CHAT_MODEL, help=f"応答モデル (デフォルト: {DEFAULT_CHAT_MODEL})")
    parser.add_argument("--tts-model", default=DEFAULT_TTS_MODEL, help=f"音声合成モデル (デフォルト: {DEFAULT_TTS_MODEL})")
    parser.add_argument("--voice", default=DEFAULT_VOICE, help=f"声質 (デフォルト: {DEFAULT_VOICE})")
    parser.add_argument("--no-tts", action="store_true", help="音声合成をスキップしてテキスト表示のみにする")
    parser.add_argument("--mock", action="store_true", help="MSFS 2024 なしで MockSimConnect を使用する")
    parser.add_argument("--list-devices", action="store_true", help="音声デバイス一覧を表示して終了")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return run_jaime(args)
    except Exception as exc:
        print(f"[NG] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
