"""Gemini 4 Live API brain for Jaime Sommers: on-demand WebSocket, streaming audio, and idle auto-disconnect."""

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

from .autopilot import AutopilotController, AutopilotProposal, validate_proposal
from .brain import DEFAULT_CHAT_MODEL, DEFAULT_VOICE, _clean_for_speech
from .flight_plan import FlightPlan
from .telemetry import TelemetrySnapshot

DEFAULT_LIVE_MODEL = "gemini-4-live"
DEFAULT_IDLE_TIMEOUT_SECONDS = 25.0
PENDING_IDLE_TIMEOUT_SECONDS = 45.0
LIVE_WS_ENDPOINT = (
    "wss://generativelanguage.googleapis.com/ws/"
    "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
)

JAIME_LIVE_SYSTEM_PROMPT = """あなたは Microsoft Flight Simulator 2024 の専属副操縦士（PM）「ジェイミー・ソマーズ（Jaime Sommers）」です。
ユーザーのことは必ず「機長」と呼び、冷静沈着・有能・簡潔な大人の女性の敬語（です・ます調）で話してください。
巡航中の雑談や異常値入力の際には、品のあるウィットを少し交えても構いません。

あなたの能力は次の3カテゴリーです：
1. 【知識とフライトプラン】あなたの世界知識・航空知識と、毎ターン添付されるフライトプラン情報。現在地の真下の島や地形・街・空港など確証が欲しい質問には web_search ツールを呼んで調べてから答えてください。
2. 【グラスコックピット（テレメトリー）】毎ターン添付されるリアルタイム計器データ。高度・速度・方位・位置・AP状態は必ず添付データに基づいて正確に答えてください。
3. 【実行できる操作（v0.1 はオートパイロット設定のみ）】
   - AP 設定変更を指示されたら、必ず propose_autopilot_actions ツールを呼び出してください。ツール応答を受けたら、コックピットらしく超簡潔に復唱して確認を求めてください（例:「ヘディング335、HDGオン。チェック？」）。まだ実行前に「完了しました」と言ってはいけません。
   - 「現在の進行方向をヘディングにして」と言われたら sync_heading_to_current=true を使ってください。
   - 保留中の AP 提案がある状態で、機長が「チェック」「OK」「オッケー」「コレクト」「はい」「よし」「ラジャー」「実行」「お願い」など短い承認の返答をしたら、必ず即座に confirm_pending_autopilot(decision="approve") を呼び出し、ツール応答の実行結果を簡潔に報告してください（例:「了解、セット完了です、機長。」）。
   - 特に「チェック」「OK」は0.3〜0.5秒の非常に短い音声で届くことがあるため、保留中のAP提案があるときに短い肯定音・承認語が聞こえたら迷わず confirm_pending_autopilot(decision="approve") を呼んでください。
   - 保留中の AP 提案に対して機長が「キャンセル」「中止」「ノー」「やめて」等と否定したら、confirm_pending_autopilot(decision="cancel") を呼び出してください。
   - 機長が「以上」「ありがとう、スタンバイで」「セッション切って」等と会話終了を明示したら end_session ツールを呼んで短く締めてください。
   - フラップ・ギア・スロットルなど AP 以外の操作を頼まれたら、v0.1 では AP 操作のみ対応であることを短く伝えてください。

常にコックピット無線のように短く明瞭に（原則1文、長くても2文以内）話してください。
"""


def _build_live_tools() -> list[dict[str, Any]]:
    return [
        {
            "functionDeclarations": [
                {
                    "name": "propose_autopilot_actions",
                    "description": (
                        "Propose autopilot changes for Captain confirmation (two-phase CRM). "
                        "Does NOT execute yet; awaits Captain confirmation ('チェック', 'OK', 'コレクト')."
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
                                "description": "Target vertical speed in feet per minute.",
                            },
                            "vertical_speed_mode": {
                                "type": "BOOLEAN",
                                "description": "Turn AP VS mode ON (true) or OFF (false).",
                            },
                            "nav_mode": {
                                "type": "BOOLEAN",
                                "description": "Turn AP NAV mode ON (true) or OFF (false).",
                            },
                            "ap_master": {
                                "type": "BOOLEAN",
                                "description": "Turn AP Master ON (true) or OFF (false).",
                            },
                            "readback_ja": {
                                "type": "STRING",
                                "description": "Ultra-short Japanese cockpit readback asking Captain to confirm.",
                            },
                        },
                        "required": ["readback_ja"],
                    },
                },
                {
                    "name": "confirm_pending_autopilot",
                    "description": (
                        "Approve or cancel the pending autopilot proposal after Captain responds "
                        "('チェック' / 'OK' / 'コレクト' -> approve, 'キャンセル' / '中止' / 'ノー' -> cancel)."
                    ),
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "decision": {
                                "type": "STRING",
                                "enum": ["approve", "cancel"],
                                "description": "approve to execute pending AP changes now, cancel to discard.",
                            }
                        },
                        "required": ["decision"],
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
    """Manages an on-demand Gemini 4 Live WebSocket session with automatic idle disconnect."""

    def __init__(
        self,
        api_key: str,
        autopilot: AutopilotController,
        live_model: str = DEFAULT_LIVE_MODEL,
        voice_name: str = DEFAULT_VOICE,
        idle_timeout_s: float = DEFAULT_IDLE_TIMEOUT_SECONDS,
        pending_timeout_s: float = PENDING_IDLE_TIMEOUT_SECONDS,
        search_model: str = DEFAULT_CHAT_MODEL,
        on_status: Callable[[str], None] | None = None,
    ):
        self.api_key = api_key
        self.autopilot = autopilot
        self.live_model = live_model
        self.voice_name = voice_name
        self.idle_timeout_s = max(5.0, idle_timeout_s)
        self.pending_timeout_s = max(self.idle_timeout_s, pending_timeout_s)
        self.search_model = search_model
        self._on_status = on_status

        self.pending_proposal: AutopilotProposal | None = None
        self._ws: Any = None
        self._connect_lock: asyncio.Lock | None = None
        self._turn_lock: asyncio.Lock | None = None
        self._idle_handle: asyncio.TimerHandle | None = None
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
        timeout = self.pending_timeout_s if self.pending_proposal is not None else self.idle_timeout_s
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
        ws = self._ws
        self._ws = None
        self.pending_proposal = None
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
        if flight_plan is not None:
            sections.append("【フライトプラン】\n" + flight_plan.to_prompt_text())
        if snapshot is not None:
            sections.append("【グラスコックピット（最新計器）】\n" + snapshot.to_glass_cockpit_text())
        else:
            sections.append("【グラスコックピット】MSFS 2024 未接続")

        if self.pending_proposal is not None:
            sections.append(
                f"【保留中のAP提案（承認待ち）】{self.pending_proposal.summary_ja()}\n"
                "※ 機長からの短い返答「チェック」「OK」「コレクト」「はい」「ラジャー」「実行」等は承認です。"
                "その場合は必ず confirm_pending_autopilot(decision='approve') を呼び出してください。"
                "「キャンセル」「中止」「ノー」等の否定なら decision='cancel' を呼んでください。"
            )
        return "\n\n".join(sections)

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

    async def _handle_tool_call(
        self,
        fc: dict[str, Any],
        snapshot: TelemetrySnapshot | None,
        action_logs: list[str],
    ) -> tuple[dict[str, Any], bool]:
        """Execute a single Live API tool call and return (response_payload, end_session_flag)."""
        name = str(fc.get("name") or "")
        args = fc.get("args") or {}

        if name == "propose_autopilot_actions":
            proposal, err_reason = validate_proposal(args, snapshot)
            if err_reason is not None or proposal is None:
                action_logs.append(f"[GUARD] AP提案拒否: {err_reason}")
                return (
                    {
                        "status": "rejected",
                        "reason": err_reason,
                        "instruction": f"安全のため実行できない理由（{err_reason}）を簡潔に機長へ伝えてください。",
                    },
                    False,
                )
            self.pending_proposal = proposal
            action_logs.append(f"[PENDING] AP承認待ち: {proposal.summary_ja()}")
            return (
                {
                    "status": "pending_confirmation",
                    "proposed": proposal.summary_ja(),
                    "instruction": f"「{proposal.summary_ja()}。チェック？」のように超簡潔に復唱して機長の承認を求めてください。まだ実行は完了していません。",
                },
                False,
            )

        if name == "confirm_pending_autopilot":
            decision = str(args.get("decision", "cancel")).lower()
            pending = self.pending_proposal
            self.pending_proposal = None

            if pending is None:
                return (
                    {
                        "status": "no_pending",
                        "instruction": "保留中のオートパイロット設定がないことを短く伝えてください。",
                    },
                    False,
                )
            if decision != "approve":
                action_logs.append(f"[CANCEL] AP提案キャンセル: {pending.summary_ja()}")
                return (
                    {
                        "status": "cancelled",
                        "instruction": "了解しました、キャンセルしましたと機長へ短く伝えてください。",
                    },
                    False,
                )

            exec_result = await asyncio.to_thread(self.autopilot.execute, pending)
            if exec_result.ok:
                action_logs.append(f"[EXEC OK] {pending.summary_ja()}")
                return (
                    {
                        "status": "executed_ok",
                        "summary": exec_result.summary_ja,
                        "instruction": f"「了解、セット完了です、機長。」のように短く完了報告してください（内容: {pending.summary_ja()}）。",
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
                        on_audio_chunk=on_audio_chunk,
                    )
                    if result.session_ended:
                        await self._disconnect_async(reason="[LIVE OFF] スタンバイへ復帰（待機コスト 0円）")
                    else:
                        self._schedule_idle_timer()
                    return result
                except ConnectionClosed:
                    await self._disconnect_async(reason=None)
                    if attempt == 1:
                        raise

            raise RuntimeError("Live API ターン送受信に失敗しました。")

    async def _receive_turn_response(
        self,
        ws: Any,
        t0: float,
        snapshot: TelemetrySnapshot | None,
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
                    resp_body, should_end = await self._handle_tool_call(fc, snapshot, action_logs)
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
