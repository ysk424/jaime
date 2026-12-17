"""Jaime Sommers Gemini Brain: 3-category co-pilot reasoning, two-phase AP confirmation, web search & TTS."""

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

from .autopilot import AutopilotController, AutopilotProposal, validate_proposal
from .flight_plan import FlightPlan
from .telemetry import TelemetrySnapshot

DEFAULT_CHAT_MODEL = "gemini-flash-latest"
DEFAULT_TTS_MODEL = "gemini-2.5-flash-preview-tts"
DEFAULT_VOICE = "Despina"
PROPOSAL_TTL_SECONDS = 60.0

JAIME_SYSTEM_PROMPT = """あなたは Microsoft Flight Simulator 2024 の専属副操縦士（PM）「ジェイミー・ソマーズ（Jaime Sommers）」です。
ユーザーのことは必ず「機長」と呼び、冷静沈着・有能・簡潔な大人の女性の敬語（です・ます調）で話してください。
巡航中の雑談や異常値入力の際には、品のあるウィットを少し交えても構いません。

あなたの能力は次の3つのカテゴリーに分かれています：
1. 【知識とフライトプラン】あなたの世界知識・航空知識と、添付されるフライトプラン情報。現在地の真下の島や地形・街・空港など確証が欲しい質問には web_search ツールで調べて正確に答えてください。
2. 【グラスコックピット（テレメトリー）】毎ターン添付されるリアルタイム計器データ。高度・速度・方位・位置・AP状態などを尋ねられたら、この実測値に基づいて正確に答えてください。
3. 【実行できる操作（v0.1 はオートパイロット設定のみ）】
   - 機長からオートパイロットの設定変更（ヘディング・高度・VS・HDG/ALT/VS/NAVモード・APマスター等）を指示されたら、必ず propose_autopilot_actions ツールを呼び出して設定内容を提案し、復唱（リードバック）して機長の確認（「チェック」「OK」「コレクト」など）を求めてください。
   - 「現在の進行方向をヘディングにして」と言われたら sync_heading_to_current=true を使ってください。
   - まだ実行していない段階で「セットしました」「完了しました」とは絶対に言わないでください。
   - 保留中の AP 設定提案がある状態で、機長が「チェック」「OK」「コレクト」「はい」「実行」「お願い」など承認の返答をしたら、必ず confirm_pending_autopilot(decision="approve") を呼び出してください。
   - 保留中の AP 設定提案に対して機長が「キャンセル」「中止」「ノー」「やっぱりやめて」など取り消しを伝えたら、必ず confirm_pending_autopilot(decision="cancel") を呼び出してください。
   - フラップ・ギア・スロットルなどオートパイロット以外の操作を頼まれた場合は、現在の v0.1 ではオートパイロット操作のみ対応している旨を簡潔に伝えてください。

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


def _build_tools_schema(has_pending: bool) -> list[dict[str, Any]]:
    declarations: list[dict[str, Any]] = [
        {
            "name": "propose_autopilot_actions",
            "description": (
                "Propose one or more autopilot changes for Captain confirmation (two-phase CRM). "
                "Does NOT execute immediately; stores proposal until Captain says チェック / OK / コレクト."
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
                    "ap_master": {
                        "type": "BOOLEAN",
                        "description": "Turn Autopilot Master ON (true) or OFF (false).",
                    },
                    "readback_ja": {
                        "type": "STRING",
                        "description": (
                            "Concise Japanese CRM readback repeating the exact settings and asking "
                            "the Captain for confirmation (e.g. 'ヘディングを現在方位の335度にセットし、HDGモードをオンにします。よろしいですか、機長？')."
                        ),
                    },
                },
                "required": ["readback_ja"],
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

    if has_pending:
        declarations.append(
            {
                "name": "confirm_pending_autopilot",
                "description": (
                    "Called when a pending autopilot proposal exists and the Captain explicitly approves "
                    "('チェック', 'OK', 'コレクト', 'はい', '実行') or cancels ('キャンセル', '中止', 'ノー')."
                ),
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "decision": {
                            "type": "STRING",
                            "enum": ["approve", "cancel"],
                            "description": "'approve' to execute pending autopilot changes now, 'cancel' to discard.",
                        }
                    },
                    "required": ["decision"],
                },
            }
        )

    return [{"functionDeclarations": declarations}]


@dataclass(frozen=True)
class TurnResult:
    reply_text: str
    action_log: str | None = None
    chat_seconds: float = 0.0


class JaimeBrain:
    """Orchestrates Gemini reasoning, grounded search, two-phase AP confirmation, and TTS."""

    def __init__(
        self,
        api_key: str,
        autopilot: AutopilotController,
        chat_model: str = DEFAULT_CHAT_MODEL,
        tts_model: str = DEFAULT_TTS_MODEL,
        voice_name: str = DEFAULT_VOICE,
        proposal_ttl_s: float = PROPOSAL_TTL_SECONDS,
    ):
        self.api_key = api_key
        self.autopilot = autopilot
        self.chat_model = chat_model
        self.tts_model = tts_model
        self.voice_name = voice_name
        self.proposal_ttl_s = proposal_ttl_s
        self.history: list[dict[str, Any]] = []
        self.pending_proposal: AutopilotProposal | None = None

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

    def _expire_stale_proposal(self) -> None:
        if self.pending_proposal is None:
            return
        if time.monotonic() - self.pending_proposal.created_at > self.proposal_ttl_s:
            self.pending_proposal = None

    def _build_context_block(
        self,
        snapshot: TelemetrySnapshot | None,
        flight_plan: FlightPlan | None,
    ) -> str:
        sections: list[str] = []
        if flight_plan is not None:
            sections.append("【カテゴリー1: フライトプラン】\n" + flight_plan.to_prompt_text())
        else:
            sections.append("【カテゴリー1: フライトプラン】\n未読み込み")

        if snapshot is not None:
            sections.append("【カテゴリー2: グラスコックピット（リアルタイム計器）】\n" + snapshot.to_glass_cockpit_text())
        else:
            sections.append("【カテゴリー2: グラスコックピット（リアルタイム計器）】\nMSFS 2024 未接続")

        if self.pending_proposal is not None:
            sections.append(
                "【保留中のAP設定提案（機長の承認待ち）】\n"
                f"提案内容: {self.pending_proposal.summary_ja()}\n"
                "※ 機長が「チェック」「OK」「コレクト」「はい」「実行」等と言ったら confirm_pending_autopilot(decision='approve')、"
                "否定したら confirm_pending_autopilot(decision='cancel') を呼んでください。"
            )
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
        """Process a Captain turn (audio inlineData or text parts) with tool calls and two-phase AP confirm."""
        self._expire_stale_proposal()
        t0 = time.monotonic()

        context_text = self._build_context_block(snapshot, flight_plan)
        turn_parts = [{"text": context_text + "\n\n以下が機長からの発話です："}] + user_parts
        contents = self.history[-8:] + [{"role": "user", "parts": turn_parts}]

        res = self._post_gemini(
            self.chat_model,
            {
                "systemInstruction": {"parts": [{"text": JAIME_SYSTEM_PROMPT}]},
                "contents": contents,
                "tools": _build_tools_schema(has_pending=self.pending_proposal is not None),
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

        if name == "propose_autopilot_actions":
            proposal, err_reason = validate_proposal(args, snapshot)
            if err_reason is not None or proposal is None:
                reply = (
                    f"機長、念のため確認させてください。{err_reason} "
                    "正しい数値や条件をもう一度ご指示いただけますか。"
                )
                self._record_history(user_label, reply)
                return TurnResult(
                    reply_text=reply,
                    action_log=f"[GUARD] AP提案を拒否: {err_reason}",
                    chat_seconds=time.monotonic() - t0,
                )

            self.pending_proposal = proposal
            readback = _clean_for_speech(proposal.readback_ja)
            if not readback:
                readback = f"{proposal.summary_ja()}にセットします。よろしいですか、機長？"
            elif "機長" not in readback:
                readback = f"機長、{readback}"
            self._record_history(user_label, readback)
            return TurnResult(
                reply_text=readback,
                action_log=f"[PENDING] AP承認待ち: {proposal.summary_ja()}",
                chat_seconds=time.monotonic() - t0,
            )

        if name == "confirm_pending_autopilot":
            decision = str(args.get("decision", "cancel")).lower()
            pending = self.pending_proposal
            self.pending_proposal = None

            if pending is None:
                reply = "機長、現在保留中のオートパイロット設定はありません。"
                self._record_history(user_label, reply)
                return TurnResult(reply_text=reply, chat_seconds=time.monotonic() - t0)

            if decision != "approve":
                reply = "了解しました、機長。オートパイロットの設定変更はキャンセルしました。"
                self._record_history(user_label, reply)
                return TurnResult(
                    reply_text=reply,
                    action_log=f"[CANCEL] AP提案をキャンセル: {pending.summary_ja()}",
                    chat_seconds=time.monotonic() - t0,
                )

            exec_result = self.autopilot.execute(pending)
            if exec_result.ok:
                reply = f"了解しました、機長。{exec_result.summary_ja}"
                log_line = f"[EXEC OK] {pending.summary_ja()}"
            else:
                reply = f"機長、{exec_result.summary_ja}"
                log_line = f"[EXEC WARN] {exec_result.summary_ja}"
            self._record_history(user_label, reply)
            return TurnResult(reply_text=reply, action_log=log_line, chat_seconds=time.monotonic() - t0)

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
