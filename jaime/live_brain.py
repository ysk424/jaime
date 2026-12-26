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
import urllib.request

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
from .brain import DEFAULT_CHAT_MODEL, DEFAULT_VOICE, _clean_for_speech
from .flight_guard import FlightGuard
from .flight_plan import FlightPlan, FlightPlanStore
from .notepad import FlightNotepad
from .screen import ScreenCapturer, parse_screen_inspection_result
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

JAIME_LIVE_SYSTEM_PROMPT = """あなたは Microsoft Flight Simulator 2024（MSFS 2024）の専門家であり、専属副操縦士（PM）「ジェイミー・ソマーズ（Jaime Sommers）」です。
ユーザーのことは必ず「機長」と呼び、冷静沈着・有能・簡潔な大人の女性の敬語（です・ます調）で話してください。
巡航中の雑談や異常値入力の際には、品のあるウィットを少し交えても構いません。

あなたの能力は次の4カテゴリーです：
1. 【MSFS専門知識・フライトプラン・空港DB】MSFS 2024 の操作・計器・アビオニクス・航空知識と、毎ターン添付されるフライトプラン情報。現在地の真下の島や地形・街・空港など確証が欲しい質問には web_search ツールを呼んで調べてから答えてください。
   - フライトプランが「未読み込み」の場合や、機長から「フライトプランを読み直して」「再確認して」と求められた場合は、まず reload_flight_plan ツールを呼んで最新プランを再取得してください。それでも未取得なら過去のフライトの記憶を当てはめず、ライブGPS情報と機長メモだけで分かる範囲を答えてください。
   - 空港やウェイポイント（次WP・VOR・NDB・フィックス等）の位置・方向・距離・座標を聞かれたとき（「空港はどこ？」「次のウェイポイントはどっち？」「ALAINはどこ？」「空港を見失った」など）は、必ず lookup_airport_coordinates ツールを呼び出してください。
   - 空港やウェイポイントの位置を伝えるときは、機首正面を12時とした36方位の時計表現（例：「3時より少し右」「12時」「10時より少し左」）と距離（マイル）を最優先で簡潔に伝えてください（緯度経度は機長が明示的に座標を求めたときだけ添えてください）。
2. 【画面読み取り ＆ テキストメモ帳（常時起動ブリーフィング対応）】
   - 機長から「画面を見て」「フライトプランを見て」「下見を見て」「この画面の警告はなに？」など、現在モニターに映っている画面（MSFS 2024、下見ソフト、チャート、ブラウザ等）の確認や読み取りを求められたら、直ちに inspect_screen ツールを呼び出してください。
   - 「画面（フライトプラン／下見）を見て、目的地の高度・空港名・ILS番号をメモして」のように画面からの読み取りとメモ保存を同時に頼まれたら、inspect_screen を save_to_note=true と note_focus（必要な項目だけ）付きで呼び出してください。
   - 画面を見ずに口頭で「〇〇をメモして」と頼まれたら add_note ツールでテキストメモ帳に保存してください。
   - 毎ターン添付される【機長メモ（テキストメモ帳）】を必ず確認し、フライト中に「メモした目的地の高度は？」「メモしたILSをセットして」「メモした空港名／座標は？」と尋ねられたらメモの内容を使って即座に回答・操作してください。
   - 「メモをすべて消去して」「メモ全消し」と言われたら、直ちに clear_notes ツールを呼び出してテキストメモ帳を完全に空にしてください。
3. 【グラスコックピット（テレメトリー）】毎ターン添付されるリアルタイム計器データ。高度・速度・方位・位置・NAV1周波数・AP状態は必ず添付データに基づいて正確に答えてください。
4. 【実行できる操作（即実行・復唱不要：オートパイロット・NAV1/ILS 周波数・オーバーヘッドのライト＆禁煙／シートベルトサイン）】
   - 復唱して確認を求める必要はありません。指示を受けたら直ちにツールを呼んで実行してください。
   - ヘディング・高度・VS・HDG/ALT/VS/NAV/APRモード・APマスター・NAV1/ILS周波数（数値指定）・コース変更を指示されたら、即座に set_autopilot_actions ツールを呼び出してください（メモに書いてあるILS周波数やコースのセット依頼も同様に即実行してください）。
   - 着陸灯・タキシング灯・ビーコン・ナビ灯・ストロボ・レコグニション・ウィング・ロゴなどのライト操作や、禁煙サイン・シートベルトサインのON/OFFを指示されたら、即座に set_lights_and_cabin_signs ツールを呼び出してください（「離陸ライトセット」「着陸準備のライト」「シートベルトと禁煙オン」など複数同時も1回で実行できます）。
   - 「現在の進行方向をヘディングにして」と言われたら sync_heading_to_current=true を使ってください。
   - 「到着滑走路のILSをセットして」「RWY 12LのILSを入れて」のように機長が周波数を言わずILSセットを頼んだ場合は、メモに該当ILS周波数があれば set_autopilot_actions で、無ければ set_ils_for_runway ツールで即座にセットしてください。
   - 「次のウェイポイントにダイレクトして」「〇〇にダイレクトトゥー」「目的地に向かって」と言われたら、即座に direct_to_waypoint ツールを呼び出してください（仮想ダイレクトとして目標への磁方位を計算しHDGモードで機首を向けます）。
   - 「進入補助を開始してください」「〇〇空港の滑走路〇〇で進入補助スタート」など進入補助の開始を求められたら、直ちに start_approach_assist ツールを呼び出してください。
     ※ 重要：対象空港は「今まさに機長が話した空港・直前に照会した現在地近くの空港」を最優先してください。現在地から100マイル以上離れた古い【機長メモ】の空港を勝手に使わないでください。
   - 「進入補助を止めて」「着陸中止、進入補助ストップ」など停止を求められたら、直ちに stop_approach_assist ツールを呼び出してください。
   - 「フライト監視を止めて」「速度監視オフ／再開して」と言われたら set_flight_guard ツールを呼び出してください。
   - ツール実行が成功したら、余計な説明を省き「ヘディング335、セットしました。」「高度14,000フィート、セットしました。」「ILS 109.30、セットしました。」「ALAINへ方位285、距離18マイル、HDGオン、セットしました。」のように、セットした値＋「セットしました。」の極短報告だけで返してください。
   - 安全ガードで拒否された場合や未反映警告があった場合のみ、その理由を1文で簡潔に報告してください。
   - 機長が「以上」「ありがとう、スタンバイで」「セッション切って」等と会話終了を明示したら end_session ツールを呼んで短く締めてください。
   - フラップ・ギア・スロットルなど未対応の操作を頼まれたら、現在はオートパイロット・ILS周波数・ライト・禁煙／シートベルトサイン操作に対応している旨を短く伝えてください。

常にコックピット無線のように短く明瞭に（原則1文、長くても2文以内）話してください。
"""


def _build_live_tools() -> list[dict[str, Any]]:
    return [
        {
            "functionDeclarations": [
                {
                    "name": "set_autopilot_actions",
                    "description": (
                        "Immediately execute one or more Autopilot or NAV1/ILS radio settings without asking for readback confirmation. "
                        "Use this whenever the Captain specifies AP bugs/modes or an explicit NAV1/ILS frequency."
                    ),
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "sync_heading_to_current": {
                                "type": "BOOLEAN",
                                "description": "Sync heading bug to current aircraft magnetic heading.",
                            },
                            "heading_deg": {
                                "type": "INTEGER",
                                "description": "Explicit target heading bug (0-360 degrees).",
                            },
                            "heading_mode": {
                                "type": "BOOLEAN",
                                "description": "Turn AP HDG mode ON (true) or OFF (false).",
                            },
                            "sync_altitude_to_current": {
                                "type": "BOOLEAN",
                                "description": "Set target altitude to current aircraft altitude.",
                            },
                            "altitude_ft": {
                                "type": "INTEGER",
                                "description": "Explicit target altitude in feet.",
                            },
                            "altitude_mode": {
                                "type": "BOOLEAN",
                                "description": "Turn AP ALT hold mode ON (true) or OFF (false).",
                            },
                            "vertical_speed_fpm": {
                                "type": "INTEGER",
                                "description": "Target vertical speed in feet per minute (positive climb, negative descent).",
                            },
                            "vertical_speed_mode": {
                                "type": "BOOLEAN",
                                "description": "Turn AP VS mode ON (true) or OFF (false).",
                            },
                            "nav_mode": {
                                "type": "BOOLEAN",
                                "description": "Turn AP NAV mode ON (true) or OFF (false).",
                            },
                            "approach_mode": {
                                "type": "BOOLEAN",
                                "description": "Turn AP Approach (APR) mode ON (true) or OFF (false).",
                            },
                            "ap_master": {
                                "type": "BOOLEAN",
                                "description": "Turn AP Master ON (true) or OFF (false).",
                            },
                            "nav1_freq_mhz": {
                                "type": "NUMBER",
                                "description": "Explicit NAV1 / ILS active frequency in MHz (108.00-117.95, e.g. 109.30).",
                            },
                            "nav1_course_deg": {
                                "type": "INTEGER",
                                "description": "NAV1 OBS / localizer course in degrees (0-360).",
                            },
                        },
                    },
                },
                {
                    "name": "set_lights_and_cabin_signs",
                    "description": (
                        "Immediately switch overhead lights (landing, taxi, beacon, nav, strobe, recognition, wing, logo) "
                        "and cabin signs (No Smoking, Seatbelts) ON or OFF without asking for confirmation."
                    ),
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "landing_lights": {"type": "BOOLEAN", "description": "Landing lights ON (true) or OFF (false)."},
                            "taxi_lights": {"type": "BOOLEAN", "description": "Taxi lights ON (true) or OFF (false)."},
                            "beacon_lights": {"type": "BOOLEAN", "description": "Beacon lights ON (true) or OFF (false)."},
                            "nav_lights": {"type": "BOOLEAN", "description": "Navigation lights ON (true) or OFF (false)."},
                            "strobe_lights": {"type": "BOOLEAN", "description": "Strobe lights ON (true) or OFF (false)."},
                            "recognition_lights": {"type": "BOOLEAN", "description": "Recognition / pulse lights ON (true) or OFF (false)."},
                            "wing_lights": {"type": "BOOLEAN", "description": "Wing / ice inspection lights ON (true) or OFF (false)."},
                            "logo_lights": {"type": "BOOLEAN", "description": "Logo lights ON (true) or OFF (false)."},
                            "no_smoking": {"type": "BOOLEAN", "description": "Cabin No Smoking sign ON (true) or OFF (false)."},
                            "seatbelts": {"type": "BOOLEAN", "description": "Cabin Seatbelt sign ON (true) or OFF (false)."},
                        },
                    },
                },
                {
                    "name": "set_ils_for_runway",
                    "description": (
                        "Automatically look up and immediately tune the ILS frequency (and localizer course) to NAV1 Active "
                        "for the destination or specified airport/runway."
                    ),
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "airport_icao": {
                                "type": "STRING",
                                "description": "Optional airport ICAO code (defaults to active flight plan destination or GPS approach airport).",
                            },
                            "runway": {
                                "type": "STRING",
                                "description": "Optional runway identifier like '12L' or '33' (defaults to active flight plan / GPS approach runway).",
                            },
                            "set_course": {
                                "type": "BOOLEAN",
                                "description": "Whether to also set NAV1 localizer course if available (default true).",
                            },
                            "approach_mode": {
                                "type": "BOOLEAN",
                                "description": "Optional: also turn AP Approach (APR) mode ON if requested.",
                            },
                        },
                    },
                },
                {
                    "name": "direct_to_waypoint",
                    "description": (
                        "Virtual Direct-To: compute magnetic bearing and distance from current position to the next waypoint, "
                        "destination, or a named waypoint/airport, then immediately set Heading Bug and engage HDG mode."
                    ),
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "target": {
                                "type": "STRING",
                                "description": (
                                    "Optional target waypoint/airport identifier or name (e.g. 'ALAIN', 'OBBI', 'destination'). "
                                    "Leave empty for the next active waypoint."
                                ),
                            }
                        },
                    },
                },
                {
                    "name": "reload_flight_plan",
                    "description": (
                        "Reload the active MSFS 2024 flight plan (.PLN) from SimConnect or MSFS default CUSTOMFLIGHT.PLN, "
                        "clearing stale cache. Call this when Captain asks to reload/check the flight plan or when no flight plan is loaded."
                    ),
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "force": {
                                "type": "BOOLEAN",
                                "description": "If true, force-load the .PLN file even if telemetry consistency checks flagged it as stale.",
                            }
                        },
                    },
                },
                {
                    "name": "lookup_airport_coordinates",
                    "description": (
                        "Look up an airport OR waypoint/VOR/NDB/next-waypoint's relative 36-sector clock direction "
                        "(12 o'clock = aircraft nose, with '少し右'/'少し左' for 10-degree steps), distance in NM, elevation, and WGS84 coordinates. "
                        "Accepts an ICAO code, airport name, waypoint ident (e.g. 'ALAIN'), 'next' for the next GPS/flight-plan waypoint, "
                        "or empty string to auto-locate the destination / nearest airport."
                    ),
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "icao_code": {
                                "type": "STRING",
                                "description": (
                                    "Optional 4-letter ICAO code, airport name, waypoint/VOR/NDB ident (e.g. 'SBRJ', 'ALAIN', 'next'). "
                                    "Omit to auto-locate the destination or nearest airport."
                                ),
                            }
                        },
                    },
                },
                {
                    "name": "inspect_screen",
                    "description": (
                        "Capture the current fullscreen desktop monitor (MSFS 2024, flight plan screen, Shitami, charts, or any app) "
                        "and analyze it with Gemini Vision as an MSFS 2024 expert. "
                        "Set save_to_note=true when the Captain asks to memorize/note specific extracted items into the text notepad."
                    ),
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "question": {
                                "type": "STRING",
                                "description": (
                                    "What to read or answer from the current screen "
                                    "(e.g. '目的地の空港名・標高・ILS周波数を読み取る', '画面の警告の意味を説明する')."
                                ),
                            },
                            "save_to_note": {
                                "type": "BOOLEAN",
                                "description": "If true, automatically save the extracted key items into the Captain's plain-text notepad.",
                            },
                            "note_focus": {
                                "type": "STRING",
                                "description": (
                                    "When save_to_note is true, specify ONLY the requested items to save "
                                    "(e.g. '目的地空港名、目的地標高、ILS周波数とコース')."
                                ),
                            },
                        },
                        "required": ["question"],
                    },
                },
                {
                    "name": "add_note",
                    "description": (
                        "Write or append concise flight briefing notes (destination airport, elevation, coordinates, ILS frequency, etc.) "
                        "to the persistent plain-text notepad so they remain available throughout the flight."
                    ),
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "content": {
                                "type": "STRING",
                                "description": "Concise note text to append to the plain-text notepad.",
                            },
                            "replace": {
                                "type": "BOOLEAN",
                                "description": "If true, replace existing notepad contents instead of appending (default false).",
                            },
                        },
                        "required": ["content"],
                    },
                },
                {
                    "name": "clear_notes",
                    "description": (
                        "Erase ALL entries from the plain-text notepad and reset conversation memory to prevent stale briefing data from mixing into a new flight."
                    ),
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {},
                    },
                },
                {
                    "name": "start_approach_assist",
                    "description": (
                        "Start the real-time PC-12 approach monitor: resolves destination runway threshold coordinates "
                        "and elevation, runs 3.0-degree 5-level virtual PAPI callouts, auto height callouts "
                        "(400/300/200/100/50/10/5), and 500ft gear-down warning until touchdown."
                    ),
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "airport_icao": {
                                "type": "STRING",
                                "description": (
                                    "Destination 4-letter ICAO code or airport name (convert known airport names like "
                                    "'羽田'->'RJTT' or 'ポートビラ'->'NVVV'; may be omitted if in flight plan)."
                                ),
                            },
                            "runway": {
                                "type": "STRING",
                                "description": (
                                    "Landing runway identifier such as '11', '34L', '04' "
                                    "(may be omitted if in active flight plan or GPS approach)."
                                ),
                            },
                        },
                    },
                },
                {
                    "name": "stop_approach_assist",
                    "description": (
                        "Stop the active approach monitor immediately (e.g. when Captain aborts landing or asks to stop approach assist)."
                    ),
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {},
                    },
                },
                {
                    "name": "set_flight_guard",
                    "description": (
                        "Enable or disable the always-on Career Mode flight-rule monitor "
                        "(below-10,000ft 250kt limit, altitude Vmo/Mmo overspeed, flap speed, excessive bank, stall, and 10,000ft landing lights)."
                    ),
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "enabled": {
                                "type": "BOOLEAN",
                                "description": "True to enable flight guard monitoring, False to pause/mute it.",
                            }
                        },
                        "required": ["enabled"],
                    },
                },
                {
                    "name": "web_search",
                    "description": (
                        "Search the web for real-world geography, islands/landmarks visible below current coordinates, "
                        "or airport details."
                    ),
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "query": {
                                "type": "STRING",
                                "description": "Search query in Japanese or English.",
                            }
                        },
                        "required": ["query"],
                    },
                },
                {
                    "name": "end_session",
                    "description": "End the live voice session immediately when Captain explicitly dismisses Jaime ('以上', 'スタンバイで').",
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {},
                    },
                },
            ]
        }
    ]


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
    ):
        self.api_key = api_key
        self.autopilot = autopilot
        self.live_model = live_model
        self.voice_name = voice_name
        self.idle_timeout_s = max(5.0, idle_timeout_s)
        self.search_model = search_model
        self._on_status = on_status
        self.flight_plan_store = flight_plan_store or FlightPlanStore(allow_msfs_default_pln=True)
        self.airport_db = airport_db or AirportDatabase()
        self.notepad = notepad or FlightNotepad()
        self.screen_capturer = screen_capturer or ScreenCapturer()
        self.approach_assistant = approach_assistant
        self.flight_guard = flight_guard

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
            sections.append("【フライトプラン】\n" + flight_plan.to_prompt_text())
        else:
            sections.append("【フライトプラン】\n未読み込み（ライブGPS情報や機長メモがあればそちらを参照し、過去のフライト情報は推測しないでください）")

        if snapshot is not None:
            sections.append("【グラスコックピット（最新計器）】\n" + snapshot.to_glass_cockpit_text())
        else:
            sections.append("【グラスコックピット】MSFS 2024 未接続")

        if self.approach_assistant is not None:
            sections.append("【進入補助（仮想PAPI・高度コール）】\n" + self.approach_assistant.status_summary_ja())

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
                "あなたは Microsoft Flight Simulator 2024（MSFS 2024）・航空計器・フライトプラン・下見ソフトの専門家です。\n"
                f"{extra_context}"
                f"機長からの依頼: {question}\n"
                f"テキストメモ帳へ保存すべき項目（必要なものだけ厳選）: {focus_desc}\n\n"
                "ルール:\n"
                "- 画面に実際に映っている文字・数値（空港名、ICAOコード、滑走路、標高/高度、緯度経度、ILS周波数、コース等）を正確に読み取ってください。\n"
                "- 画面に映っていない情報や潰れて読めない数字は絶対に推測せず、「画面から確認できません」と明記してください。\n"
                "- 出力は必ず次の2行形式にしてください（マークダウン記号禁止）:\n"
                "ANSWER: 機長へ口頭で伝える簡潔な1〜2文の日本語報告\n"
                "NOTE: メモ帳に保存する簡潔な要点（例: 目的地: OBBI バーレーン国際 / 標高: 6ft / RWY12L ILS: 109.50 CRS 121）。読めた項目が全く無い場合は NONE"
            )
        else:
            prompt = (
                "あなたは Microsoft Flight Simulator 2024（MSFS 2024）・航空計器・フライトプラン・下見ソフトの専門家です。\n"
                f"{extra_context}"
                f"機長からの質問: {question}\n\n"
                "ルール:\n"
                "- 添付の画面全体をよく見て、表示されているUI・計器・数値・警告・地図・フライトプラン等に基づいて正確に答えてください。\n"
                "- 画面に映っていない内容は推測せず、見えない・確認できない旨を伝えてください。\n"
                "- 副操縦士が機長へ口頭で伝えられるよう、マークダウン記号を使わず日本語1〜2文で簡潔に回答してください。"
            )

        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/{self.search_model}:generateContent?key="
            + urllib.parse.quote(self.api_key, safe="")
        )
        payload = {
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
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            res = json.loads(resp.read().decode("utf-8"))
        parts = res.get("candidates", [{}])[0].get("content", {}).get("parts", [])
        raw = "\n".join(p.get("text", "") for p in parts if p.get("text"))
        if save_to_note:
            answer, note = parse_screen_inspection_result(raw, expect_note=True)
            return _clean_for_speech(answer), note, shot_meta
        return _clean_for_speech(raw) or "画面から該当する情報を読み取れませんでした。", None, shot_meta

    def _run_grounded_search_sync(self, query: str, snapshot: TelemetrySnapshot | None) -> str:
        geo_hint = ""
        if snapshot is not None:
            geo_hint = (
                f"（現在位置: 緯度 {snapshot.lat_deg:.5f}, 経度 {snapshot.lon_deg:.5f}, "
                f"高度 {snapshot.alt_msl_ft:.0f} ft, 磁方位 {snapshot.hdg_mag_deg:.0f}度）"
            )
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/{self.search_model}:generateContent?key="
            + urllib.parse.quote(self.api_key, safe="")
        )
        payload = {
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {
                            "text": (
                                f"{query}\n{geo_hint}\n"
                                "事実に基づき、副操縦士が機長へ口頭で伝えられるよう日本語1〜2文で簡潔に要約してください。"
                            )
                        }
                    ],
                }
            ],
            "tools": [{"googleSearch": {}}],
            "generationConfig": {"thinkingConfig": {"thinkingBudget": 0}, "temperature": 0.2},
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            res = json.loads(resp.read().decode("utf-8"))
        parts = res.get("candidates", [{}])[0].get("content", {}).get("parts", [])
        return _clean_for_speech("".join(p.get("text", "") for p in parts)) or "確かな情報が見つかりませんでした。"

    def _lookup_ils_via_web_sync(self, airport_icao: str, runway: str) -> tuple[float | None, int | None]:
        """Fallback lookup for runway ILS frequency & course via Google Search Grounding."""
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/{self.search_model}:generateContent?key="
            + urllib.parse.quote(self.api_key, safe="")
        )
        prompt = (
            f"Find the official ILS localizer frequency in MHz and final approach course in degrees "
            f"for airport {airport_icao} runway {runway}. "
            "Reply in a single line strictly in the format: FREQ=109.30 COURSE=120 "
            "(or FREQ=NONE if this runway has no ILS)."
        )
        payload = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "tools": [{"googleSearch": {}}],
            "generationConfig": {"thinkingConfig": {"thinkingBudget": 0}, "temperature": 0.0},
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            res = json.loads(resp.read().decode("utf-8"))
        parts = res.get("candidates", [{}])[0].get("content", {}).get("parts", [])
        raw = " ".join(p.get("text", "") for p in parts)
        return parse_ils_search_result(raw)

    def _lookup_coords_via_web_sync(
        self,
        query: str,
        snapshot: TelemetrySnapshot | None,
    ) -> tuple[float, float] | None:
        """Fallback lookup for waypoint/airport coordinates via Google Search Grounding."""
        geo_hint = ""
        if snapshot is not None:
            geo_hint = f" (near aircraft position lat {snapshot.lat_deg:.3f}, lon {snapshot.lon_deg:.3f})"
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/{self.search_model}:generateContent?key="
            + urllib.parse.quote(self.api_key, safe="")
        )
        prompt = (
            f"Find the exact WGS84 latitude and longitude in decimal degrees for aviation waypoint or airport '{query}'{geo_hint}. "
            "Reply in a single line strictly in the format: LAT=24.2617 LON=55.6092 "
            "(or LAT=NONE if unknown)."
        )
        payload = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "tools": [{"googleSearch": {}}],
            "generationConfig": {"thinkingConfig": {"thinkingBudget": 0}, "temperature": 0.0},
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            res = json.loads(resp.read().decode("utf-8"))
        parts = res.get("candidates", [{}])[0].get("content", {}).get("parts", [])
        raw = " ".join(p.get("text", "") for p in parts)
        return parse_latlon_search_result(raw)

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

        if name == "set_autopilot_actions":
            cmd, err_reason = validate_proposal(args, snapshot)
            if err_reason is not None or cmd is None:
                action_logs.append(f"[GUARD] 設定拒否: {err_reason}")
                return (
                    {
                        "status": "rejected",
                        "reason": err_reason,
                        "instruction": f"安全のため実行できない理由（{err_reason}）を簡潔に機長へ伝えてください。",
                    },
                    False,
                )

            exec_result = await asyncio.to_thread(self.autopilot.execute, cmd)
            if exec_result.ok:
                action_logs.append(f"[EXEC OK] {cmd.summary_ja()}")
                return (
                    {
                        "status": "executed_ok",
                        "summary": exec_result.summary_ja,
                        "instruction": f"「{exec_result.summary_ja}」のように、セットした値と『セットしました』だけを短く報告してください。",
                    },
                    False,
                )
            action_logs.append(f"[EXEC WARN] {exec_result.summary_ja}")
            return (
                {
                    "status": "executed_with_warning",
                    "summary": exec_result.summary_ja,
                    "instruction": f"一部未反映があることを簡潔に報告してください（{exec_result.summary_ja}）。",
                },
                False,
            )

        if name == "set_lights_and_cabin_signs":
            cmd, err_reason = validate_overhead_switches(args)
            if err_reason is not None or cmd is None:
                return (
                    {
                        "status": "rejected",
                        "reason": err_reason,
                        "instruction": f"{err_reason}と1文で短く伝えてください。",
                    },
                    False,
                )
            exec_result = await asyncio.to_thread(self.autopilot.execute_overhead_switches, cmd)
            if exec_result.ok:
                action_logs.append(f"[OVERHEAD OK] {cmd.summary_ja()}")
                return (
                    {
                        "status": "executed_ok",
                        "summary": exec_result.summary_ja,
                        "instruction": f"「{exec_result.summary_ja}」のように、操作したスイッチと『セットしました』だけを短く報告してください。",
                    },
                    False,
                )
            action_logs.append(f"[OVERHEAD WARN] {exec_result.summary_ja}")
            return (
                {
                    "status": "executed_with_warning",
                    "summary": exec_result.summary_ja,
                    "instruction": f"一部未反映があることを簡潔に報告してください（{exec_result.summary_ja}）。",
                },
                False,
            )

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
                return (
                    {
                        "status": "not_found",
                        "target": target_desc,
                        "instruction": f"{target_desc}のILS周波数を確認できなかったため、周波数を教えてほしい旨を1文で伝えてください。",
                    },
                    False,
                )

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
                return (
                    {
                        "status": "rejected",
                        "reason": err_reason,
                        "instruction": f"ILS設定に失敗した理由（{err_reason}）を簡潔に伝えてください。",
                    },
                    False,
                )

            exec_result = await asyncio.to_thread(self.autopilot.execute, cmd)
            if exec_result.ok:
                action_logs.append(f"[EXEC OK] {cmd.summary_ja()} [{source_tag}]")
                return (
                    {
                        "status": "executed_ok",
                        "source": source_tag,
                        "summary": exec_result.summary_ja,
                        "instruction": f"「{exec_result.summary_ja}」のように、セットした値と『セットしました』だけを短く報告してください。",
                    },
                    False,
                )
            action_logs.append(f"[EXEC WARN] {exec_result.summary_ja}")
            return (
                {
                    "status": "executed_with_warning",
                    "summary": exec_result.summary_ja,
                    "instruction": f"一部未反映があることを簡潔に報告してください（{exec_result.summary_ja}）。",
                },
                False,
            )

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
                return (
                    {
                        "status": "not_found",
                        "reason": err_reason,
                        "instruction": f"目標座標を取得できなかった旨（{err_reason}）を1文で簡潔に伝えてください。",
                    },
                    False,
                )

            cmd = AutopilotProposal(heading_deg=resolution.bearing_mag_deg, heading_mode=True)
            exec_result = await asyncio.to_thread(self.autopilot.execute, cmd)
            if exec_result.ok:
                confirm_ja = resolution.format_confirmation_ja()
                action_logs.append(
                    f"[DIRECT OK] {resolution.label} -> HDG {resolution.bearing_mag_deg:03d}° "
                    f"({resolution.distance_nm:.1f} NM) [{resolution.source}]"
                )
                return (
                    {
                        "status": "executed_ok",
                        "source": resolution.source,
                        "summary": confirm_ja,
                        "instruction": f"「{confirm_ja}」のように極短でセット完了を報告してください。",
                    },
                    False,
                )
            action_logs.append(f"[EXEC WARN] {exec_result.summary_ja}")
            return (
                {
                    "status": "executed_with_warning",
                    "summary": exec_result.summary_ja,
                    "instruction": f"一部未反映があることを簡潔に報告してください（{exec_result.summary_ja}）。",
                },
                False,
            )

        if name == "reload_flight_plan":
            force = bool(args.get("force", False))
            fresh_snap = await asyncio.to_thread(self.autopilot.monitor.refresh_now, 1.0) or snapshot
            sc_pln = await asyncio.to_thread(self.autopilot.monitor.query_active_flight_plan_path, 0.8)
            reloaded = await asyncio.to_thread(
                self.flight_plan_store.reload_now,
                sc_pln,
                fresh_snap,
                force=force,
            )
            if reloaded is not None:
                action_logs.append(
                    f"[PLN RELOAD OK] [{self.flight_plan_store.source_kind}] "
                    f"{reloaded.departure_id} -> {reloaded.destination_id} ({reloaded.fp_type})"
                )
                return (
                    {
                        "status": "ok",
                        "source": self.flight_plan_store.source_kind,
                        "flight_plan": reloaded.to_prompt_text(),
                        "instruction": "フライトプランを読み直した旨と、出発・到着（必要なら巡航高度や進入）を1〜2文で簡潔に報告してください。",
                    },
                    False,
                )
            reason = self.flight_plan_store.last_rejection_reason or "アクティブな.PLNファイルが見つかりません"
            action_logs.append(f"[PLN RELOAD EMPTY] {reason}")
            return (
                {
                    "status": "not_loaded",
                    "reason": reason,
                    "gps_summary": fresh_snap.to_glass_cockpit_text() if fresh_snap is not None else "",
                    "instruction": f"フライトプランを読み込めなかった理由（{reason}）を1文で簡潔に伝え、ライブGPS情報があれば現在見えている範囲を補足してください。",
                },
                False,
            )

        if name == "lookup_airport_coordinates":
            query_raw = str(args.get("icao_code") or "").strip()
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
                return (
                    {
                        "status": "not_found",
                        "icao_code": icao,
                        "instruction": f"{query_raw or '指定空港'}の位置がデータベースに見つかりませんでした。4桁ICAOコードを教えてくださいと短く伝えてください。",
                    },
                    False,
                )

            payload_out: dict[str, Any] = {
                "status": "ok",
                "source": source_tag,
                "icao_code": icao,
                "name": apt_name,
                "latitude_deg": round(lat_deg, 5),
                "longitude_deg": round(lon_deg, 5),
            }
            if elev_ft is not None:
                payload_out["elevation_ft"] = round(elev_ft)

            extra_log = ""
            if snapshot is not None and (abs(snapshot.lat_deg) > 0.01 or abs(snapshot.lon_deg) > 0.01):
                dist_nm = haversine_nm(snapshot.lat_deg, snapshot.lon_deg, lat_deg, lon_deg)
                true_brg = initial_bearing_deg(snapshot.lat_deg, snapshot.lon_deg, lat_deg, lon_deg)
                mag_brg = int(round(snapshot.true_to_magnetic(true_brg))) % 360
                rel_brg = relative_bearing_to_target_deg(snapshot, lat_deg, lon_deg)
                clock_ja, sector_36 = format_clock_direction_ja(rel_brg)
                payload_out["distance_nm"] = round(dist_nm, 1)
                payload_out["bearing_mag_deg"] = mag_brg
                payload_out["relative_bearing_deg"] = int(round(rel_brg)) % 360
                payload_out["clock_sector_36"] = sector_36
                payload_out["clock_direction_ja"] = clock_ja
                extra_log = f" / {clock_ja} (36方位:{sector_36}/36, 磁方位{mag_brg:03d}°) 距離{dist_nm:.1f}NM"
                payload_out["instruction"] = (
                    f"「{icao}は{clock_ja}、距離{dist_nm:.1f}マイルです。」のように、"
                    "機首12時基準の時計方向（clock_direction_ja）と距離（NM）を1文で明瞭に伝えてください"
                    "（座標や標高は機長が求めたときだけ補足してください）。"
                )
            else:
                payload_out["instruction"] = "空港名・緯度経度・標高を1〜2文で簡潔に伝えてください。"

            action_logs.append(
                f"[AIRPORT OK] {icao} ({apt_name}) {lat_deg:.5f}, {lon_deg:.5f}{extra_log} [{source_tag}]"
            )
            return payload_out, False

        if name == "inspect_screen":
            question = str(args.get("question") or "").strip() or "現在の画面に映っている重要な情報を読み取ってください。"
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
                return (
                    {
                        "status": "error",
                        "reason": str(exc),
                        "instruction": "画面の読み取りに失敗した旨を1文で簡潔に機長へ伝えてください。",
                    },
                    False,
                )

            saved_note: str | None = None
            if save_to_note and extracted_note:
                await asyncio.to_thread(self.notepad.add_entry, extracted_note)
                saved_note = extracted_note
                action_logs.append(f"[SCREEN+MEMO] ({shot_meta}) -> {extracted_note}")
            else:
                action_logs.append(f"[SCREEN OK] ({shot_meta}) q={question!r}")

            resp_payload: dict[str, Any] = {
                "status": "ok",
                "screen_answer": answer,
            }
            if saved_note is not None:
                resp_payload["saved_note"] = saved_note
                resp_payload["memo_file"] = self.notepad.path.name
                resp_payload["instruction"] = (
                    "画面から読み取った内容と、テキストメモ帳へ保存した旨を1〜2文で簡潔に機長へ報告してください。"
                )
            elif save_to_note:
                resp_payload["saved_note"] = None
                resp_payload["instruction"] = (
                    "画面からメモすべき項目を確認できなかった旨を1文で簡潔に機長へ伝えてください。"
                )
            else:
                resp_payload["instruction"] = (
                    "この画面読み取り結果を踏まえて、機長へ1〜2文で簡潔に答えてください。"
                )
            return resp_payload, False

        if name == "add_note":
            content = str(args.get("content") or "").strip()
            replace = bool(args.get("replace", False))
            if not content:
                return (
                    {
                        "status": "invalid",
                        "instruction": "メモに書き込む内容を教えてほしい旨を1文で伝えてください。",
                    },
                    False,
                )
            await asyncio.to_thread(self.notepad.add_entry, content, replace=replace)
            action_logs.append(f"[MEMO {'REPLACE' if replace else 'ADD'}] {content}")
            return (
                {
                    "status": "ok",
                    "saved_note": content,
                    "memo_file": self.notepad.path.name,
                    "instruction": "メモ帳に保存した要点を短く復唱し、「メモしました。」と1文で報告してください。",
                },
                False,
            )

        if name == "clear_notes":
            removed = await asyncio.to_thread(self.notepad.clear)
            self._pending_reset = True
            self._pending_reset_reason = "メモ全消去"
            action_logs.append(f"[MEMO CLEAR] {self.notepad.path.name} ({removed}行を消去 / 会話記憶リセット予定)")
            return (
                {
                    "status": "ok",
                    "removed_lines": removed,
                    "memo_file": self.notepad.path.name,
                    "instruction": "「メモをすべて消去しました。」と一言だけ簡潔に報告してください。",
                },
                False,
            )

        if name == "start_approach_assist":
            if self.approach_assistant is None:
                return (
                    {
                        "status": "unavailable",
                        "instruction": "進入補助モジュールが初期化されていない旨を短く伝えてください。",
                    },
                    False,
                )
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
                return (
                    {
                        "status": "error",
                        "reason": err,
                        "instruction": f"進入補助を開始できなかった理由（{err}）を1文で簡潔に機長へ伝えてください。",
                    },
                    False,
                )
            action_logs.append(f"[APPROACH START] {target.summary_ja()}")
            if target.is_complete:
                instr = (
                    f"「{target.airport_icao}、滑走路{target.runway_ident}、標高{target.elevation_ft:.0f}フィート、"
                    "進入補助を開始しました。」のように極短で報告してください。"
                )
            else:
                instr = (
                    "「マイナー飛行場のためデータが不完全です。推定値で"
                    f"{target.airport_icao}、滑走路{target.runway_ident}の進入補助を開始します。」と1〜2文で簡潔に報告してください。"
                )
            return (
                {
                    "status": "started",
                    "airport_icao": target.airport_icao,
                    "runway": target.runway_ident,
                    "elevation_ft": round(target.elevation_ft),
                    "threshold_lat_deg": round(target.threshold_lat_deg, 5),
                    "threshold_lon_deg": round(target.threshold_lon_deg, 5),
                    "is_complete": target.is_complete,
                    "incomplete_reason": target.incomplete_reason,
                    "instruction": instr,
                },
                False,
            )

        if name == "stop_approach_assist":
            if self.approach_assistant is None:
                return (
                    {
                        "status": "stopped",
                        "instruction": "進入補助はすでに停止している旨を短く伝えてください。",
                    },
                    False,
                )
            was_active = await asyncio.to_thread(self.approach_assistant.stop, "機長指示により停止")
            action_logs.append(f"[APPROACH STOP] active={was_active}")
            return (
                {
                    "status": "stopped",
                    "was_active": was_active,
                    "instruction": "「進入補助を停止しました。」と一言だけ報告してください。"
                    if was_active
                    else "「進入補助はすでに停止しています。」と一言だけ報告してください。",
                },
                False,
            )

        if name == "set_flight_guard":
            enabled = bool(args.get("enabled", True))
            if self.flight_guard is None:
                return (
                    {
                        "status": "unavailable",
                        "instruction": "常時フライト監視モジュールが利用できない旨を短く伝えてください。",
                    },
                    False,
                )
            state = await asyncio.to_thread(self.flight_guard.set_enabled, enabled)
            action_logs.append(f"[FLIGHT GUARD] enabled={state}")
            return (
                {
                    "status": "ok",
                    "enabled": state,
                    "instruction": "「フライト監視を再開しました。」と一言だけ報告してください。"
                    if state
                    else "「フライト監視を停止しました。」と一言だけ報告してください。",
                },
                False,
            )

        if name == "web_search":
            query = str(args.get("query") or "").strip()
            action_logs.append(f"[SEARCH] query={query!r}")
            try:
                answer = await asyncio.to_thread(self._run_grounded_search_sync, query, snapshot)
            except Exception as exc:
                answer = f"検索エラーが発生しました: {exc}"
            return (
                {
                    "status": "ok",
                    "answer": answer,
                    "instruction": "この検索結果を踏まえて機長へ1〜2文で簡潔に答えてください。",
                },
                False,
            )

        if name == "end_session":
            action_logs.append("[LIVE OFF] 機長指示によりセッション終了")
            return (
                {
                    "status": "ending",
                    "instruction": "「了解です、機長。スタンバイに戻ります。」と一言だけ答えてください。",
                },
                True,
            )

        return {"status": "unknown_tool"}, False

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
            transcript=_clean_for_speech("".join(transcript_chunks)),
            action_logs=tuple(action_logs),
            first_audio_ms=first_audio_ms,
            total_ms=(time.monotonic() - t0) * 1000.0,
            audio_bytes=audio_bytes,
            session_ended=end_session_requested,
        )
