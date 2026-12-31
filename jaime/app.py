"""Jaime main always-on co-pilot runtime (Gemini 4 Live API default + optional REST fallback)."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys
import time
import urllib.error

import sounddevice as sd

from .afk_guard import AfkGuard
from .airports import AirportDatabase, RunwayDatabase
from .approach import (
    VOICE_FILE_SPECS,
    ApproachAssistant,
    default_voices_dir,
)
from .audio import (
    DEFAULT_MIC_QUERY,
    MicRecorder,
    StreamingPcmPlayer,
    find_input_device,
    list_audio_devices,
    play_beep,
)
from .autopilot import AutopilotController
from .flight_guard import (
    AircraftGuardProfile,
    FlightGuard,
    PROFILE_LABELS_JA,
    gear_height_for_profile,
    has_retractable_gear_for_profile,
    profile_for_mode_button,
    watch_neofly_log_for_profile,
)
from .flight_plan import FlightPlanStore, parse_destination_args
from .gemini import DEFAULT_VOICE, load_gemini_api_key
from .live_brain import DEFAULT_IDLE_TIMEOUT_SECONDS, DEFAULT_LIVE_MODEL, GeminiLiveBrain
from .neofly_log import NeoFlyLogMonitor, WindowsSpeechSpeaker
from .notepad import FlightNotepad
from .ptt import (
    AFK_ON_BUTTON,
    DEFAULT_AFK_BUTTONS,
    DEFAULT_BUTTON,
    DEFAULT_MODE_BUTTONS,
    DEFAULT_PID,
    DEFAULT_VID,
    HidPttListener,
    HidRotaryMonitor,
    MOZA_MTQ_PID,
    MOZA_MTQ_VID,
)
from .screen import ScreenCapturer
from .telemetry import TelemetryMonitor

MIN_HOLD_SECONDS = 0.12


def run_jaime(args: argparse.Namespace) -> int:
    if args.list_devices:
        list_audio_devices()
        return 0

    dest_icao, dest_runway = parse_destination_args(args.destination, args.runway)

    api_key = load_gemini_api_key()
    mic_idx, mic_dev = find_input_device(args.mic)
    mic_api = sd.query_hostapis(mic_dev["hostapi"])["name"]
    recorder = MicRecorder(mic_idx, mic_dev)
    recorder.open_stream()

    airport_db = AirportDatabase()
    dest_name = ""
    dest_latlon: tuple[float, float] | None = None
    if dest_icao:
        dest_rec = airport_db.lookup(dest_icao)
        if dest_rec is not None:
            dest_name = dest_rec.name
            dest_latlon = (dest_rec.lat_deg, dest_rec.lon_deg)
    else:
        airport_db.prewarm_async()
    runway_db = RunwayDatabase()
    runway_db.prewarm_async()

    notepad = FlightNotepad(path=args.memo)
    screen_capturer = ScreenCapturer(monitor_index=args.monitor)

    pln_store = FlightPlanStore(
        destination_icao=dest_icao,
        destination_runway=dest_runway,
        destination_name=dest_name,
        destination_latlon=dest_latlon,
        enable_pln=False,
    )

    live_brain: GeminiLiveBrain | None = None
    approach_assistant: ApproachAssistant | None = None
    flight_guard: FlightGuard | None = None
    neofly_monitor: NeoFlyLogMonitor | None = None
    afk_guard: AfkGuard | None = None
    sapi_speaker: WindowsSpeechSpeaker | None = None

    def on_mission_change(reason: str) -> None:
        pln_store.clear()
        if approach_assistant is not None:
            approach_assistant.stop(f"ミッション切替 ({reason})")
        if flight_guard is not None:
            flight_guard.reset_for_mission()
        if afk_guard is not None:
            afk_guard.reset_for_mission()
        if live_brain is not None:
            live_brain.reset_session(reason)
        memo_note = f"（メモ帳 {notepad.line_count()}行は保持）" if not notepad.is_empty() else ""
        dest_note = f"（目的地 {dest_icao}{f' RWY {dest_runway}' if dest_runway else ''} は保持）" if dest_icao else ""
        print(
            f"\n[{time.strftime('%H:%M:%S')}] [MISSION] 新しいミッション/フライト検知 ({reason}) "
            f"-> 会話記憶・進入補助・監視状態をリセットしました{dest_note}{memo_note}",
            flush=True,
        )

    monitor = TelemetryMonitor(
        poll_interval_s=args.poll_interval,
        dll_path=args.dll_path,
        use_mock=args.mock,
        on_mission_change=on_mission_change,
    )
    monitor.start()
    init_snapshot = monitor.get_snapshot()
    plan = pln_store.get_plan(snapshot=init_snapshot)
    autopilot = AutopilotController(monitor=monitor)
    mode_switch: HidRotaryMonitor | None = None
    initial_mode_btn: int | None = None
    initial_afk_btn: int | None = None
    initial_profile = AircraftGuardProfile.UNKNOWN

    def _on_mode_button_change(btn: int) -> None:
        new_profile = profile_for_mode_button(btn)
        if flight_guard is not None:
            flight_guard.set_profile(new_profile, button=btn)
        if approach_assistant is not None:
            approach_assistant.set_gear_height_ft(gear_height_for_profile(new_profile))
            approach_assistant.set_retractable_gear(has_retractable_gear_for_profile(new_profile))
            if new_profile == AircraftGuardProfile.OFF:
                approach_assistant.stop(f"モードスイッチ{btn}(OFF)により自動停止")
        if neofly_monitor is not None:
            neofly_monitor.set_enabled(watch_neofly_log_for_profile(new_profile))

    def _on_afk_button_change(btn: int) -> None:
        if afk_guard is not None:
            afk_guard.set_armed(btn == AFK_ON_BUTTON, button=btn)

    if not args.no_mode_switch:
        try:
            mode_switch = HidRotaryMonitor(
                vid=args.mode_vid,
                pid=args.mode_pid,
                buttons=DEFAULT_MODE_BUTTONS,
                on_change=_on_mode_button_change,
                extra_groups={"afk": (DEFAULT_AFK_BUTTONS, _on_afk_button_change)},
            )
            initial_mode_btn = mode_switch.start(wait_initial_s=0.5)
            initial_afk_btn = mode_switch.get_group_button("afk")
            initial_profile = profile_for_mode_button(initial_mode_btn)
        except Exception as exc:
            mode_switch = None
            print(f"[{time.strftime('%H:%M:%S')}] [MODE SW ] 未接続（Unknown/共通アラームのみで起動）: {exc}", flush=True)

    approach_assistant = ApproachAssistant(
        monitor=monitor,
        airport_db=airport_db,
        runway_db=runway_db,
        voices_dir=args.voices_dir,
        gear_height_ft=gear_height_for_profile(initial_profile),
        has_retractable_gear=has_retractable_gear_for_profile(initial_profile),
        on_status=lambda msg: print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True),
        is_suppressed=lambda: (flight_guard is not None and flight_guard.profile == AircraftGuardProfile.OFF),
    )
    loaded_voices, _missing_voices = approach_assistant.voice.reload_clips()
    flight_guard = FlightGuard(
        monitor=monitor,
        voice=approach_assistant.voice,
        enabled=not bool(args.no_flight_guard),
        profile=initial_profile,
        on_status=lambda msg: print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True),
    )
    flight_guard.start()

    sapi_speaker = WindowsSpeechSpeaker()
    sapi_speaker.start()

    neofly_monitor = NeoFlyLogMonitor(
        enabled=watch_neofly_log_for_profile(initial_profile),
        dedupe_window_s=20.0,
        speaker=sapi_speaker.speak,
        on_status=lambda msg: print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True),
    )
    neofly_monitor.start()

    afk_guard = AfkGuard(
        monitor=monitor,
        flight_plan_store=pln_store,
        airport_db=airport_db,
        speaker=sapi_speaker.speak,
        on_status=lambda msg: print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True),
        armed=(initial_afk_btn == AFK_ON_BUTTON),
    )
    monitor.add_snapshot_listener(afk_guard.on_snapshot)

    live_brain = GeminiLiveBrain(
        api_key=api_key,
        autopilot=autopilot,
        live_model=args.live_model,
        voice_name=args.voice,
        idle_timeout_s=args.idle_timeout,
        on_status=lambda msg: print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True),
        flight_plan_store=pln_store,
        airport_db=airport_db,
        notepad=notepad,
        screen_capturer=screen_capturer,
        approach_assistant=approach_assistant,
        flight_guard=flight_guard,
    )

    ptt = HidPttListener(vid=args.vid, pid=args.pid, button=args.button)

    print("========================================================================")
    print("  副操縦士 Jaime Sommers（ジェイミー） 起動")
    print("========================================================================")
    if args.mock:
        sc_status = "MOCK"
    elif monitor.connected:
        ie_tag = "InputEvents対応" if monitor.has_input_events else "標準K-Eventのみ"
        sc_status = f"接続済（{ie_tag}）"
    else:
        sc_status = "待機中（MSFS起動で自動接続）"
    print(f"SimConnect  : {sc_status}")
    if plan is not None:
        apt_label = f"{plan.destination_id} ({plan.destination_name})" if plan.destination_name else plan.destination_id
        rwy_val = plan.effective_arrival_runway()
        rwy_label = f" / RWY {rwy_val}" if rwy_val else ""
        coord_note = "" if plan.destination_latlon is not None else "（空港座標未取得）"
        print(f"目的地      : {apt_label}{rwy_label}{coord_note}")
    else:
        print("目的地      : 未指定（./start.ps1 <4桁ICAO> [滑走路] で指定可）")
    print(f"メモ帳      : {notepad.summary_status()}  ({notepad.path})")
    print(f"進入補助音声: {len(loaded_voices)}/{len(VOICE_FILE_SPECS)} 件読込済  ({approach_assistant.voice.voices_dir})")
    print(f"常時監視    : {flight_guard.status_summary_ja()}")
    print(f"AFK監視     : {afk_guard.status_summary_ja()}")
    print(f"NeoFlyログ  : {neofly_monitor.status_summary_ja()}")
    if mode_switch is not None:
        lbl = PROFILE_LABELS_JA.get(initial_profile, initial_profile.value)
        btn_str = f"Button {initial_mode_btn}" if initial_mode_btn is not None else "初期位置未検出"
        print(
            f"モード切替  : {mode_switch.product_name} / {btn_str} -> {lbl} "
            "(17:OFF / 18:Unknown / 19:PC-12 / 20:C172・NeoFly Online / 21:予約 / 27:AFK監視ON・28:OFF)"
        )
    elif args.no_mode_switch:
        print("モード切替  : 無効（--no-mode-switch / Unknown 共通アラームのみ）")
    else:
        print("モード切替  : 未接続（Unknown 共通アラームのみ）")
    mon_label = "全モニター" if args.monitor == 0 else f"モニター {args.monitor}"
    print(f"画面読取    : {mon_label}（オンデマンド取得・待機コスト 0円）")
    print(f"PTTデバイス : {ptt.product_name} / Button {args.button}")
    print(f"使用マイク  : [{mic_idx}] {mic_dev['name']} ({mic_api})")
    print(
        f"Gemini Live : {args.live_model} (voice={args.voice} / オンデマンド自動接続・無操作 {args.idle_timeout:.0f}秒で自動切断)"
    )
    print("------------------------------------------------------------------------")
    print(f"Button {args.button} を押したまま話しかけ、離すとジェイミーが応答します。")
    print("AP / ILS 周波数操作は復唱なしで即セットし、「○○、セットしました。」と応答します。")
    print("画面読取＆メモ帳：「画面を見て〇〇をメモして」で保存、「メモをすべて消去して」で完全消去します。")
    print("ミッション切替時は会話記憶・進入補助・監視状態をリセットします（起動時指定の目的地とテキストメモ帳は保持）。")
    print("終了するには Ctrl+C を押してください。")
    print("------------------------------------------------------------------------", flush=True)

    recording = False
    busy = False
    ptt_down_at = 0.0

    def on_push() -> None:
        nonlocal recording, ptt_down_at
        if recording or busy:
            return
        # Start recording FIRST (0ms latency with 200ms pre-roll), then prewarm Live WS & async click tone
        recorder.start()
        recording = True
        ptt_down_at = time.monotonic()
        if live_brain is not None:
            live_brain.prewarm()
        play_beep(1050.0, 0.035)
        print(f"\n[{time.strftime('%H:%M:%S')}] [PTT ON ] 録音中...", flush=True)

    def on_release() -> None:
        nonlocal recording, busy
        if not recording:
            return
        recording = False
        held_s = time.monotonic() - ptt_down_at
        wav_bytes, rec_sec, rms = recorder.stop_to_wav()
        play_beep(720.0, 0.04)

        if held_s < MIN_HOLD_SECONDS:
            print(f"[{time.strftime('%H:%M:%S')}] [SKIP   ] 押下が短すぎます ({held_s:.2f}s)", flush=True)
            return
        if not wav_bytes:
            print(
                f"[{time.strftime('%H:%M:%S')}] [MIC WARN] 録音データが空でした ({held_s:.2f}s) -> マイク再接続中...",
                flush=True,
            )
            try:
                recorder.reopen_stream()
                print(f"[{time.strftime('%H:%M:%S')}] [MIC OK ] マイクストリームを再接続しました", flush=True)
            except Exception as exc:
                print(f"[{time.strftime('%H:%M:%S')}] [MIC ERR] マイク再接続失敗: {exc}", flush=True)
            return

        print(
            f"[{time.strftime('%H:%M:%S')}] [PTT OFF] 録音完了 ({rec_sec:.2f}s, RMS={rms:.4f}) -> 送信中...",
            flush=True,
        )
        busy = True
        try:
            snapshot = monitor.refresh_now(timeout_s=1.0) or monitor.get_snapshot()
            current_plan = pln_store.get_plan(snapshot=snapshot)

            with StreamingPcmPlayer(samplerate=24000) as player:
                turn = live_brain.handle_audio(
                    wav_bytes,
                    snapshot=snapshot,
                    flight_plan=current_plan,
                    on_audio_chunk=None if args.no_tts else player.write,
                )
            for log_line in turn.action_logs:
                print(f"[{time.strftime('%H:%M:%S')}] {log_line}", flush=True)
            fa_str = f"{turn.first_audio_ms:.0f}ms" if turn.first_audio_ms is not None else "n/a"
            print(
                f"[{time.strftime('%H:%M:%S')}] Jaime (初声 {fa_str} / 計 {turn.total_ms/1000:.2f}s): "
                f"{turn.transcript or '(音声応答のみ)'}",
                flush=True,
            )
            print(f"[{time.strftime('%H:%M:%S')}] [READY  ] 待機中", flush=True)
        except Exception as exc:
            if isinstance(exc, urllib.error.HTTPError):
                body = exc.read().decode("utf-8", errors="replace")[:240]
                print(f"[NG] Gemini API エラー (HTTP {exc.code}): {body}", file=sys.stderr, flush=True)
            else:
                detail = str(exc) or type(exc).__name__
                print(f"[NG] 処理エラー ({type(exc).__name__}): {detail}", file=sys.stderr, flush=True)
            if live_brain is not None:
                live_brain.reset_session(None)
            if not args.no_tts and approach_assistant is not None:
                approach_assistant.voice.start()
                approach_assistant.voice.enqueue("retry", high_priority=True)
            print(f"[{time.strftime('%H:%M:%S')}] [READY  ] 待機中", flush=True)
        finally:
            busy = False

    def on_ptt_disconnect() -> None:
        nonlocal recording
        if recording:
            recording = False
            recorder.stop_to_wav()

    try:
        ptt.run(
            on_push=on_push,
            on_release=on_release,
            on_status=lambda msg: print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True),
            on_disconnect=on_ptt_disconnect,
        )
    except KeyboardInterrupt:
        print("\nジェイミーを終了しました。")
    finally:
        if recording:
            recorder.stop_to_wav()
        recorder.close()
        if mode_switch is not None:
            mode_switch.stop()
        if afk_guard is not None:
            monitor.remove_snapshot_listener(afk_guard.on_snapshot)
        if neofly_monitor is not None:
            neofly_monitor.stop()
        if sapi_speaker is not None:
            sapi_speaker.stop()
        if flight_guard is not None:
            flight_guard.stop()
        if approach_assistant is not None:
            approach_assistant.close()
        if live_brain is not None:
            live_brain.close()
        monitor.stop()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="副操縦士 Jaime Sommers（ジェイミー） — MSFS 2024 音声コパイロット (Gemini 4 Live)"
    )
    parser.add_argument(
        "destination",
        nargs="?",
        default=None,
        help="目的地の空港4桁ICAOコード（省略可、例: RJTT）",
    )
    parser.add_argument(
        "runway",
        nargs="?",
        default=None,
        help="目的地の滑走路番号（省略可、例: 25R / 34L / 16）",
    )
    parser.add_argument("--live-model", default=DEFAULT_LIVE_MODEL, help=f"Live API モデル (デフォルト: {DEFAULT_LIVE_MODEL})")
    parser.add_argument(
        "--idle-timeout",
        type=float,
        default=DEFAULT_IDLE_TIMEOUT_SECONDS,
        help=f"Live セッション自動切断までの無操作秒数 (デフォルト: {DEFAULT_IDLE_TIMEOUT_SECONDS:.0f})",
    )
    parser.add_argument(
        "--memo",
        type=Path,
        default=None,
        help="テキストメモ帳ファイルのパス（デフォルト: リポジトリ直下の jaime_memo.local.txt）",
    )
    parser.add_argument(
        "--voices-dir",
        type=Path,
        default=default_voices_dir(),
        help="進入補助・常時監視用の事前録音 WAV フォルダ（デフォルト: voices/approach）",
    )
    parser.add_argument(
        "--no-flight-guard",
        action="store_true",
        help="起動時の常時フライト監視（速度超過・フラップ・バンク・失速・着陸灯）を無効にする",
    )
    parser.add_argument(
        "--monitor",
        type=int,
        default=1,
        help="画面読み取り対象のモニター番号（1=メイン画面, 0=全モニター結合 / デフォルト: 1）",
    )
    parser.add_argument("--dll", dest="dll_path", default=None, help="SimConnect.dll のパス（省略時は自動探索）")
    parser.add_argument("--poll-interval", type=float, default=1.0, help="SimConnect 監視間隔秒数 (デフォルト: 1.0)")
    parser.add_argument("--mic", default=DEFAULT_MIC_QUERY, help=f"マイク検索語 (デフォルト: {DEFAULT_MIC_QUERY})")
    parser.add_argument("--button", type=int, default=DEFAULT_BUTTON, help=f"PTT ボタン番号 (デフォルト: {DEFAULT_BUTTON})")
    parser.add_argument("--vid", type=lambda s: int(s, 0), default=DEFAULT_VID, help=f"HID VID (デフォルト: 0x{DEFAULT_VID:04X})")
    parser.add_argument("--pid", type=lambda s: int(s, 0), default=DEFAULT_PID, help=f"HID PID (デフォルト: 0x{DEFAULT_PID:04X})")
    parser.add_argument(
        "--mode-vid",
        type=lambda s: int(s, 0),
        default=MOZA_MTQ_VID,
        help=f"モード切替ロータリー HID VID (デフォルト: 0x{MOZA_MTQ_VID:04X})",
    )
    parser.add_argument(
        "--mode-pid",
        type=lambda s: int(s, 0),
        default=MOZA_MTQ_PID,
        help=f"モード切替ロータリー HID PID (デフォルト: 0x{MOZA_MTQ_PID:04X})",
    )
    parser.add_argument(
        "--no-mode-switch",
        action="store_true",
        help="MOZA 17-21番ロータリースイッチ監視を無効にする",
    )
    parser.add_argument("--voice", default=DEFAULT_VOICE, help=f"声質 (デフォルト: {DEFAULT_VOICE})")
    parser.add_argument("--no-tts", action="store_true", help="音声再生をスキップしてテキスト表示のみにする")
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
