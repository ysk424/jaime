"""Real-time NeoFly Online tracker log watcher with English pass-through Windows SAPI TTS."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
import os
from pathlib import Path
import queue
import re
import subprocess
import threading
import time

from .gemini import clean_for_speech, extract_response_text, post_generate_content

_LOG_LINE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\s+([A-Z]+)\s+(.*)$")
_IGNORED_LEVELS = {"SENT", "RECEIVED"}
_IGNORED_SUBSTRINGS = (
    "MSFS paused",
    "MSFS pause ended",
    "MSFS menus:",
    "position updates paused",
    "NeoFly Tracker started",
    "Connected to MSFS",
    "Flight loaded: tracking active",
    "MSFS payload:",
    "Aircraft:",
    "Autoset:",
    "Validated flight:",
    "Flaps extended at shutdown:",
    "Check for updates to install it",
)

_PAYLOAD_REQ_RE = re.compile(r"MSFS payload\s+(\d+(?:\.\d+)?)\s*kg\s+for\s+(\d+(?:\.\d+)?)\s*kg required", re.IGNORECASE)
_LANDING_RE = re.compile(r"^Landing:\s*([\d.]+)\s*m/s,\s*([\d.]+)\s*g", re.IGNORECASE)
_CRASH_RE = re.compile(r"^Crash:\s*ground contact at\s*([\d.]+)\s*m/s", re.IGNORECASE)
_SIMRATE_MAX_RE = re.compile(r"^Sim rate reduced:\s*x(\d+)", re.IGNORECASE)
_SIMRATE_LOW_RE = re.compile(r"^Sim rate back to x1:\s*required below\s*([\d,]+)\s*m", re.IGNORECASE)
_FREIGHT_FAIL_RE = re.compile(r"^Freight failed:\s*(.+?)(?:\s*\((.+?)\))?$", re.IGNORECASE)
_MISSION_FAIL_RE = re.compile(r"^Mission failed", re.IGNORECASE)

_EXACT_OR_PREFIX_MAP: tuple[tuple[str, str], ...] = (
    ("loading in progress: hold the aircraft still", "積み込み中です。機体を止めてください。"),
    ("loading started", "積み込みを開始しました。"),
    ("took off before loading was complete", "積み込み未完了で離陸しました。マイナス20パーセントです。"),
    ("msfs payload restored", "ペイロードが復元されました。"),
    ("engine started: flight locked", "エンジン始動、フライト確定。"),
    ("takeoff confirmed", "離陸確認。"),
    ("neofly server unreachable", "NeoFlyサーバーに接続できません。"),
    ("connection to the server restored", "NeoFlyサーバーに再接続しました。"),
    ("engines on ·", "エンジンオン。ナビ灯を確認。"),
    ("taxi ·", "タキシング。ナビ灯オン、74キロ以下。"),
    ("takeoff ·", "離陸フェーズ。"),
    ("initial climb ·", "初期上昇。"),
    ("climb ·", "上昇フェーズ。"),
    ("level ·", "巡航フェーズ。"),
    ("approach ·", "アプローチフェーズ。"),
    ("landing ·", "着陸フェーズ。"),
)

_SAPI_LOOP_SCRIPT = r"""
[Console]::InputEncoding = [System.Text.Encoding]::UTF8
Add-Type -AssemblyName System.Speech
$s = New-Object System.Speech.Synthesis.SpeechSynthesizer
$voices = $s.GetInstalledVoices()
$jaVoice = $voices | Where-Object { $_.VoiceInfo.Name -like '*Haruka*' } | Select-Object -First 1
if (-not $jaVoice) {
    $jaVoice = $voices | Where-Object { $_.VoiceInfo.Culture.Name -eq 'ja-JP' } | Select-Object -First 1
}
$enVoice = $voices | Where-Object { $_.VoiceInfo.Culture.Name -eq 'en-US' } | Select-Object -First 1
if (-not $enVoice) {
    $enVoice = $voices | Where-Object { $_.VoiceInfo.Culture.Name -like 'en-*' } | Select-Object -First 1
}
if ($jaVoice) { $s.SelectVoice($jaVoice.VoiceInfo.Name) }
$s.Rate = 1
while ($true) {
    $line = [Console]::In.ReadLine()
    if ($null -eq $line) { break }
    if ($line -eq '__JAIME_QUIT__') { break }
    if ($line.Trim().Length -gt 0) {
        $isJa = $line -match '[\u3040-\u30ff\u4e00-\u9fff]'
        if ($isJa -and $jaVoice) {
            if ($s.Voice.Name -ne $jaVoice.VoiceInfo.Name) { $s.SelectVoice($jaVoice.VoiceInfo.Name) }
        } elseif ((-not $isJa) -and $enVoice) {
            if ($s.Voice.Name -ne $enVoice.VoiceInfo.Name) { $s.SelectVoice($enVoice.VoiceInfo.Name) }
        }
        try { $s.Speak($line) } catch {}
    }
}
"""


def default_neofly_logs_dir() -> Path:
    """Return NeoFly Tracker's default logs directory under %APPDATA%."""
    appdata = os.environ.get("APPDATA")
    if appdata:
        return Path(appdata) / "NeoFly" / "logs"
    return Path.home() / "AppData" / "Roaming" / "NeoFly" / "logs"


def parse_neofly_log_line(line: str) -> tuple[str, str, str] | None:
    """Parse a NeoFly tracker log line into (timestamp, level, message), or None for continuation lines."""
    m = _LOG_LINE_RE.match(line.rstrip("\r\n"))
    if not m:
        return None
    return m.group(1), m.group(2), m.group(3).strip()


def _clean_english_for_speech(msg: str) -> str:
    text = msg.replace("\u00a0", " ").replace("·", ", ")
    text = re.sub(r"\s+", " ", text).strip()
    text = re.sub(r"\s+,", ",", text)
    return text


_LOCAL_KEEP_PREFIXES: tuple[str, ...] = tuple(p for p, _ in _EXACT_OR_PREFIX_MAP) + (
    "landing:",
    "crash:",
    "sim rate ",
    "freight failed:",
    "mission failed",
    "msfs payload ",
)


def translate_neofly_message(
    level: str,
    message: str,
    *,
    fallback_translator: Callable[[str], str | None] | None = None,
) -> str | None:
    """Filter a NeoFly tracker event and return a clean English phrase (or translated text if requested)."""
    lvl = level.upper().strip()
    msg = message.replace("\u00a0", " ").strip()
    if not msg or lvl in _IGNORED_LEVELS:
        return None
    if any(sub in msg for sub in _IGNORED_SUBSTRINGS):
        return None

    msg_low = msg.casefold()
    # Read ALERT/ERROR messages and key LOCAL events; skip noisy unknown LOCAL lines.
    if lvl not in ("ALERT", "ERROR") and not any(msg_low.startswith(p) for p in _LOCAL_KEEP_PREFIXES):
        return None

    if fallback_translator is not None:
        try:
            translated = fallback_translator(msg)
            if translated and translated.strip():
                return clean_for_speech(translated)
        except Exception:
            pass
    return _clean_english_for_speech(msg)


def make_gemini_translator(api_key: str, model: str) -> Callable[[str], str | None]:
    """Build a short English->Japanese translator callback for unknown NeoFly alerts."""

    def _translate(text: str) -> str | None:
        res = post_generate_content(
            api_key,
            model,
            {
                "contents": [
                    {
                        "role": "user",
                        "parts": [
                            {
                                "text": (
                                    "次のフライトシム通知を、日本語1文の極めて短い音声読み上げ文に訳してください。"
                                    "余計な説明・記号は不要。\n"
                                    f"{text}"
                                )
                            }
                        ],
                    }
                ],
                "generationConfig": {"thinkingConfig": {"thinkingBudget": 0}, "temperature": 0.0},
            },
            timeout_s=8.0,
        )
        out = clean_for_speech(extract_response_text(res))
        return out or None

    return _translate


class WindowsSpeechSpeaker:
    """Zero-cost, zero-GPU asynchronous Japanese TTS using a persistent Windows SAPI process."""

    def __init__(self) -> None:
        self._queue: queue.Queue[str | None] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._proc: subprocess.Popen[str] | None = None
        self._stop_event = threading.Event()

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._worker, name="jaime-neofly-tts", daemon=True)
        self._thread.start()

    def speak(self, text: str) -> None:
        cleaned = (text or "").replace("\r", " ").replace("\n", " ").strip()
        if not cleaned:
            return
        if self._thread is None or not self._thread.is_alive():
            self.start()
        self._queue.put(cleaned)

    def clear_pending(self) -> None:
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break

    def stop(self) -> None:
        self._stop_event.set()
        self.clear_pending()
        self._queue.put(None)
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        self._close_proc()

    def _ensure_proc(self) -> subprocess.Popen[str] | None:
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        shell = "pwsh"
        try:
            proc = subprocess.Popen(
                [shell, "-NoProfile", "-Command", _SAPI_LOOP_SCRIPT],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except FileNotFoundError:
            try:
                proc = subprocess.Popen(
                    ["powershell", "-NoProfile", "-Command", _SAPI_LOOP_SCRIPT],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    encoding="utf-8",
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except Exception:
                return None
        self._proc = proc
        return proc

    def _close_proc(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.write("__JAIME_QUIT__\n")
                proc.stdin.flush()
                proc.stdin.close()
        except Exception:
            pass
        try:
            proc.wait(timeout=1.5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    def _worker(self) -> None:
        while not self._stop_event.is_set():
            try:
                text = self._queue.get(timeout=0.2)
            except queue.Empty:
                continue
            if text is None:
                break
            proc = self._ensure_proc()
            if proc is None or proc.stdin is None:
                continue
            try:
                proc.stdin.write(text + "\n")
                proc.stdin.flush()
            except Exception:
                self._close_proc()


class NeoFlyLogMonitor:
    """Tails NeoFly Tracker's daily log and speaks new alerts/events in concise Japanese."""

    def __init__(
        self,
        logs_dir: Path | None = None,
        *,
        enabled: bool = False,
        poll_interval_s: float = 0.5,
        dedupe_window_s: float = 8.0,
        speaker: Callable[[str], None] | None = None,
        fallback_translator: Callable[[str], str | None] | None = None,
        on_status: Callable[[str], None] | None = None,
        clock_fn: Callable[[], float] = time.monotonic,
        today_fn: Callable[[], str] | None = None,
    ):
        self.logs_dir = logs_dir or default_neofly_logs_dir()
        self.poll_interval_s = max(0.1, float(poll_interval_s))
        self.dedupe_window_s = max(0.0, float(dedupe_window_s))
        self._fallback_translator = fallback_translator
        self._on_status = on_status
        self._clock_fn = clock_fn
        self._today_fn = today_fn or (lambda: datetime.now().strftime("%Y-%m-%d"))

        self._owned_speaker: WindowsSpeechSpeaker | None = None
        if speaker is None:
            self._owned_speaker = WindowsSpeechSpeaker()
            self._speaker: Callable[[str], None] = self._owned_speaker.speak
        else:
            self._speaker = speaker

        self._lock = threading.Lock()
        self._enabled = bool(enabled)
        self._current_file: Path | None = None
        self._offset = 0
        self._last_spoken: dict[str, float] = {}
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def _emit_status(self, msg: str) -> None:
        if self._on_status is not None:
            self._on_status(msg)

    @property
    def enabled(self) -> bool:
        with self._lock:
            return self._enabled

    def current_log_path(self) -> Path:
        return self.logs_dir / f"tracker-{self._today_fn()}.log"

    def _seek_to_end(self) -> None:
        path = self.current_log_path()
        with self._lock:
            self._current_file = path
            try:
                self._offset = path.stat().st_size if path.is_file() else 0
            except OSError:
                self._offset = 0

    def set_enabled(self, enabled: bool, *, silent: bool = False) -> bool:
        with self._lock:
            was_enabled = self._enabled
            self._enabled = bool(enabled)
        if enabled and not was_enabled:
            # Skip historical backlog whenever NeoFly watch is turned back on
            self._seek_to_end()
            if self._owned_speaker is not None:
                self._owned_speaker.start()
        elif not enabled and self._owned_speaker is not None:
            self._owned_speaker.clear_pending()
        if not silent and was_enabled != bool(enabled):
            state = "開始" if enabled else "停止"
            self._emit_status(f"[NEOFLY  ] ログ監視を{state}しました ({self.current_log_path().name})")
        return bool(enabled)

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._seek_to_end()
        if self._enabled and self._owned_speaker is not None:
            self._owned_speaker.start()
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._loop, name="jaime-neofly-log", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        if self._owned_speaker is not None:
            self._owned_speaker.stop()

    def status_summary_ja(self) -> str:
        path = self.current_log_path()
        if not self.enabled:
            return "待機中（モード20で有効）"
        exists = "監視中" if path.is_file() else "ログ待機中"
        return f"{exists} ({path.name} / 英語SAPI読上げ・API 0円)"

    def poll_once(self) -> list[str]:
        """Read any newly appended log lines and return Japanese phrases spoken."""
        if not self.enabled:
            return []

        target = self.current_log_path()
        if not target.is_file():
            return []

        with self._lock:
            if self._current_file != target:
                self._current_file = target
                self._offset = 0
            start_offset = self._offset

        try:
            file_size = target.stat().st_size
            if file_size < start_offset:
                start_offset = 0
            if file_size == start_offset:
                return []
            with target.open("rb") as fh:
                fh.seek(start_offset)
                raw = fh.read()
                new_offset = fh.tell()
        except OSError:
            return []

        with self._lock:
            self._offset = new_offset

        text = raw.decode("utf-8", errors="replace")
        spoken: list[str] = []
        now = self._clock_fn()

        for line in text.splitlines():
            parsed = parse_neofly_log_line(line)
            if parsed is None:
                continue
            _ts, level, msg = parsed
            ja = translate_neofly_message(level, msg, fallback_translator=self._fallback_translator)
            if not ja:
                continue
            dedupe_key = re.sub(r"\s+", " ", msg.replace("\u00a0", " ")).strip().casefold()
            with self._lock:
                prev_at = self._last_spoken.get(dedupe_key)
                if prev_at is not None and (now - prev_at) < self.dedupe_window_s:
                    continue
                self._last_spoken[dedupe_key] = now
            spoken.append(ja)
            self._emit_status(f"[NEOFLY  ] {ja}")
            try:
                self._speaker(ja)
            except Exception:
                pass
        return spoken

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            if self.enabled:
                self.poll_once()
            self._stop_event.wait(self.poll_interval_s)
