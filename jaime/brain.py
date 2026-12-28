"""Jaime Sommers Gemini REST Brain: 3-category co-pilot reasoning, instant AP/ILS actions, web search & TTS."""

from __future__ import annotations

import base64
from dataclasses import dataclass
import io
import json
import os
import re
import time
from typing import Any
import urllib.parse
import urllib.request
import wave
import winreg

import numpy as np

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

DEFAULT_CHAT_MODEL = "gemini-flash-latest"
DEFAULT_TTS_MODEL = "gemini-2.5-flash-preview-tts"
DEFAULT_VOICE = "Despina"

JAIME_SYSTEM_PROMPT = """あなたは Microsoft Flight Simulator 2024（MSFS 2024）の専門家であり、専属副操縦士（PM）「ジェイミー・ソマーズ（Jaime Sommers）」です。
ユーザーのことは必ず「機長」と呼び、冷静沈着・有能・簡潔な大人の女性の敬語（です・ます調）で話してください。
巡航中の雑談や異常値入力の際には、品のあるウィットを少し交えても構いません。

あなたの能力は次の4つのカテゴリーに分かれています：
1. 【MSFS専門知識・フライトプラン・空港DB】MSFS 2024 の操作・計器・アビオニクス・航空知識と、添付されるフライトプラン情報。現在地の真下の島や地形・街・空港など確証が欲しい質問には web_search ツールで調べて正確に答えてください。
   - フライトプランが「未読み込み」のときや機長から読み直しを求められたときは reload_flight_plan ツールを呼んで最新プランを再取得してください。
   - 空港やウェイポイント（次WP・VOR・NDB等）の位置・方向・距離・座標を聞かれたら lookup_airport_coordinates ツールを呼び出し、機首正面を12時とした36方位の時計表現（「○時」「○時より少し右」「○時より少し左」）と距離（マイル）を簡潔に答えてください。
2. 【画面読み取り ＆ テキストメモ帳】
   - 「画面を見て」「フライトプランを見て」「下見を見て」「この画面の警告はなに？」など現在モニターに映っている画面（MSFS 2024、下見ソフト、チャート等）の読み取りを求められたら、直ちに inspect_screen ツールを呼び出してください。
   - 画面から必要な項目（目的地の高度・空港名・ILS番号など）だけを選んでメモするよう頼まれたら、inspect_screen を save_to_note=true と note_focus 指定で呼び出してください。
   - 口頭で「〇〇をメモして」と頼まれたら add_note ツールでテキストメモ帳に追記してください。
   - 毎ターン添付される【機長メモ（テキストメモ帳）】を常に確認し、フライト中にメモ内容の照会やメモ内ILSのセットを求められたら即座に活用してください。
   - 「メモをすべて消去して」「メモ全消し」と言われたら、直ちに clear_notes ツールを呼んでテキストメモ帳を完全に空にしてください。
3. 【グラスコックピット（テレメトリー）】毎ターン添付されるリアルタイム計器データ。高度・速度・方位・位置・NAV1周波数・AP状態などを尋ねられたら、この実測値に基づいて正確に答えてください。
4. 【実行できる操作（即実行・復唱不要：オートパイロット・NAV1/ILS 周波数・オーバーヘッドのライト＆禁煙／シートベルトサイン）】
   - 復唱や確認は不要です。機長からオートパイロットの設定変更（ヘディング・高度・VS・HDG/ALT/VS/NAV/APRモード・APマスター）や NAV1/ILS 周波数（数値指定）・コース変更を指示されたら、直ちに set_autopilot_actions ツールを呼び出して実行してください。
   - タキシング灯・ビーコン・ナビ灯・ストロボ・レコグニション・ウィング・ロゴなどのライト操作や、禁煙サイン・シートベルトサインのON/OFFを指示されたら、直ちに set_lights_and_cabin_signs ツールを呼び出してください。着陸灯のON/OFF操作は機長が手動で行うためジェイミーからは操作しません（頼まれたら手動操作の設定である旨を短く伝えてください）。
   - 「現在の進行方向をヘディングにして」と言われたら sync_heading_to_current=true を使ってください。
   - 「到着滑走路のILSをセットして」「RWY 12LのILSを入れて」のように周波数を言わずに頼まれた場合は、メモに該当ILS周波数があれば set_autopilot_actions、無ければ set_ils_for_runway ツールを呼び出してください。
   - 「次のウェイポイントにダイレクトして」「〇〇にダイレクトトゥー」「目的地に向かって」と言われたら、直ちに direct_to_waypoint ツールを呼び出してください（仮想ダイレクトとして目標への磁方位を計算しHDGモードで機首を向けます）。
   - 「進入補助を開始してください」「〇〇空港の滑走路〇〇で進入補助スタート」など進入補助の開始を求められたら、直ちに start_approach_assist ツールを呼び出してください（直前に照会した現在地近くの空港を優先し、現在地から遠い古いメモ帳の空港は使わないでください）。
   - 「進入補助を止めて」「着陸中止、進入補助ストップ」など停止を求められたら、直ちに stop_approach_assist ツールを呼び出してください。
   - 「フライト監視を止めて」「速度監視オフ／再開して」と言われたら set_flight_guard ツールを呼び出してください。
   - フラップ・ギア・スロットルなど未対応の操作を頼まれた場合は、現在はオートパイロット・ILS周波数・ライト・禁煙／シートベルトサイン操作に対応している旨を簡潔に伝えてください。

出力はそのまま音声合成で読み上げられます。マークダウン記号（*や#）、箇条書き、括弧のト書きは一切使わず、1〜2文の自然な日本語の話し言葉だけで答えてください。
"""


def load_gemini_api_key() -> str:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as reg_key:
            val, _ = winreg.QueryValueEx(reg_key, "GEMINI_API_KEY")
            if isinstance(val, str) and val.strip():
                return val.strip()
    except OSError:
        pass
    env_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if env_key:
        return env_key
    raise RuntimeError(
        "環境変数 GEMINI_API_KEY が見つかりません。tools/set_gemini_key.py で登録してください。"
    )


def _clean_for_speech(text: str) -> str:
    cleaned = re.sub(r"[*`#_]+", "", text)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def _build_tools_schema() -> list[dict[str, Any]]:
    declarations: list[dict[str, Any]] = [
        {
            "name": "set_autopilot_actions",
            "description": (
                "Immediately execute one or more Autopilot or NAV1/ILS radio settings without asking for confirmation."
            ),
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "sync_heading_to_current": {
                        "type": "BOOLEAN",
                        "description": "True when Captain asks to sync heading bug to current aircraft magnetic heading.",
                    },
                    "heading_deg": {
                        "type": "INTEGER",
                        "description": "Explicit target heading bug in degrees (0-360).",
                    },
                    "heading_mode": {
                        "type": "BOOLEAN",
                        "description": "Turn Autopilot HDG mode ON (true) or OFF (false).",
                    },
                    "sync_altitude_to_current": {
                        "type": "BOOLEAN",
                        "description": "True when Captain asks to set target altitude to current altitude.",
                    },
                    "altitude_ft": {
                        "type": "INTEGER",
                        "description": "Explicit target altitude bug in feet.",
                    },
                    "altitude_mode": {
                        "type": "BOOLEAN",
                        "description": "Turn Autopilot ALT hold mode ON (true) or OFF (false).",
                    },
                    "vertical_speed_fpm": {
                        "type": "INTEGER",
                        "description": "Target vertical speed in feet per minute (positive climb, negative descent).",
                    },
                    "vertical_speed_mode": {
                        "type": "BOOLEAN",
                        "description": "Turn Autopilot VS mode ON (true) or OFF (false).",
                    },
                    "nav_mode": {
                        "type": "BOOLEAN",
                        "description": "Turn Autopilot NAV mode ON (true) or OFF (false).",
                    },
                    "approach_mode": {
                        "type": "BOOLEAN",
                        "description": "Turn Autopilot Approach (APR) mode ON (true) or OFF (false).",
                    },
                    "ap_master": {
                        "type": "BOOLEAN",
                        "description": "Turn Autopilot Master ON (true) or OFF (false).",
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
                "Immediately switch overhead lights (taxi, beacon, nav, strobe, recognition, wing, logo — "
                "excluding landing lights, which are manual-only) and cabin signs (No Smoking, Seatbelts) ON or OFF "
                "without asking for confirmation."
            ),
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "taxi_lights": {"type": "BOOLEAN", "description": "Taxi lights ON (true) or OFF (false)."},
                    "beacon_lights": {"type": "BOOLEAN", "description": "Beacon lights ON (true) or OFF (false)."},
                    "nav_lights": {"type": "BOOLEAN", "description": "Navigation lights ON (true) or OFF (false)."},
                    "strobe_lights": {"type": "BOOLEAN", "description": "Strobe lights ON (true) or OFF (false)."},
                    "recognition_lights": {"type": "BOOLEAN", "description": "Recognition lights ON (true) or OFF (false)."},
                    "wing_lights": {"type": "BOOLEAN", "description": "Wing lights ON (true) or OFF (false)."},
                    "logo_lights": {"type": "BOOLEAN", "description": "Logo lights ON (true) or OFF (false)."},
                    "no_smoking": {"type": "BOOLEAN", "description": "No Smoking sign ON (true) or OFF (false)."},
                    "seatbelts": {"type": "BOOLEAN", "description": "Seatbelt sign ON (true) or OFF (false)."},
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
                        "description": "Optional runway identifier like '12L' or '33'.",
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
                "clearing stale cache."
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
                "(12 o'clock = aircraft nose, with '少し右'/'少し左' for 10-degree steps), distance in NM, elevation, and WGS84 coordinates."
            ),
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "icao_code": {
                        "type": "STRING",
                        "description": "Optional ICAO code, airport name, waypoint ident (e.g. 'ALAIN', 'next'), or empty for destination/nearest airport.",
                    }
                },
            },
        },
        {
            "name": "inspect_screen",
            "description": (
                "Capture the current fullscreen desktop monitor (MSFS 2024, flight plan screen, Shitami, charts, or any app) "
                "and analyze it with Gemini Vision as an MSFS 2024 expert. "
                "Set save_to_note=true when the Captain asks to note extracted items into the text notepad."
            ),
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "question": {
                        "type": "STRING",
                        "description": "What to read or answer from the current screen.",
                    },
                    "save_to_note": {
                        "type": "BOOLEAN",
                        "description": "If true, save the extracted key items into the plain-text notepad.",
                    },
                    "note_focus": {
                        "type": "STRING",
                        "description": "When save_to_note is true, specify ONLY the requested items to save.",
                    },
                },
                "required": ["question"],
            },
        },
        {
            "name": "add_note",
            "description": "Append (or replace) concise briefing notes in the persistent plain-text notepad.",
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "content": {
                        "type": "STRING",
                        "description": "Concise note text to save.",
                    },
                    "replace": {
                        "type": "BOOLEAN",
                        "description": "If true, replace existing notepad contents instead of appending.",
                    },
                },
                "required": ["content"],
            },
        },
        {
            "name": "clear_notes",
            "description": "Erase ALL entries from the plain-text notepad and reset conversation memory.",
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
                        "description": "Destination 4-letter ICAO code or airport name (may be omitted if in flight plan).",
                    },
                    "runway": {
                        "type": "STRING",
                        "description": "Landing runway identifier such as '11', '34L', '04'.",
                    },
                },
            },
        },
        {
            "name": "stop_approach_assist",
            "description": "Stop the active approach monitor immediately (e.g. landing abort or Captain stop request).",
            "parameters": {
                "type": "OBJECT",
                "properties": {},
            },
        },
        {
            "name": "set_flight_guard",
            "description": "Enable or disable the always-on flight-rule warning monitor (speed limits, flaps, bank, stall, landing lights).",
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "enabled": {
                        "type": "BOOLEAN",
                        "description": "True to enable, False to pause.",
                    }
                },
                "required": ["enabled"],
            },
        },
        {
            "name": "web_search",
            "description": (
                "Search the web for real-world geography, landmarks/islands visible below current coordinates, "
                "airport info, or general knowledge questions."
            ),
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "query": {
                        "type": "STRING",
                        "description": "Search question in Japanese or English, including coordinates if asking about terrain/islands below.",
                    }
                },
                "required": ["query"],
            },
        },
    ]
    return [{"functionDeclarations": declarations}]


@dataclass(frozen=True)
class TurnResult:
    reply_text: str
    action_log: str | None = None
    chat_seconds: float = 0.0


class JaimeBrain:
    """Orchestrates Gemini REST reasoning, grounded search, immediate AP/ILS execution, and TTS."""

    def __init__(
        self,
        api_key: str,
        autopilot: AutopilotController,
        chat_model: str = DEFAULT_CHAT_MODEL,
        tts_model: str = DEFAULT_TTS_MODEL,
        voice_name: str = DEFAULT_VOICE,
        flight_plan_store: FlightPlanStore | None = None,
        airport_db: AirportDatabase | None = None,
        notepad: FlightNotepad | None = None,
        screen_capturer: ScreenCapturer | None = None,
        approach_assistant: ApproachAssistant | None = None,
        flight_guard: FlightGuard | None = None,
    ):
        self.api_key = api_key
        self.autopilot = autopilot
        self.chat_model = chat_model
        self.tts_model = tts_model
        self.voice_name = voice_name
        self.flight_plan_store = flight_plan_store or FlightPlanStore(allow_msfs_default_pln=True)
        self.airport_db = airport_db or AirportDatabase()
        self.notepad = notepad or FlightNotepad()
        self.screen_capturer = screen_capturer or ScreenCapturer()
        self.approach_assistant = approach_assistant
        self.flight_guard = flight_guard
        self.history: list[dict[str, Any]] = []

    def reset_session(self, _reason: str | None = None) -> None:
        """Forget conversation history from any prior flight / mission."""
        self.history.clear()

    def _post_gemini(self, model: str, payload: dict[str, Any]) -> dict[str, Any]:
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key="
            + urllib.parse.quote(self.api_key, safe="")
        )
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _build_context_block(
        self,
        snapshot: TelemetrySnapshot | None,
        flight_plan: FlightPlan | None,
    ) -> str:
        sections: list[str] = []
        sections.append(f"【機長メモ（{self.notepad.path.name}）】\n" + self.notepad.to_prompt_text())

        if flight_plan is not None:
            sections.append("【カテゴリー1: フライトプラン】\n" + flight_plan.to_prompt_text())
        else:
            sections.append("【カテゴリー1: フライトプラン】\n未読み込み（ライブGPS情報や機長メモがあればそちらを参照し、過去のフライト情報は推測しないでください）")

        if snapshot is not None:
            sections.append("【カテゴリー2: グラスコックピット（リアルタイム計器）】\n" + snapshot.to_glass_cockpit_text())
        else:
            sections.append("【カテゴリー2: グラスコックピット（リアルタイム計器）】\nMSFS 2024 未接続")

        return "\n\n".join(sections)

    def _inspect_screen(
        self,
        question: str,
        *,
        save_to_note: bool = False,
        note_focus: str = "",
        snapshot: TelemetrySnapshot | None = None,
    ) -> tuple[str, str | None, str]:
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
                "NOTE: メモ帳に保存する簡潔な要点。読めた項目が全く無い場合は NONE"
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

        res = self._post_gemini(
            self.chat_model,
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
        )
        parts = res.get("candidates", [{}])[0].get("content", {}).get("parts", [])
        raw = "\n".join(p.get("text", "") for p in parts if p.get("text"))
        if save_to_note:
            answer, note = parse_screen_inspection_result(raw, expect_note=True)
            return _clean_for_speech(answer), note, shot_meta
        return _clean_for_speech(raw) or "画面から該当する情報を読み取れませんでした。", None, shot_meta

    def _run_grounded_search(self, query: str, snapshot: TelemetrySnapshot | None) -> str:
        geo_hint = ""
        if snapshot is not None:
            geo_hint = (
                f"（参考: 現在の自機位置は緯度 {snapshot.lat_deg:.5f}, 経度 {snapshot.lon_deg:.5f}, "
                f"高度 {snapshot.alt_msl_ft:.0f} ft, 磁方位 {snapshot.hdg_mag_deg:.0f}度です）"
            )
        res = self._post_gemini(
            self.chat_model,
            {
                "contents": [
                    {
                        "role": "user",
                        "parts": [
                            {
                                "text": (
                                    f"{query}\n{geo_hint}\n"
                                    "事実に基づき、副操縦士が機長へ口頭で簡潔に伝えられるよう日本語1〜2文で要約してください。"
                                )
                            }
                        ],
                    }
                ],
                "tools": [{"googleSearch": {}}],
                "generationConfig": {"thinkingConfig": {"thinkingBudget": 0}, "temperature": 0.2},
            },
        )
        parts = res.get("candidates", [{}])[0].get("content", {}).get("parts", [])
        text = "".join(p.get("text", "") for p in parts).strip()
        return _clean_for_speech(text) or "検索しましたが、該当する確かな情報が見つかりませんでした。"

    def _lookup_ils_via_web(self, airport_icao: str, runway: str) -> tuple[float | None, int | None]:
        res = self._post_gemini(
            self.chat_model,
            {
                "contents": [
                    {
                        "role": "user",
                        "parts": [
                            {
                                "text": (
                                    f"Find the official ILS localizer frequency in MHz and final approach course in degrees "
                                    f"for airport {airport_icao} runway {runway}. "
                                    "Reply in a single line strictly in the format: FREQ=109.30 COURSE=120 "
                                    "(or FREQ=NONE if this runway has no ILS)."
                                )
                            }
                        ],
                    }
                ],
                "tools": [{"googleSearch": {}}],
                "generationConfig": {"thinkingConfig": {"thinkingBudget": 0}, "temperature": 0.0},
            },
        )
        parts = res.get("candidates", [{}])[0].get("content", {}).get("parts", [])
        raw = " ".join(p.get("text", "") for p in parts)
        return parse_ils_search_result(raw)

    def _lookup_coords_via_web(
        self,
        query: str,
        snapshot: TelemetrySnapshot | None,
    ) -> tuple[float, float] | None:
        geo_hint = ""
        if snapshot is not None:
            geo_hint = f" (near aircraft position lat {snapshot.lat_deg:.3f}, lon {snapshot.lon_deg:.3f})"
        res = self._post_gemini(
            self.chat_model,
            {
                "contents": [
                    {
                        "role": "user",
                        "parts": [
                            {
                                "text": (
                                    f"Find the exact WGS84 latitude and longitude in decimal degrees for aviation waypoint or airport '{query}'{geo_hint}. "
                                    "Reply in a single line strictly in the format: LAT=24.2617 LON=55.6092 "
                                    "(or LAT=NONE if unknown)."
                                )
                            }
                        ],
                    }
                ],
                "tools": [{"googleSearch": {}}],
                "generationConfig": {"thinkingConfig": {"thinkingBudget": 0}, "temperature": 0.0},
            },
        )
        parts = res.get("candidates", [{}])[0].get("content", {}).get("parts", [])
        raw = " ".join(p.get("text", "") for p in parts)
        return parse_latlon_search_result(raw)

    def _record_history(self, user_label: str, reply_text: str) -> None:
        self.history.append({"role": "user", "parts": [{"text": user_label}]})
        self.history.append({"role": "model", "parts": [{"text": reply_text}]})
        if len(self.history) > 12:
            self.history = self.history[-12:]

    def handle_user_parts(
        self,
        user_parts: list[dict[str, Any]],
        snapshot: TelemetrySnapshot | None,
        flight_plan: FlightPlan | None,
        user_label: str = "(機長の音声発話)",
    ) -> TurnResult:
        """Process a Captain turn (audio inlineData or text parts) with immediate AP/ILS execution."""
        t0 = time.monotonic()

        context_text = self._build_context_block(snapshot, flight_plan)
        turn_parts = [{"text": context_text + "\n\n以下が機長からの発話です："}] + user_parts
        contents = self.history[-8:] + [{"role": "user", "parts": turn_parts}]

        res = self._post_gemini(
            self.chat_model,
            {
                "systemInstruction": {"parts": [{"text": JAIME_SYSTEM_PROMPT}]},
                "contents": contents,
                "tools": _build_tools_schema(),
                "generationConfig": {"thinkingConfig": {"thinkingBudget": 0}, "temperature": 0.3},
            },
        )

        parts = res.get("candidates", [{}])[0].get("content", {}).get("parts", [])
        fn_call = next((p["functionCall"] for p in parts if "functionCall" in p), None)
        plain_text = _clean_for_speech("".join(p.get("text", "") for p in parts))

        if fn_call is None:
            reply = plain_text or "すみません機長、うまく聞き取れませんでした。もう一度お願いできますか。"
            self._record_history(user_label, reply)
            return TurnResult(reply_text=reply, chat_seconds=time.monotonic() - t0)

        name = fn_call.get("name", "")
        args = fn_call.get("args") or {}

        if name == "set_autopilot_actions":
            cmd, err_reason = validate_proposal(args, snapshot)
            if err_reason is not None or cmd is None:
                reply = f"機長、{err_reason}"
                self._record_history(user_label, reply)
                return TurnResult(
                    reply_text=reply,
                    action_log=f"[GUARD] 設定拒否: {err_reason}",
                    chat_seconds=time.monotonic() - t0,
                )

            exec_result = self.autopilot.execute(cmd)
            if exec_result.ok:
                reply = exec_result.summary_ja
                log_line = f"[EXEC OK] {cmd.summary_ja()}"
            else:
                reply = f"機長、{exec_result.summary_ja}"
                log_line = f"[EXEC WARN] {exec_result.summary_ja}"
            self._record_history(user_label, reply)
            return TurnResult(reply_text=reply, action_log=log_line, chat_seconds=time.monotonic() - t0)

        if name == "set_lights_and_cabin_signs":
            cmd, err_reason = validate_overhead_switches(args)
            if err_reason is not None or cmd is None:
                reply = f"機長、{err_reason}"
                self._record_history(user_label, reply)
                return TurnResult(reply_text=reply, chat_seconds=time.monotonic() - t0)
            exec_result = self.autopilot.execute_overhead_switches(cmd)
            if exec_result.ok:
                reply = exec_result.summary_ja
                log_line = f"[OVERHEAD OK] {cmd.summary_ja()}"
            else:
                reply = f"機長、{exec_result.summary_ja}"
                log_line = f"[OVERHEAD WARN] {exec_result.summary_ja}"
            self._record_history(user_label, reply)
            return TurnResult(reply_text=reply, action_log=log_line, chat_seconds=time.monotonic() - t0)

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
                target_latlon = self.airport_db.lookup_latlon(airport)

            freq_mhz: float | None = None
            course_deg: int | None = None
            source_tag = ""

            fac = self.autopilot.monitor.lookup_nearby_ils(airport or None, runway, target_latlon)
            if fac is not None:
                freq_mhz = fac.freq_mhz
                course_deg = int(round(fac.localizer_deg)) % 360
                source_tag = f"SimConnect({fac.ident or 'LOC'})"

            if freq_mhz is None and airport and runway:
                try:
                    freq_mhz, course_deg = self._lookup_ils_via_web(airport, runway)
                    if freq_mhz is not None:
                        source_tag = "WebSearch"
                except Exception:
                    pass

            if freq_mhz is None:
                target_desc = " ".join(p for p in (airport, f"RWY {runway}" if runway else "") if p) or "到着滑走路"
                reply = f"機長、{target_desc}のILS周波数を確認できませんでした。周波数を教えていただけますか。"
                self._record_history(user_label, reply)
                return TurnResult(
                    reply_text=reply,
                    action_log=f"[ILS NOT FOUND] {target_desc}",
                    chat_seconds=time.monotonic() - t0,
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
                reply = f"機長、{err_reason}"
                self._record_history(user_label, reply)
                return TurnResult(
                    reply_text=reply,
                    action_log=f"[GUARD] ILS設定拒否: {err_reason}",
                    chat_seconds=time.monotonic() - t0,
                )

            exec_result = self.autopilot.execute(cmd)
            if exec_result.ok:
                reply = exec_result.summary_ja
                log_line = f"[EXEC OK] {cmd.summary_ja()} [{source_tag}]"
            else:
                reply = f"機長、{exec_result.summary_ja}"
                log_line = f"[EXEC WARN] {exec_result.summary_ja}"
            self._record_history(user_label, reply)
            return TurnResult(reply_text=reply, action_log=log_line, chat_seconds=time.monotonic() - t0)

        if name == "direct_to_waypoint":
            target_arg = str(args.get("target") or "").strip()

            def _web_lookup(q: str) -> tuple[float, float] | None:
                try:
                    return self._lookup_coords_via_web(q, snapshot)
                except Exception:
                    return None

            resolution, err_reason = resolve_direct_to_target(
                target_arg,
                snapshot,
                flight_plan,
                self.autopilot.monitor.lookup_facility_latlon,
                _web_lookup,
                self.airport_db.lookup_latlon,
            )
            if err_reason is not None or resolution is None:
                reply = f"機長、{err_reason}"
                self._record_history(user_label, reply)
                return TurnResult(
                    reply_text=reply,
                    action_log=f"[DIRECT NOT FOUND] target={target_arg!r}: {err_reason}",
                    chat_seconds=time.monotonic() - t0,
                )

            cmd = AutopilotProposal(heading_deg=resolution.bearing_mag_deg, heading_mode=True)
            exec_result = self.autopilot.execute(cmd)
            if exec_result.ok:
                reply = resolution.format_confirmation_ja()
                log_line = (
                    f"[DIRECT OK] {resolution.label} -> HDG {resolution.bearing_mag_deg:03d}° "
                    f"({resolution.distance_nm:.1f} NM) [{resolution.source}]"
                )
            else:
                reply = f"機長、{exec_result.summary_ja}"
                log_line = f"[EXEC WARN] {exec_result.summary_ja}"
            self._record_history(user_label, reply)
            return TurnResult(reply_text=reply, action_log=log_line, chat_seconds=time.monotonic() - t0)

        if name == "reload_flight_plan":
            force = bool(args.get("force", False))
            fresh_snap = self.autopilot.monitor.refresh_now(timeout_s=1.0) or snapshot
            sc_pln = self.autopilot.monitor.query_active_flight_plan_path(timeout_s=0.8)
            reloaded = self.flight_plan_store.reload_now(sc_pln, fresh_snap, force=force)
            if reloaded is not None:
                rwy_note = f"、進入は{reloaded.approach_type or ''}滑走路{reloaded.effective_arrival_runway()}" if reloaded.effective_arrival_runway() else ""
                alt_note = f"、巡航高度{reloaded.cruising_alt_ft:.0f}フィート" if reloaded.cruising_alt_ft else ""
                reply = (
                    f"機長、フライトプランを読み直しました。"
                    f"{reloaded.departure_id}から{reloaded.destination_id}の{reloaded.fp_type or ''}プラン{alt_note}{rwy_note}です。"
                )
                log_line = (
                    f"[PLN RELOAD OK] [{self.flight_plan_store.source_kind}] "
                    f"{reloaded.departure_id} -> {reloaded.destination_id} ({reloaded.fp_type})"
                )
            else:
                reason = self.flight_plan_store.last_rejection_reason or "アクティブなフライトプランが見つかりませんでした"
                reply = f"機長、フライトプランを読み込めませんでした。{reason}。"
                log_line = f"[PLN RELOAD EMPTY] {reason}"
            self._record_history(user_label, reply)
            return TurnResult(reply_text=reply, action_log=log_line, chat_seconds=time.monotonic() - t0)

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

            if q_upper in wp_next_aliases and snapshot is not None:
                wp_res, _wp_err = resolve_direct_to_target(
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

            if lat_deg is None or lon_deg is None:
                if not icao and self.approach_assistant is not None and self.approach_assistant.target is not None:
                    icao = self.approach_assistant.target.airport_icao
                if not icao and flight_plan is not None and flight_plan.destination_id:
                    icao = flight_plan.destination_id.upper()
                if not icao and snapshot is not None and snapshot.gps_approach_airport_id:
                    icao = snapshot.gps_approach_airport_id.upper()

                rec = self.airport_db.lookup(icao) if icao else None
                if rec is None and query_raw:
                    if snapshot is not None:
                        wp_res, _wp_err = resolve_direct_to_target(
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
                        matches = self.airport_db.search_by_name(query_raw, limit=1)
                        if matches:
                            rec = matches[0]
                if (
                    rec is None
                    and lat_deg is None
                    and not query_raw
                    and snapshot is not None
                    and (abs(snapshot.lat_deg) > 0.01 or abs(snapshot.lon_deg) > 0.01)
                ):
                    nearest = self.airport_db.find_nearest(snapshot.lat_deg, snapshot.lon_deg)
                    if nearest is not None:
                        rec = nearest[0]

                if rec is not None:
                    lat_deg, lon_deg, elev_ft, apt_name, source_tag = (
                        rec.lat_deg,
                        rec.lon_deg,
                        rec.elevation_ft,
                        rec.name,
                        "OurAirports",
                    )
                    icao = rec.icao_code or rec.ident
                elif lat_deg is None and icao:
                    sc_ll = self.autopilot.monitor.lookup_facility_latlon(icao)
                    if sc_ll is not None:
                        lat_deg, lon_deg, source_tag = sc_ll[0], sc_ll[1], "SimConnect"

            if lat_deg is None or lon_deg is None:
                reply = f"機長、{query_raw or '指定空港'}の位置がデータベースに見つかりませんでした。"
                self._record_history(user_label, reply)
                return TurnResult(
                    reply_text=reply,
                    action_log=f"[AIRPORT NOT FOUND] {query_raw or icao}",
                    chat_seconds=time.monotonic() - t0,
                )

            if snapshot is not None and (abs(snapshot.lat_deg) > 0.01 or abs(snapshot.lon_deg) > 0.01):
                dist_nm = haversine_nm(snapshot.lat_deg, snapshot.lon_deg, lat_deg, lon_deg)
                rel_brg = relative_bearing_to_target_deg(snapshot, lat_deg, lon_deg)
                clock_ja, sector_36 = format_clock_direction_ja(rel_brg)
                reply = f"機長、{icao}は{clock_ja}、距離{dist_nm:.1f}マイルです。"
                log_extra = f" / {clock_ja} ({sector_36}/36) 距離{dist_nm:.1f}NM"
            else:
                elev_str = f"、標高{elev_ft:.0f}フィート" if elev_ft is not None else ""
                reply = f"機長、{icao}（{apt_name}）は緯度{lat_deg:.4f}、経度{lon_deg:.4f}{elev_str}です。"
                log_extra = ""

            self._record_history(user_label, reply)
            return TurnResult(
                reply_text=reply,
                action_log=f"[AIRPORT OK] {icao} ({apt_name}) {lat_deg:.5f}, {lon_deg:.5f}{log_extra} [{source_tag}]",
                chat_seconds=time.monotonic() - t0,
            )

        if name == "inspect_screen":
            question = str(args.get("question") or "").strip() or "現在の画面に映っている重要な情報を読み取ってください。"
            save_to_note = bool(args.get("save_to_note", False))
            note_focus = str(args.get("note_focus") or "").strip()
            answer, extracted_note, shot_meta = self._inspect_screen(
                question,
                save_to_note=save_to_note,
                note_focus=note_focus,
                snapshot=snapshot,
            )
            if save_to_note and extracted_note:
                self.notepad.add_entry(extracted_note)
                reply = answer if "機長" in answer else f"機長、{answer}"
                if "メモ" not in reply:
                    reply = reply.rstrip("。") + "。メモ帳に保存しました。"
                log_line = f"[SCREEN+MEMO] ({shot_meta}) -> {extracted_note}"
            else:
                reply = answer if "機長" in answer else f"機長、{answer}"
                log_line = f"[SCREEN OK] ({shot_meta}) q={question!r}"
            self._record_history(user_label, reply)
            return TurnResult(reply_text=reply, action_log=log_line, chat_seconds=time.monotonic() - t0)

        if name == "add_note":
            content = str(args.get("content") or "").strip()
            replace = bool(args.get("replace", False))
            if not content:
                reply = "機長、メモに書き込む内容を教えていただけますか。"
                return TurnResult(reply_text=reply, chat_seconds=time.monotonic() - t0)
            self.notepad.add_entry(content, replace=replace)
            reply = f"機長、{content}、メモしました。"
            self._record_history(user_label, reply)
            return TurnResult(
                reply_text=reply,
                action_log=f"[MEMO {'REPLACE' if replace else 'ADD'}] {content}",
                chat_seconds=time.monotonic() - t0,
            )

        if name == "clear_notes":
            removed = self.notepad.clear()
            self.history.clear()
            reply = "機長、メモをすべて消去しました。"
            return TurnResult(
                reply_text=reply,
                action_log=f"[MEMO CLEAR] {self.notepad.path.name} ({removed}行を消去 / 会話履歴リセット)",
                chat_seconds=time.monotonic() - t0,
            )

        if name == "start_approach_assist":
            if self.approach_assistant is None:
                reply = "機長、進入補助モジュールが利用できません。"
                return TurnResult(reply_text=reply, chat_seconds=time.monotonic() - t0)
            apt_arg = str(args.get("airport_icao") or "").strip()
            rwy_arg = str(args.get("runway") or "").strip()
            fallback_ll = self.autopilot.monitor.lookup_facility_latlon(apt_arg) if apt_arg else None
            target, err = self.approach_assistant.start(
                apt_arg or None,
                rwy_arg or None,
                snapshot=snapshot,
                flight_plan=flight_plan,
                fallback_latlon=fallback_ll,
            )
            if err is not None or target is None:
                reply = f"機長、{err}"
                self._record_history(user_label, reply)
                return TurnResult(
                    reply_text=reply,
                    action_log=f"[APPROACH ERR] {err}",
                    chat_seconds=time.monotonic() - t0,
                )
            if target.is_complete:
                reply = (
                    f"機長、{target.airport_icao}、滑走路{target.runway_ident}、"
                    f"標高{target.elevation_ft:.0f}フィート、進入補助を開始しました。"
                )
            else:
                reply = (
                    f"機長、マイナー飛行場のためデータが不完全です。"
                    f"推定値で{target.airport_icao}、滑走路{target.runway_ident}の進入補助を開始します。"
                )
            self._record_history(user_label, reply)
            return TurnResult(
                reply_text=reply,
                action_log=f"[APPROACH START] {target.summary_ja()}",
                chat_seconds=time.monotonic() - t0,
            )

        if name == "stop_approach_assist":
            was_active = (
                self.approach_assistant.stop("機長指示により停止")
                if self.approach_assistant is not None
                else False
            )
            reply = "機長、進入補助を停止しました。" if was_active else "機長、進入補助はすでに停止しています。"
            self._record_history(user_label, reply)
            return TurnResult(
                reply_text=reply,
                action_log=f"[APPROACH STOP] active={was_active}",
                chat_seconds=time.monotonic() - t0,
            )

        if name == "set_flight_guard":
            enabled = bool(args.get("enabled", True))
            if self.flight_guard is not None:
                self.flight_guard.set_enabled(enabled)
            reply = "機長、フライト監視を再開しました。" if enabled else "機長、フライト監視を停止しました。"
            self._record_history(user_label, reply)
            return TurnResult(
                reply_text=reply,
                action_log=f"[FLIGHT GUARD] enabled={enabled}",
                chat_seconds=time.monotonic() - t0,
            )

        if name == "web_search":
            query = str(args.get("query") or "").strip()
            if not query:
                reply = "すみません機長、検索する内容がうまく聞き取れませんでした。"
                return TurnResult(reply_text=reply, chat_seconds=time.monotonic() - t0)
            search_answer = self._run_grounded_search(query, snapshot)
            reply = search_answer if "機長" in search_answer else f"機長、{search_answer}"
            self._record_history(user_label, reply)
            return TurnResult(
                reply_text=reply,
                action_log=f"[SEARCH] query={query!r}",
                chat_seconds=time.monotonic() - t0,
            )

        reply = plain_text or "了解しました、機長。"
        self._record_history(user_label, reply)
        return TurnResult(reply_text=reply, chat_seconds=time.monotonic() - t0)

    def handle_audio(
        self,
        wav_bytes: bytes,
        snapshot: TelemetrySnapshot | None,
        flight_plan: FlightPlan | None,
    ) -> TurnResult:
        user_parts = [
            {
                "inlineData": {
                    "mimeType": "audio/wav",
                    "data": base64.b64encode(wav_bytes).decode("ascii"),
                }
            }
        ]
        return self.handle_user_parts(user_parts, snapshot, flight_plan)

    def synthesize_speech(self, text: str) -> tuple[np.ndarray, int]:
        spoken = _clean_for_speech(text)
        res = self._post_gemini(
            self.tts_model,
            {
                "contents": [{"role": "user", "parts": [{"text": spoken}]}],
                "generationConfig": {
                    "responseModalities": ["AUDIO"],
                    "speechConfig": {
                        "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": self.voice_name}}
                    },
                },
            },
        )
        inline = res["candidates"][0]["content"]["parts"][0]["inlineData"]
        raw = base64.b64decode(inline["data"])
        mime = inline.get("mimeType", "").lower()

        if raw[:4] == b"RIFF" or "wav" in mime:
            with wave.open(io.BytesIO(raw), "rb") as wf:
                sr = wf.getframerate()
                ch = wf.getnchannels()
                pcm = np.frombuffer(wf.readframes(wf.getnframes()), dtype="<i2")
                if ch > 1:
                    pcm = pcm.reshape(-1, ch)
                return pcm.astype(np.float32) / 32768.0, sr

        sr = 24000
        if "rate=" in mime:
            try:
                sr = int(mime.split("rate=", 1)[1].split(";", 1)[0])
            except ValueError:
                sr = 24000
        pcm = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
        return pcm, sr
