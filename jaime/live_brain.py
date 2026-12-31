"""Gemini 4 Live API brain for Jaime Sommers: on-demand WebSocket, instant AP/ILS execution, and mission reset."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Callable
from dataclasses import dataclass
import json
import threading
import time
from typing import Any
import urllib.parse

import websockets
from websockets.exceptions import ConnectionClosed

from .airports import AirportDatabase
from .approach import ApproachAssistant
from .autopilot import (
    AutopilotController,
    AutopilotProposal,
    normalize_runway_code,
    parse_ils_search_result,
    parse_latlon_search_result,
    resolve_direct_to_target,
    validate_overhead_switches,
    validate_proposal,
)
from .flight_guard import FlightGuard, PROFILE_SPECS
from .flight_plan import FlightPlan, FlightPlanStore
from .gemini import (
    DEFAULT_CHAT_MODEL,
    DEFAULT_VOICE,
    clean_for_speech,
    extract_response_text,
    post_generate_content,
)
from .notepad import FlightNotepad
from .screen import ScreenCapturer, parse_screen_inspection_result
from .terrain import (
    DEFAULT_CORRIDOR_NM,
    RouteTerrainChecker,
    build_route_points,
    format_terrain_reply_ja,
)
from .telemetry import (
    TelemetrySnapshot,
    format_clock_direction_ja,
    haversine_nm,
    initial_bearing_deg,
    relative_bearing_to_target_deg,
)

DEFAULT_LIVE_MODEL = "gemini-4-live"
DEFAULT_IDLE_TIMEOUT_SECONDS = 25.0
LIVE_WS_ENDPOINT = (
    "wss://generativelanguage.googleapis.com/ws/"
    "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
)

JAIME_LIVE_SYSTEM_PROMPT = """あなたはMSFS 2024の専属副操縦士「ジェイミー」です。ユーザーを「機長」と呼び、落ち着いた敬語（です・ます）で話してください。

最優先ルール：
- コックピット無線のように短く簡潔に答えること。原則1文、長くても2文以内。
- 前置き・雑談・確認のための復唱・頼まれていない補足はしない。
- 計器・目的地・メモ・位置は必ず添付データとツール結果を使うこと。過去フライトの記憶は使わない。
- 操作系ツールは確認せず即実行する。ツール結果の reply をそのまま短く伝える。
- 空港やウェイポイントの位置は時計表現（機首12時基準）と距離マイルだけで答える。緯度経度・標高は求められたときだけ添える。
- 着陸灯・フラップ・ギア・スロットルは未対応（頼まれたら1文で伝える）。
- 終了指示（「以上」「スタンバイで」等）があれば end_session を呼ぶ。
"""


def _build_live_tools() -> list[dict[str, Any]]:
    return [
        {
            "functionDeclarations": [
                {
                    "name": "set_autopilot_actions",
                    "description": "Set AP bugs/modes or an explicit NAV1/ILS frequency immediately.",
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "sync_heading_to_current": {"type": "BOOLEAN"},
                            "heading_deg": {"type": "INTEGER", "description": "0-360"},
                            "heading_mode": {"type": "BOOLEAN"},
                            "sync_altitude_to_current": {"type": "BOOLEAN"},
                            "altitude_ft": {"type": "INTEGER"},
                            "altitude_mode": {"type": "BOOLEAN"},
                            "vertical_speed_fpm": {"type": "INTEGER"},
                            "vertical_speed_mode": {"type": "BOOLEAN"},
                            "nav_mode": {"type": "BOOLEAN"},
                            "approach_mode": {"type": "BOOLEAN"},
                            "ap_master": {"type": "BOOLEAN"},
                            "nav1_freq_mhz": {"type": "NUMBER", "description": "108.00-117.95 MHz"},
                            "nav1_course_deg": {"type": "INTEGER", "description": "0-360"},
                        },
                    },
                },
                {
                    "name": "set_lights_and_cabin_signs",
                    "description": "Switch overhead lights (excluding manual-only landing lights) and cabin signs.",
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "taxi_lights": {"type": "BOOLEAN"},
                            "beacon_lights": {"type": "BOOLEAN"},
                            "nav_lights": {"type": "BOOLEAN"},
                            "strobe_lights": {"type": "BOOLEAN"},
                            "recognition_lights": {"type": "BOOLEAN"},
                            "wing_lights": {"type": "BOOLEAN"},
                            "logo_lights": {"type": "BOOLEAN"},
                            "no_smoking": {"type": "BOOLEAN"},
                            "seatbelts": {"type": "BOOLEAN"},
                        },
                    },
                },
                {
                    "name": "set_ils_for_runway",
                    "description": "Look up and tune ILS frequency/course to NAV1 Active for a runway.",
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "airport_icao": {"type": "STRING", "description": "Optional ICAO code."},
                            "runway": {"type": "STRING", "description": "Optional runway (e.g. '12L')."},
                            "set_course": {"type": "BOOLEAN"},
                            "approach_mode": {"type": "BOOLEAN"},
                        },
                    },
                },
                {
                    "name": "direct_to_waypoint",
                    "description": "Set heading bug and HDG mode toward a target or next waypoint.",
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "target": {"type": "STRING", "description": "Waypoint/airport/name, or empty for next."},
                        },
                    },
                },
                {
                    "name": "locate_target",
                    "description": "Get nose-relative 36-sector clock direction and NM distance to an airport, waypoint, 'next', or nearest airport.",
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "target": {"type": "STRING", "description": "ICAO, airport name, WP ident, 'next', or empty for destination/nearest."},
                        },
                    },
                },
                {
                    "name": "get_route_max_elevation",
                    "description": "Find the highest terrain elevation (in feet) along the route corridor (e.g. '一番高い地点の標高は？', max terrain elevation) from current position to the configured destination (or optional destination ICAO).",
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "corridor_nm": {"type": "NUMBER", "description": "Half-width corridor in NM (default 3.0)."},
                            "from_current": {"type": "BOOLEAN", "description": "If true, measure from current aircraft position to next WP/destination."},
                            "destination": {"type": "STRING", "description": "Optional destination ICAO or airport name (defaults to startup destination if set)."},
                        },
                    },
                },
                {
                    "name": "inspect_screen",
                    "description": "Capture and read the current screen. Set save_to_note=true to save extracted items to the notepad.",
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "question": {"type": "STRING"},
                            "save_to_note": {"type": "BOOLEAN"},
                            "note_focus": {"type": "STRING", "description": "Items to save when save_to_note is true."},
                        },
                        "required": ["question"],
                    },
                },
                {
                    "name": "add_note",
                    "description": "Append or replace text in the persistent flight notepad.",
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "content": {"type": "STRING"},
                            "replace": {"type": "BOOLEAN"},
                        },
                        "required": ["content"],
                    },
                },
                {
                    "name": "clear_notes",
                    "description": "Erase all notepad entries and reset conversation memory.",
                    "parameters": {"type": "OBJECT", "properties": {}},
                },
                {
                    "name": "start_approach_assist",
                    "description": "Start approach monitor (3.0 deg virtual PAPI, height callouts, 500ft gear warning).",
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "airport_icao": {"type": "STRING", "description": "Optional ICAO or airport name."},
                            "runway": {"type": "STRING", "description": "Optional runway (e.g. '11', '34L')."},
                        },
                    },
                },
                {
                    "name": "stop_approach_assist",
                    "description": "Stop the active approach monitor.",
                    "parameters": {"type": "OBJECT", "properties": {}},
                },
                {
                    "name": "set_flight_guard",
                    "description": "Enable or pause flight-rule warnings (speed limits, flaps, bank, lights, NeoFly rules).",
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "enabled": {"type": "BOOLEAN"},
                        },
                        "required": ["enabled"],
                    },
                },
                {
                    "name": "web_search",
                    "description": "Search the web for geography, landmarks below, or airport info.",
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "query": {"type": "STRING"},
                        },
                        "required": ["query"],
                    },
                },
                {
                    "name": "end_session",
                    "description": "End the voice session when dismissed.",
                    "parameters": {"type": "OBJECT", "properties": {}},
                },
            ]
        }
    ]


def _tool_reply(status: str, reply: str, **extra: Any) -> dict[str, Any]:
    """Build a compact, uniform tool response for Gemini."""
    payload: dict[str, Any] = {"status": status, "reply": reply}
    payload.update(extra)
    return payload


@dataclass(frozen=True)
class LiveTurnResult:
    transcript: str
    action_logs: tuple[str, ...]
    first_audio_ms: float | None
    total_ms: float
    audio_bytes: int
    session_ended: bool = False


class GeminiLiveBrain:
    """Manages an on-demand Gemini 4 Live WebSocket session with automatic idle disconnect & mission reset."""

    def __init__(
        self,
        api_key: str,
        autopilot: AutopilotController,
        live_model: str = DEFAULT_LIVE_MODEL,
        voice_name: str = DEFAULT_VOICE,
        idle_timeout_s: float = DEFAULT_IDLE_TIMEOUT_SECONDS,
        search_model: str = DEFAULT_CHAT_MODEL,
        on_status: Callable[[str], None] | None = None,
        flight_plan_store: FlightPlanStore | None = None,
        airport_db: AirportDatabase | None = None,
        notepad: FlightNotepad | None = None,
        screen_capturer: ScreenCapturer | None = None,
        approach_assistant: ApproachAssistant | None = None,
        flight_guard: FlightGuard | None = None,
        terrain_checker: RouteTerrainChecker | None = None,
    ):
        self.api_key = api_key
        self.autopilot = autopilot
        self.live_model = live_model
        self.voice_name = voice_name
        self.idle_timeout_s = max(5.0, idle_timeout_s)
        self.search_model = search_model
        self._on_status = on_status
        self.flight_plan_store = flight_plan_store or FlightPlanStore()
        self.airport_db = airport_db or AirportDatabase()
        self.notepad = notepad or FlightNotepad()
        self.screen_capturer = screen_capturer or ScreenCapturer()
        self.approach_assistant = approach_assistant
        self.flight_guard = flight_guard
        self.terrain_checker = terrain_checker or RouteTerrainChecker()

        self._ws: Any = None
        self._connect_lock: asyncio.Lock | None = None
        self._turn_lock: asyncio.Lock | None = None
        self._idle_handle: asyncio.TimerHandle | None = None
        self._pending_reset = False
        self._pending_reset_reason: str | None = None
        self._closed = False

        # Dedicated background asyncio event loop thread
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run_loop, name="jaime-live-loop", daemon=True)
        self._thread.start()
        self._submit(self._init_locks()).result(timeout=5.0)

    def _emit_status(self, msg: str) -> None:
        if self._on_status is not None:
            self._on_status(msg)

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()

    async def _init_locks(self) -> None:
        self._connect_lock = asyncio.Lock()
        self._turn_lock = asyncio.Lock()

    def _submit(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self._loop)

    @property
    def is_connected(self) -> bool:
        ws = self._ws
        if ws is None:
            return False
        state = getattr(ws, "state", None)
        if state is not None and getattr(state, "name", "") == "CLOSED":
            return False
        return True

    def prewarm(self) -> None:
        """Start connecting to Gemini 4 Live in the background as soon as PTT is pressed."""
        if self._closed:
            return
        self._submit(self._prewarm_async())

    async def _prewarm_async(self) -> None:
        self._cancel_idle_timer()
        try:
            await self._ensure_connected()
        except Exception as exc:
            self._emit_status(f"[WARN] Live 事前接続エラー: {exc}")

    def reset_session(self, reason: str | None = None) -> None:
        """Drop the active Live session so prior flight/mission conversation memory is completely forgotten."""
        if self._closed:
            return
        self._submit(self._reset_session_async(reason))

    async def _reset_session_async(self, reason: str | None) -> None:
        if self._turn_lock is not None and self._turn_lock.locked():
            self._pending_reset = True
            self._pending_reset_reason = reason
            return
        msg = f"[LIVE RESET] {reason} — 前回セッション記憶をクリアしました" if reason else None
        await self._disconnect_async(reason=msg)

    def close(self) -> None:
        """Close any active Live session and stop the background event loop."""
        if self._closed:
            return
        self._closed = True
        try:
            self._submit(self._disconnect_async(reason=None)).result(timeout=5.0)
        except Exception:
            pass
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=3.0)
        if not self._loop.is_closed():
            self._loop.close()

    def _cancel_idle_timer(self) -> None:
        if self._idle_handle is not None:
            self._idle_handle.cancel()
            self._idle_handle = None

    def _schedule_idle_timer(self) -> None:
        self._cancel_idle_timer()
        if self._closed or not self.is_connected:
            return
        timeout = self.idle_timeout_s
        self._idle_handle = self._loop.call_later(
            timeout,
            lambda: asyncio.create_task(self._on_idle_timeout(timeout)),
        )

    async def _on_idle_timeout(self, timeout_s: float) -> None:
        self._idle_handle = None
        if self._turn_lock is not None and self._turn_lock.locked():
            return
        await self._disconnect_async(
            reason=f"[LIVE OFF] 無操作 {timeout_s:.0f}秒タイムアウトによりセッション切断（待機コスト 0円）"
        )

    async def _disconnect_async(self, reason: str | None) -> None:
        self._cancel_idle_timer()
        self._pending_reset = False
        self._pending_reset_reason = None
        ws = self._ws
        self._ws = None
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass
            if reason:
                self._emit_status(reason)

    async def _ensure_connected(self) -> Any:
        assert self._connect_lock is not None
        async with self._connect_lock:
            if self.is_connected:
                return self._ws
            t0 = time.monotonic()
            url = LIVE_WS_ENDPOINT + "?key=" + urllib.parse.quote(self.api_key, safe="")
            ws = await websockets.connect(url, open_timeout=10, close_timeout=5, max_size=8 * 1024 * 1024)
            setup = {
                "setup": {
                    "model": f"models/{self.live_model}",
                    "generationConfig": {
                        "responseModalities": ["AUDIO"],
                        "speechConfig": {
                            "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": self.voice_name}}
                        },
                    },
                    "realtimeInputConfig": {
                        "automaticActivityDetection": {"disabled": True}
                    },
                    "inputAudioTranscription": {},
                    "outputAudioTranscription": {},
                    "systemInstruction": {
                        "parts": [{"text": JAIME_LIVE_SYSTEM_PROMPT}]
                    },
                    "tools": _build_live_tools(),
                }
            }
            await ws.send(json.dumps(setup))
            await asyncio.wait_for(ws.recv(), timeout=10.0)
            self._ws = ws
            dt_ms = (time.monotonic() - t0) * 1000.0
            self._emit_status(f"[LIVE ON ] {self.live_model} 接続完了 ({dt_ms:.0f} ms)")
            return ws

    def _build_context_text(
        self,
        snapshot: TelemetrySnapshot | None,
        flight_plan: FlightPlan | None,
    ) -> str:
        sections: list[str] = []
        sections.append(f"【機長メモ（{self.notepad.path.name}）】\n" + self.notepad.to_prompt_text())

        if flight_plan is not None:
            if flight_plan.is_destination_only:
                sections.append("【目的地（起動時指定）】\n" + flight_plan.to_prompt_text())
            else:
                sections.append("【フライトプラン】\n" + flight_plan.to_prompt_text())
        else:
            sections.append("【目的地】\n未指定（必要に応じて機長に確認するか、ライブGPS情報や機長メモを参照し、過去のフライト情報は推測しないでください）")

        if snapshot is not None:
            sections.append("【グラスコックピット（最新計器）】\n" + snapshot.to_glass_cockpit_text())
        else:
            sections.append("【グラスコックピット】MSFS 2024 未接続")

        if self.approach_assistant is not None:
            sections.append("【進入補助（仮想PAPI・高度コール）】\n" + self.approach_assistant.status_summary_ja())

        if self.flight_guard is not None:
            spec = PROFILE_SPECS.get(self.flight_guard.profile)
            if spec is not None and spec.context_note:
                sections.append(spec.context_note)

        return "\n\n".join(sections)

    def _inspect_screen_sync(
        self,
        question: str,
        *,
        save_to_note: bool = False,
        note_focus: str = "",
        snapshot: TelemetrySnapshot | None = None,
    ) -> tuple[str, str | None, str]:
        """Capture the current fullscreen monitor and analyze it via Gemini Vision."""
        shot = self.screen_capturer.capture_jpeg()
        shot_meta = f"{shot.width}x{shot.height} monitor={shot.monitor_index} ({len(shot.jpeg_bytes) // 1024}KB)"

        extra_context = ""
        if snapshot is not None and snapshot.connected:
            extra_context = (
                f"参考テレメトリー: 機体={snapshot.title}, 高度={snapshot.alt_msl_ft:.0f}ft, "
                f"方位={snapshot.hdg_mag_deg:.0f}°, 位置=({snapshot.lat_deg:.4f}, {snapshot.lon_deg:.4f})\n"
            )

        if save_to_note:
            focus_desc = note_focus.strip() or question.strip()
            prompt = (
                f"{extra_context}"
                f"依頼: {question}\n"
                f"メモ対象: {focus_desc}\n"
                "画面に映っている事実のみ読み取り、推測しない。マークダウン禁止。\n"
                "ANSWER: 機長への簡潔な1文報告\n"
                "NOTE: メモする要点（なければ NONE）"
            )
        else:
            prompt = (
                f"{extra_context}"
                f"質問: {question}\n"
                "画面に映っている事実のみに基づき、日本語1文で簡潔に答えてください。"
            )

        res = post_generate_content(
            self.api_key,
            self.search_model,
            {
                "contents": [
                    {
                        "role": "user",
                        "parts": [
                            {
                                "inlineData": {
                                    "mimeType": "image/jpeg",
                                    "data": base64.b64encode(shot.jpeg_bytes).decode("ascii"),
                                }
                            },
                            {"text": prompt},
                        ],
                    }
                ],
                "generationConfig": {"thinkingConfig": {"thinkingBudget": 0}, "temperature": 0.1},
            },
            timeout_s=20.0,
        )
        raw = extract_response_text(res, sep="\n")
        if save_to_note:
            answer, note = parse_screen_inspection_result(raw, expect_note=True)
            return clean_for_speech(answer), note, shot_meta
        return clean_for_speech(raw) or "画面から該当する情報を読み取れませんでした。", None, shot_meta

    def _run_grounded_search_sync(self, query: str, snapshot: TelemetrySnapshot | None) -> str:
        geo_hint = ""
        if snapshot is not None:
            geo_hint = (
                f"（現在位置: 緯度 {snapshot.lat_deg:.5f}, 経度 {snapshot.lon_deg:.5f}, "
                f"高度 {snapshot.alt_msl_ft:.0f} ft, 磁方位 {snapshot.hdg_mag_deg:.0f}度）"
            )
        res = post_generate_content(
            self.api_key,
            self.search_model,
            {
                "contents": [
                    {
                        "role": "user",
                        "parts": [
                            {
                                "text": (
                                    f"{query}\n{geo_hint}\n"
                                    "事実に基づき、日本語1文で簡潔に答えてください。"
                                )
                            }
                        ],
                    }
                ],
                "tools": [{"googleSearch": {}}],
                "generationConfig": {"thinkingConfig": {"thinkingBudget": 0}, "temperature": 0.2},
            },
            timeout_s=15.0,
        )
        return clean_for_speech(extract_response_text(res)) or "確かな情報が見つかりませんでした。"

    def _lookup_ils_via_web_sync(self, airport_icao: str, runway: str) -> tuple[float | None, int | None]:
        """Fallback lookup for runway ILS frequency & course via Google Search Grounding."""
        prompt = (
            f"Find the official ILS localizer frequency in MHz and final approach course in degrees "
            f"for airport {airport_icao} runway {runway}. "
            "Reply in a single line strictly in the format: FREQ=109.30 COURSE=120 "
            "(or FREQ=NONE if this runway has no ILS)."
        )
        res = post_generate_content(
            self.api_key,
            self.search_model,
            {
                "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                "tools": [{"googleSearch": {}}],
                "generationConfig": {"thinkingConfig": {"thinkingBudget": 0}, "temperature": 0.0},
            },
            timeout_s=15.0,
        )
        return parse_ils_search_result(extract_response_text(res, sep=" "))

    def _lookup_coords_via_web_sync(
        self,
        query: str,
        snapshot: TelemetrySnapshot | None,
    ) -> tuple[float, float] | None:
        """Fallback lookup for waypoint/airport coordinates via Google Search Grounding."""
        geo_hint = ""
        if snapshot is not None:
            geo_hint = f" (near aircraft position lat {snapshot.lat_deg:.3f}, lon {snapshot.lon_deg:.3f})"
        prompt = (
            f"Find the exact WGS84 latitude and longitude in decimal degrees for aviation waypoint or airport '{query}'{geo_hint}. "
            "Reply in a single line strictly in the format: LAT=24.2617 LON=55.6092 "
            "(or LAT=NONE if unknown)."
        )
        res = post_generate_content(
            self.api_key,
            self.search_model,
            {
                "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                "tools": [{"googleSearch": {}}],
                "generationConfig": {"thinkingConfig": {"thinkingBudget": 0}, "temperature": 0.0},
            },
            timeout_s=15.0,
        )
        return parse_latlon_search_result(extract_response_text(res, sep=" "))

    def _ap_unsupported_reason(self) -> str | None:
        if self.flight_guard is not None:
            spec = PROFILE_SPECS.get(self.flight_guard.profile)
            if spec is not None and not spec.ap_supported:
                return f"現在の{spec.label_ja}モードではオートパイロット非搭載です。"
        return None

    async def _handle_tool_call(
        self,
        fc: dict[str, Any],
        snapshot: TelemetrySnapshot | None,
        flight_plan: FlightPlan | None,
        action_logs: list[str],
    ) -> tuple[dict[str, Any], bool]:
        """Execute a single Live API tool call and return (response_payload, end_session_flag)."""
        name = str(fc.get("name") or "")
        args = fc.get("args") or {}

        if name in ("set_autopilot_actions", "set_ils_for_runway", "direct_to_waypoint"):
            ap_block = self._ap_unsupported_reason()
            if ap_block is not None:
                action_logs.append(f"[GUARD] AP非対応モードのため拒否: {name}")
                return _tool_reply("rejected", ap_block), False

        if name == "set_autopilot_actions":
            cmd, err_reason = validate_proposal(args, snapshot)
            if err_reason is not None or cmd is None:
                action_logs.append(f"[GUARD] 設定拒否: {err_reason}")
                return _tool_reply("rejected", str(err_reason)), False

            exec_result = await asyncio.to_thread(self.autopilot.execute, cmd)
            if exec_result.ok:
                action_logs.append(f"[EXEC OK] {cmd.summary_ja()}")
                return _tool_reply("executed_ok", exec_result.summary_ja, summary=exec_result.summary_ja), False
            action_logs.append(f"[EXEC WARN] {exec_result.summary_ja}")
            return _tool_reply("executed_with_warning", exec_result.summary_ja, summary=exec_result.summary_ja), False

        if name == "set_lights_and_cabin_signs":
            cmd, err_reason = validate_overhead_switches(args)
            if err_reason is not None or cmd is None:
                return _tool_reply("rejected", str(err_reason)), False
            exec_result = await asyncio.to_thread(self.autopilot.execute_overhead_switches, cmd)
            if exec_result.ok:
                action_logs.append(f"[OVERHEAD OK] {cmd.summary_ja()}")
                return _tool_reply("executed_ok", exec_result.summary_ja, summary=exec_result.summary_ja), False
            action_logs.append(f"[OVERHEAD WARN] {exec_result.summary_ja}")
            return _tool_reply("executed_with_warning", exec_result.summary_ja, summary=exec_result.summary_ja), False

        if name == "set_ils_for_runway":
            airport = str(args.get("airport_icao") or "").strip().upper()
            if not airport and flight_plan is not None and flight_plan.destination_id:
                airport = flight_plan.destination_id.upper()
            if not airport and snapshot is not None and snapshot.gps_approach_airport_id:
                airport = snapshot.gps_approach_airport_id.upper()

            runway = normalize_runway_code(str(args.get("runway") or ""))
            if not runway and flight_plan is not None:
                runway = normalize_runway_code(flight_plan.effective_arrival_runway())
            if not runway and snapshot is not None and snapshot.gps_approach_id:
                runway = normalize_runway_code(snapshot.gps_approach_id)

            set_course = bool(args.get("set_course", True))
            approach_mode = args.get("approach_mode")
            target_latlon = (
                flight_plan.destination_latlon
                if (flight_plan is not None and (not airport or airport == flight_plan.destination_id.upper()))
                else None
            )
            if target_latlon is None and airport:
                target_latlon = await asyncio.to_thread(self.airport_db.lookup_latlon, airport)

            freq_mhz: float | None = None
            course_deg: int | None = None
            source_tag = ""

            # 1. Try MSFS 2024 live SimConnect facility cache first (matches EFB database)
            fac = await asyncio.to_thread(
                self.autopilot.monitor.lookup_nearby_ils,
                airport or None,
                runway,
                target_latlon,
            )
            if fac is not None:
                freq_mhz = fac.freq_mhz
                course_deg = int(round(fac.localizer_deg)) % 360
                source_tag = f"SimConnect({fac.ident or 'LOC'})"

            # 2. Fallback to Google Search Grounding if destination is outside local SimConnect bubble
            if freq_mhz is None and airport and runway:
                try:
                    freq_mhz, course_deg = await asyncio.to_thread(self._lookup_ils_via_web_sync, airport, runway)
                    if freq_mhz is not None:
                        source_tag = "WebSearch"
                except Exception as exc:
                    action_logs.append(f"[ILS LOOKUP WARN] Web検索失敗: {exc}")

            if freq_mhz is None:
                target_desc = " ".join(p for p in (airport, f"RWY {runway}" if runway else "") if p) or "到着滑走路"
                action_logs.append(f"[ILS NOT FOUND] {target_desc}")
                return _tool_reply("not_found", f"{target_desc}のILS周波数が見つかりませんでした。周波数を教えてください。", target=target_desc), False

            raw_cmd: dict[str, Any] = {
                "nav1_freq_mhz": freq_mhz,
                "nav1_label": f"RWY {runway} ILS" if runway else "ILS",
            }
            if set_course and course_deg is not None:
                raw_cmd["nav1_course_deg"] = course_deg
            if approach_mode is not None:
                raw_cmd["approach_mode"] = bool(approach_mode)

            cmd, err_reason = validate_proposal(raw_cmd, snapshot)
            if err_reason is not None or cmd is None:
                action_logs.append(f"[GUARD] ILS設定拒否: {err_reason}")
                return _tool_reply("rejected", str(err_reason)), False

            exec_result = await asyncio.to_thread(self.autopilot.execute, cmd)
            if exec_result.ok:
                action_logs.append(f"[EXEC OK] {cmd.summary_ja()} [{source_tag}]")
                return _tool_reply("executed_ok", exec_result.summary_ja, source=source_tag, summary=exec_result.summary_ja), False
            action_logs.append(f"[EXEC WARN] {exec_result.summary_ja}")
            return _tool_reply("executed_with_warning", exec_result.summary_ja, summary=exec_result.summary_ja), False

        if name == "direct_to_waypoint":
            target_arg = str(args.get("target") or "").strip()

            def _web_lookup(q: str) -> tuple[float, float] | None:
                try:
                    return self._lookup_coords_via_web_sync(q, snapshot)
                except Exception:
                    return None

            resolution, err_reason = await asyncio.to_thread(
                resolve_direct_to_target,
                target_arg,
                snapshot,
                flight_plan,
                self.autopilot.monitor.lookup_facility_latlon,
                _web_lookup,
                self.airport_db.lookup_latlon,
            )
            if err_reason is not None or resolution is None:
                action_logs.append(f"[DIRECT NOT FOUND] target={target_arg!r}: {err_reason}")
                return _tool_reply("not_found", str(err_reason)), False

            cmd = AutopilotProposal(heading_deg=resolution.bearing_mag_deg, heading_mode=True)
            exec_result = await asyncio.to_thread(self.autopilot.execute, cmd)
            if exec_result.ok:
                confirm_ja = resolution.format_confirmation_ja()
                action_logs.append(
                    f"[DIRECT OK] {resolution.label} -> HDG {resolution.bearing_mag_deg:03d}° "
                    f"({resolution.distance_nm:.1f} NM) [{resolution.source}]"
                )
                return _tool_reply("executed_ok", confirm_ja, source=resolution.source, summary=confirm_ja), False
            action_logs.append(f"[EXEC WARN] {exec_result.summary_ja}")
            return _tool_reply("executed_with_warning", exec_result.summary_ja, summary=exec_result.summary_ja), False

        if name == "get_route_max_elevation":
            try:
                corridor_nm = float(args.get("corridor_nm", DEFAULT_CORRIDOR_NM))
            except (TypeError, ValueError):
                corridor_nm = DEFAULT_CORRIDOR_NM
            from_current = bool(args.get("from_current", False))
            dest_raw = str(args.get("destination") or "").strip()
            destination_info: tuple[str, float, float] | None = None
            if dest_raw:
                rec = await asyncio.to_thread(self.airport_db.lookup, dest_raw.upper())
                if rec is None:
                    matches = await asyncio.to_thread(self.airport_db.search_by_name, dest_raw, 1)
                    if matches:
                        rec = matches[0]
                if rec is not None:
                    destination_info = (rec.icao_code or rec.ident, rec.lat_deg, rec.lon_deg)
            points, scope_label = build_route_points(
                flight_plan=flight_plan,
                snapshot=snapshot,
                from_current=from_current,
                destination=destination_info,
            )
            if not points:
                action_logs.append("[HYOKO EMPTY] 目的地および有効なGPS座標がありません")
                return (
                    _tool_reply(
                        "not_found",
                        "目的地や有効なルート座標が未設定のため、一番高い地点の標高を調べられません。",
                    ),
                    False,
                )
            try:
                result, cache_hit = await asyncio.to_thread(
                    self.terrain_checker.query_points,
                    points,
                    corridor_nm,
                )
            except Exception as exc:
                action_logs.append(f"[HYOKO ERR] {exc}")
                return (
                    _tool_reply(
                        "error",
                        f"地形標高の取得に失敗しました。{exc}",
                    ),
                    False,
                )
            reply = format_terrain_reply_ja(result, scope_label=scope_label, flight_plan=flight_plan)
            cache_tag = "CACHE" if cache_hit else f"{result.get('tile_count', 0)} tiles"
            action_logs.append(
                f"[HYOKO OK] max={result['max_elevation_ft']:,} ft ({result.get('max_elevation_m')} m) "
                f"seg={result.get('segment', {}).get('from')}->{result.get('segment', {}).get('to')} [{cache_tag}]"
            )
            return _tool_reply("ok", reply, terrain=result, cache_hit=cache_hit), False

        if name == "locate_target":
            query_raw = str(args.get("target") or "").strip()
            q_upper = query_raw.upper()
            wp_next_aliases = {"NEXT", "NEXT_WP", "WAYPOINT", "WP", "次", "次のウェイポイント", "次WP"}

            lat_deg: float | None = None
            lon_deg: float | None = None
            elev_ft: float | None = None
            apt_name = query_raw or "空港"
            icao = q_upper
            source_tag = ""

            # 1. Explicit next-waypoint request -> resolve via Live GPS / .PLN / SimConnect
            if q_upper in wp_next_aliases and snapshot is not None:
                wp_res, _wp_err = await asyncio.to_thread(
                    resolve_direct_to_target,
                    "next",
                    snapshot,
                    flight_plan,
                    self.autopilot.monitor.lookup_facility_latlon,
                    None,
                    self.airport_db.lookup_latlon,
                )
                if wp_res is not None:
                    lat_deg, lon_deg = wp_res.lat_deg, wp_res.lon_deg
                    icao = wp_res.label
                    apt_name = wp_res.label
                    source_tag = wp_res.source

            # 2. Airport / explicit waypoint lookup
            if lat_deg is None or lon_deg is None:
                if not icao and self.approach_assistant is not None and self.approach_assistant.target is not None:
                    icao = self.approach_assistant.target.airport_icao
                if not icao and flight_plan is not None and flight_plan.destination_id:
                    icao = flight_plan.destination_id.upper()
                if not icao and snapshot is not None and snapshot.gps_approach_airport_id:
                    icao = snapshot.gps_approach_airport_id.upper()

                rec = await asyncio.to_thread(self.airport_db.lookup, icao) if icao else None
                if rec is None and query_raw:
                    # Check Live GPS / .PLN waypoints / SimConnect Waypoint/VOR/NDB before fuzzy airport name search
                    if snapshot is not None:
                        wp_res, _wp_err = await asyncio.to_thread(
                            resolve_direct_to_target,
                            query_raw,
                            snapshot,
                            flight_plan,
                            self.autopilot.monitor.lookup_facility_latlon,
                            None,
                            self.airport_db.lookup_latlon,
                        )
                        if wp_res is not None:
                            lat_deg, lon_deg = wp_res.lat_deg, wp_res.lon_deg
                            icao = wp_res.label
                            apt_name = wp_res.label
                            source_tag = wp_res.source
                    if lat_deg is None:
                        matches = await asyncio.to_thread(self.airport_db.search_by_name, query_raw, 1)
                        if matches:
                            rec = matches[0]
                if (
                    rec is None
                    and lat_deg is None
                    and not query_raw
                    and snapshot is not None
                    and (abs(snapshot.lat_deg) > 0.01 or abs(snapshot.lon_deg) > 0.01)
                ):
                    nearest = await asyncio.to_thread(self.airport_db.find_nearest, snapshot.lat_deg, snapshot.lon_deg)
                    if nearest is not None:
                        rec = nearest[0]

                if rec is not None:
                    lat_deg, lon_deg = rec.lat_deg, rec.lon_deg
                    elev_ft = rec.elevation_ft
                    apt_name = rec.name
                    icao = rec.icao_code or rec.ident
                    source_tag = "OurAirports"
                elif lat_deg is None and icao:
                    sc_ll = await asyncio.to_thread(self.autopilot.monitor.lookup_facility_latlon, icao)
                    if sc_ll is not None:
                        lat_deg, lon_deg = sc_ll
                        source_tag = "SimConnect"

            if lat_deg is None or lon_deg is None:
                action_logs.append(f"[AIRPORT NOT FOUND] {query_raw or icao}")
                return _tool_reply("not_found", f"{query_raw or '指定地点'}が見つかりません。4桁ICAOコードを教えてください。", icao_code=icao), False

            extra_fields: dict[str, Any] = {
                "source": source_tag,
                "icao_code": icao,
                "name": apt_name,
                "latitude_deg": round(lat_deg, 5),
                "longitude_deg": round(lon_deg, 5),
            }
            if elev_ft is not None:
                extra_fields["elevation_ft"] = round(elev_ft)

            extra_log = ""
            if snapshot is not None and (abs(snapshot.lat_deg) > 0.01 or abs(snapshot.lon_deg) > 0.01):
                dist_nm = haversine_nm(snapshot.lat_deg, snapshot.lon_deg, lat_deg, lon_deg)
                true_brg = initial_bearing_deg(snapshot.lat_deg, snapshot.lon_deg, lat_deg, lon_deg)
                mag_brg = int(round(snapshot.true_to_magnetic(true_brg))) % 360
                rel_brg = relative_bearing_to_target_deg(snapshot, lat_deg, lon_deg)
                clock_ja, sector_36 = format_clock_direction_ja(rel_brg)
                extra_fields["distance_nm"] = round(dist_nm, 1)
                extra_fields["bearing_mag_deg"] = mag_brg
                extra_fields["relative_bearing_deg"] = int(round(rel_brg)) % 360
                extra_fields["clock_sector_36"] = sector_36
                extra_fields["clock_direction_ja"] = clock_ja
                extra_log = f" / {clock_ja} (36方位:{sector_36}/36, 磁方位{mag_brg:03d}°) 距離{dist_nm:.1f}NM"
                reply_text = f"{icao}は{clock_ja}、距離{dist_nm:.1f}マイルです。"
            else:
                elev_str = f"、標高{elev_ft:.0f}フィート" if elev_ft is not None else ""
                reply_text = f"{icao}は緯度{lat_deg:.4f}、経度{lon_deg:.4f}{elev_str}です。"

            action_logs.append(
                f"[AIRPORT OK] {icao} ({apt_name}) {lat_deg:.5f}, {lon_deg:.5f}{extra_log} [{source_tag}]"
            )
            return _tool_reply("ok", reply_text, **extra_fields), False

        if name == "inspect_screen":
            question = str(args.get("question") or "").strip() or "画面の要点を読み取ってください。"
            save_to_note = bool(args.get("save_to_note", False))
            note_focus = str(args.get("note_focus") or "").strip()
            try:
                answer, extracted_note, shot_meta = await asyncio.to_thread(
                    self._inspect_screen_sync,
                    question,
                    save_to_note=save_to_note,
                    note_focus=note_focus,
                    snapshot=snapshot,
                )
            except Exception as exc:
                action_logs.append(f"[SCREEN ERR] {exc}")
                return _tool_reply("error", "画面の読み取りに失敗しました。", reason=str(exc)), False

            if save_to_note and extracted_note:
                await asyncio.to_thread(self.notepad.add_entry, extracted_note)
                action_logs.append(f"[SCREEN+MEMO] ({shot_meta}) -> {extracted_note}")
                return _tool_reply("ok", answer, screen_answer=answer, saved_note=extracted_note, memo_file=self.notepad.path.name), False

            action_logs.append(f"[SCREEN OK] ({shot_meta}) q={question!r}")
            if save_to_note:
                return _tool_reply("ok", "画面からメモ項目を確認できませんでした。", screen_answer=answer, saved_note=None), False
            return _tool_reply("ok", answer, screen_answer=answer), False

        if name == "add_note":
            content = str(args.get("content") or "").strip()
            replace = bool(args.get("replace", False))
            if not content:
                return _tool_reply("invalid", "メモする内容を教えてください。"), False
            await asyncio.to_thread(self.notepad.add_entry, content, replace=replace)
            action_logs.append(f"[MEMO {'REPLACE' if replace else 'ADD'}] {content}")
            return _tool_reply("ok", f"{content}、メモしました。", saved_note=content, memo_file=self.notepad.path.name), False

        if name == "clear_notes":
            removed = await asyncio.to_thread(self.notepad.clear)
            self._pending_reset = True
            self._pending_reset_reason = "メモ全消去"
            action_logs.append(f"[MEMO CLEAR] {self.notepad.path.name} ({removed}行を消去 / 会話記憶リセット予定)")
            return _tool_reply("ok", "メモをすべて消去しました。", removed_lines=removed, memo_file=self.notepad.path.name), False

        if name == "start_approach_assist":
            if self.approach_assistant is None:
                return _tool_reply("unavailable", "進入補助は利用できません。"), False
            apt_arg = str(args.get("airport_icao") or "").strip()
            rwy_arg = str(args.get("runway") or "").strip()
            fallback_ll: tuple[float, float] | None = None
            if apt_arg:
                fallback_ll = await asyncio.to_thread(self.autopilot.monitor.lookup_facility_latlon, apt_arg)
            target, err = await asyncio.to_thread(
                self.approach_assistant.start,
                apt_arg or None,
                rwy_arg or None,
                snapshot=snapshot,
                flight_plan=flight_plan,
                fallback_latlon=fallback_ll,
            )
            if err is not None or target is None:
                action_logs.append(f"[APPROACH ERR] {err}")
                return _tool_reply("error", str(err), reason=err), False
            action_logs.append(f"[APPROACH START] {target.summary_ja()}")
            if target.is_complete:
                reply = f"{target.airport_icao}、滑走路{target.runway_ident}、標高{target.elevation_ft:.0f}フィート、進入補助開始。"
            else:
                reply = f"マイナー飛行場のため推定値で{target.airport_icao}、滑走路{target.runway_ident}の進入補助を開始します。"
            return (
                _tool_reply(
                    "started",
                    reply,
                    airport_icao=target.airport_icao,
                    runway=target.runway_ident,
                    elevation_ft=round(target.elevation_ft),
                    is_complete=target.is_complete,
                    incomplete_reason=target.incomplete_reason,
                ),
                False,
            )

        if name == "stop_approach_assist":
            if self.approach_assistant is None:
                return _tool_reply("stopped", "進入補助はすでに停止しています。"), False
            was_active = await asyncio.to_thread(self.approach_assistant.stop, "機長指示により停止")
            action_logs.append(f"[APPROACH STOP] active={was_active}")
            reply = "進入補助を停止しました。" if was_active else "進入補助はすでに停止しています。"
            return _tool_reply("stopped", reply, was_active=was_active), False

        if name == "set_flight_guard":
            enabled = bool(args.get("enabled", True))
            if self.flight_guard is None:
                return _tool_reply("unavailable", "フライト監視は利用できません。"), False
            state = await asyncio.to_thread(self.flight_guard.set_enabled, enabled)
            action_logs.append(f"[FLIGHT GUARD] enabled={state}")
            reply = "フライト監視を再開しました。" if state else "フライト監視を停止しました。"
            return _tool_reply("ok", reply, enabled=state), False

        if name == "web_search":
            query = str(args.get("query") or "").strip()
            action_logs.append(f"[SEARCH] query={query!r}")
            try:
                answer = await asyncio.to_thread(self._run_grounded_search_sync, query, snapshot)
            except Exception as exc:
                answer = f"検索に失敗しました: {exc}"
            return _tool_reply("ok", answer, answer=answer), False

        if name == "end_session":
            action_logs.append("[LIVE OFF] 機長指示によりセッション終了")
            return _tool_reply("ending", "了解です、機長。スタンバイに戻ります。"), True

        return _tool_reply("unknown_tool", "未対応の操作です。"), False

    def handle_user_parts(
        self,
        user_parts: list[dict[str, Any]],
        snapshot: TelemetrySnapshot | None,
        flight_plan: FlightPlan | None,
        on_audio_chunk: Callable[[bytes], None] | None = None,
    ) -> LiveTurnResult:
        """Send one Captain turn (16kHz WAV or text parts) over Gemini 4 Live and stream audio back."""
        return self._submit(
            self._handle_turn_async(
                user_parts=user_parts,
                snapshot=snapshot,
                flight_plan=flight_plan,
                on_audio_chunk=on_audio_chunk,
            )
        ).result(timeout=45.0)

    def handle_audio(
        self,
        wav_bytes: bytes,
        snapshot: TelemetrySnapshot | None,
        flight_plan: FlightPlan | None,
        on_audio_chunk: Callable[[bytes], None] | None = None,
    ) -> LiveTurnResult:
        user_parts = [
            {
                "inlineData": {
                    "mimeType": "audio/wav",
                    "data": base64.b64encode(wav_bytes).decode("ascii"),
                }
            }
        ]
        return self.handle_user_parts(
            user_parts=user_parts,
            snapshot=snapshot,
            flight_plan=flight_plan,
            on_audio_chunk=on_audio_chunk,
        )

    async def _handle_turn_async(
        self,
        user_parts: list[dict[str, Any]],
        snapshot: TelemetrySnapshot | None,
        flight_plan: FlightPlan | None,
        on_audio_chunk: Callable[[bytes], None] | None,
    ) -> LiveTurnResult:
        assert self._turn_lock is not None
        async with self._turn_lock:
            self._cancel_idle_timer()
            if self._pending_reset:
                reset_lbl = self._pending_reset_reason or "セッション切替"
                await self._disconnect_async(reason=f"[LIVE RESET] {reset_lbl}によりセッション記憶をクリアしました")
            t0 = time.monotonic()

            context_text = self._build_context_text(snapshot, flight_plan)
            payload = {
                "clientContent": {
                    "turns": [
                        {
                            "role": "user",
                            "parts": [{"text": context_text + "\n\n以下が機長からの発話です："}] + user_parts,
                        }
                    ],
                    "turnComplete": True,
                }
            }

            # Retry once seamlessly if an idle WebSocket was closed by the server right before send
            for attempt in range(2):
                ws = await self._ensure_connected()
                try:
                    await ws.send(json.dumps(payload))
                    result = await self._receive_turn_response(
                        ws=ws,
                        t0=t0,
                        snapshot=snapshot,
                        flight_plan=flight_plan,
                        on_audio_chunk=on_audio_chunk,
                    )
                    if result.session_ended:
                        await self._disconnect_async(reason="[LIVE OFF] スタンバイへ復帰（待機コスト 0円）")
                    elif self._pending_reset:
                        reset_lbl = self._pending_reset_reason or "セッション切替"
                        await self._disconnect_async(reason=f"[LIVE RESET] {reset_lbl}によりセッション記憶をクリアしました")
                    else:
                        self._schedule_idle_timer()
                    return result
                except ConnectionClosed:
                    await self._disconnect_async(reason=None)
                    if attempt == 1:
                        raise
                except Exception:
                    # Drop potentially desynced WebSocket silently so next PTT reconnects fresh
                    await self._disconnect_async(reason=None)
                    raise

            raise RuntimeError("Live API ターン送受信に失敗しました。")

    async def _receive_turn_response(
        self,
        ws: Any,
        t0: float,
        snapshot: TelemetrySnapshot | None,
        flight_plan: FlightPlan | None,
        on_audio_chunk: Callable[[bytes], None] | None,
    ) -> LiveTurnResult:
        first_audio_ms: float | None = None
        audio_bytes = 0
        audio_bytes_since_tool = 0
        transcript_chunks: list[str] = []
        action_logs: list[str] = []
        awaiting_tool_followup = False
        end_session_requested = False

        while True:
            raw_msg = await asyncio.wait_for(ws.recv(), timeout=20.0)
            msg = json.loads(raw_msg)

            if "toolCall" in msg:
                fcs = msg["toolCall"].get("functionCalls") or []
                responses = []
                for fc in fcs:
                    resp_body, should_end = await self._handle_tool_call(
                        fc, snapshot, flight_plan, action_logs
                    )
                    if should_end:
                        end_session_requested = True
                    responses.append(
                        {
                            "id": fc["id"],
                            "name": fc["name"],
                            "response": resp_body,
                        }
                    )
                await ws.send(json.dumps({"toolResponse": {"functionResponses": responses}}))
                awaiting_tool_followup = True
                audio_bytes_since_tool = 0
                continue

            sc = msg.get("serverContent") or {}
            out_tr = sc.get("outputTranscription")
            if out_tr and out_tr.get("text"):
                transcript_chunks.append(out_tr["text"])

            mt = sc.get("modelTurn") or {}
            for part in mt.get("parts", []):
                inl = part.get("inlineData")
                if inl and "audio" in inl.get("mimeType", ""):
                    chunk = base64.b64decode(inl["data"])
                    if first_audio_ms is None:
                        first_audio_ms = (time.monotonic() - t0) * 1000.0
                    audio_bytes += len(chunk)
                    audio_bytes_since_tool += len(chunk)
                    if on_audio_chunk is not None:
                        # Write to RawOutputStream in worker thread so event loop stays responsive
                        await asyncio.to_thread(on_audio_chunk, chunk)

            if sc.get("turnComplete"):
                if awaiting_tool_followup and audio_bytes_since_tool == 0:
                    # Intermediate turnComplete immediately following toolCall; wait for spoken follow-up
                    awaiting_tool_followup = False
                    continue
                break

        return LiveTurnResult(
            transcript=clean_for_speech("".join(transcript_chunks)),
            action_logs=tuple(action_logs),
            first_audio_ms=first_audio_ms,
            total_ms=(time.monotonic() - t0) * 1000.0,
            audio_bytes=audio_bytes,
            session_ended=end_session_requested,
        )
