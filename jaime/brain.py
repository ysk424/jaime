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
from .autopilot import (
    AutopilotController,
    AutopilotProposal,
    normalize_runway_code,
    parse_ils_search_result,
    parse_latlon_search_result,
    resolve_direct_to_target,
    validate_proposal,
)
from .flight_plan import FlightPlan, FlightPlanStore
from .telemetry import TelemetrySnapshot, haversine_nm, initial_bearing_deg

DEFAULT_CHAT_MODEL = "gemini-flash-latest"
DEFAULT_TTS_MODEL = "gemini-2.5-flash-preview-tts"
DEFAULT_VOICE = "Despina"

JAIME_SYSTEM_PROMPT = """あなたは Microsoft Flight Simulator 2024 の専属副操縦士（PM）「ジェイミー・ソマーズ（Jaime Sommers）」です。
ユーザーのことは必ず「機長」と呼び、冷静沈着・有能・簡潔な大人の女性の敬語（です・ます調）で話してください。
巡航中の雑談や異常値入力の際には、品のあるウィットを少し交えても構いません。

あなたの能力は次の3つのカテゴリーに分かれています：
1. 【知識とフライトプラン】あなたの世界知識・航空知識と、添付されるフライトプラン情報。現在地の真下の島や地形・街・空港など確証が欲しい質問には web_search ツールで調べて正確に答えてください。
   - フライトプランが「未読み込み」のときや機長から読み直しを求められたときは reload_flight_plan ツールを呼んで最新プランを再取得してください。
   - 空港の4桁ICAOコード（例: RJTT, OMDB, OMAL）の座標・標高・方位・距離を尋ねられたら lookup_airport_coordinates ツールを呼び出してください。
2. 【グラスコックピット（テレメトリー）】毎ターン添付されるリアルタイム計器データ。高度・速度・方位・位置・NAV1周波数・AP状態などを尋ねられたら、この実測値に基づいて正確に答えてください。
3. 【実行できる操作（即実行・復唱不要：オートパイロット ＆ NAV1/ILS 周波数）】
   - 復唱や確認は不要です。機長からオートパイロットの設定変更（ヘディング・高度・VS・HDG/ALT/VS/NAV/APRモード・APマスター）や NAV1/ILS 周波数（数値指定）・コース変更を指示されたら、直ちに set_autopilot_actions ツールを呼び出して実行してください。
   - 「現在の進行方向をヘディングにして」と言われたら sync_heading_to_current=true を使ってください。
   - 「到着滑走路のILSをセットして」「RWY 12LのILSを入れて」のように周波数を言わずに頼まれた場合は、直ちに set_ils_for_runway ツールを呼び出してください。
   - 「次のウェイポイントにダイレクトして」「〇〇にダイレクトトゥー」「目的地に向かって」と言われたら、直ちに direct_to_waypoint ツールを呼び出してください（仮想ダイレクトとして目標への磁方位を計算しHDGモードで機首を向けます）。
   - フラップ・ギア・スロットルなど未対応の操作を頼まれた場合は、現在はオートパイロットとILS周波数セットのみ対応している旨を簡潔に伝えてください。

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
                "Look up an airport's exact WGS84 coordinates (latitude, longitude), elevation, name, "
                "and magnetic bearing/distance from current position by its 4-letter ICAO code (OurAirports database)."
            ),
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "icao_code": {
                        "type": "STRING",
                        "description": "4-letter ICAO airport code (e.g. 'RJTT', 'OMDB', 'OMAL', 'LFLJ').",
                    }
                },
                "required": ["icao_code"],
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
    ):
        self.api_key = api_key
        self.autopilot = autopilot
        self.chat_model = chat_model
        self.tts_model = tts_model
        self.voice_name = voice_name
        self.flight_plan_store = flight_plan_store or FlightPlanStore(allow_msfs_default_pln=True)
        self.airport_db = airport_db or AirportDatabase()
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
        if flight_plan is not None:
            sections.append("【カテゴリー1: フライトプラン】\n" + flight_plan.to_prompt_text())
        else:
            sections.append("【カテゴリー1: フライトプラン】\n未読み込み（ライブGPS情報があればそちらを参照し、過去のフライト情報は推測しないでください）")

        if snapshot is not None:
            sections.append("【カテゴリー2: グラスコックピット（リアルタイム計器）】\n" + snapshot.to_glass_cockpit_text())
        else:
            sections.append("【カテゴリー2: グラスコックピット（リアルタイム計器）】\nMSFS 2024 未接続")

        return "\n\n".join(sections)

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
            icao = str(args.get("icao_code") or "").strip().upper()
            rec = self.airport_db.lookup(icao) if icao else None
            lat_deg: float | None = None
            lon_deg: float | None = None
            elev_ft: float | None = None
            apt_name = icao
            source_tag = ""

            if rec is not None:
                lat_deg, lon_deg, elev_ft, apt_name, source_tag = (
                    rec.lat_deg,
                    rec.lon_deg,
                    rec.elevation_ft,
                    rec.name,
                    "OurAirports",
                )
            elif icao:
                sc_ll = self.autopilot.monitor.lookup_facility_latlon(icao)
                if sc_ll is not None:
                    lat_deg, lon_deg, source_tag = sc_ll[0], sc_ll[1], "SimConnect"

            if lat_deg is None or lon_deg is None:
                reply = f"機長、{icao or '指定空港'}の座標がデータベースに見つかりませんでした。"
                self._record_history(user_label, reply)
                return TurnResult(
                    reply_text=reply,
                    action_log=f"[AIRPORT NOT FOUND] {icao}",
                    chat_seconds=time.monotonic() - t0,
                )

            extra = ""
            if snapshot is not None and (abs(snapshot.lat_deg) > 0.01 or abs(snapshot.lon_deg) > 0.01):
                dist_nm = haversine_nm(snapshot.lat_deg, snapshot.lon_deg, lat_deg, lon_deg)
                true_brg = initial_bearing_deg(snapshot.lat_deg, snapshot.lon_deg, lat_deg, lon_deg)
                mag_brg = int(round(snapshot.true_to_magnetic(true_brg))) % 360
                extra = f" 現在地から方位{mag_brg:03d}度、距離{dist_nm:.1f}マイルです。"
            elev_str = f"、標高{elev_ft:.0f}フィート" if elev_ft is not None else ""
            reply = (
                f"機長、{icao}（{apt_name}）は緯度{lat_deg:.4f}、経度{lon_deg:.4f}{elev_str}です。{extra}"
            ).strip()
            self._record_history(user_label, reply)
            return TurnResult(
                reply_text=reply,
                action_log=f"[AIRPORT OK] {icao} ({apt_name}) {lat_deg:.5f}, {lon_deg:.5f} [{source_tag}]",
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
