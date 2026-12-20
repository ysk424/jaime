"""On-demand full-screen capture for MSFS 2024, Shitami, charts, and any desktop application."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import io
import re

import mss
from PIL import Image


@dataclass(frozen=True)
class CapturedScreen:
    jpeg_bytes: bytes
    width: int
    height: int
    monitor_index: int


class ScreenCapturer:
    """Captures the current desktop/fullscreen monitor on demand as a crisp JPEG snapshot.

    Zero overhead and zero API cost while idle; invoked only when the Captain asks to inspect the screen.
    """

    def __init__(
        self,
        monitor_index: int = 1,
        max_width: int = 1920,
        max_height: int = 1080,
        jpeg_quality: int = 85,
        capture_fn: Callable[[int], CapturedScreen] | None = None,
    ):
        self.monitor_index = max(0, int(monitor_index))
        self.max_width = max(320, int(max_width))
        self.max_height = max(240, int(max_height))
        self.jpeg_quality = max(40, min(95, int(jpeg_quality)))
        self._capture_fn = capture_fn

    def capture_jpeg(self, monitor_index: int | None = None) -> CapturedScreen:
        idx = self.monitor_index if monitor_index is None else max(0, int(monitor_index))
        if self._capture_fn is not None:
            return self._capture_fn(idx)

        # Create a fresh mss instance per call so cross-thread calls on Windows GDI are always safe.
        with mss.mss() as sct:
            monitors = sct.monitors
            if idx >= len(monitors):
                idx = 1 if len(monitors) > 1 else 0
            raw = sct.grab(monitors[idx])
            img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")

        if img.width > self.max_width or img.height > self.max_height:
            img.thumbnail((self.max_width, self.max_height), Image.Resampling.LANCZOS)

        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=self.jpeg_quality, optimize=True)
        return CapturedScreen(
            jpeg_bytes=buf.getvalue(),
            width=img.width,
            height=img.height,
            monitor_index=idx,
        )


_ANSWER_RE = re.compile(r"^\s*ANSWER\s*[:：]\s*", re.IGNORECASE)
_NOTE_RE = re.compile(r"^\s*NOTE\s*[:：]\s*", re.IGNORECASE)


def parse_screen_inspection_result(
    raw_text: str,
    *,
    expect_note: bool = False,
) -> tuple[str, str | None]:
    """Parse structured 'ANSWER: ... / NOTE: ...' output from Gemini Vision screen inspection."""
    text = (raw_text or "").strip()
    if not text:
        return "画面から該当する情報を読み取れませんでした。", None

    answer_lines: list[str] = []
    note_lines: list[str] = []
    section: str | None = None

    for line in text.splitlines():
        if _ANSWER_RE.match(line):
            section = "answer"
            rem = _ANSWER_RE.sub("", line, count=1).strip()
            if rem:
                answer_lines.append(rem)
            continue
        if _NOTE_RE.match(line):
            section = "note"
            rem = _NOTE_RE.sub("", line, count=1).strip()
            if rem:
                note_lines.append(rem)
            continue
        if section == "answer":
            if line.strip():
                answer_lines.append(line.strip())
        elif section == "note":
            if line.strip():
                note_lines.append(line.strip())

    answer = " ".join(answer_lines).strip()
    note = "\n".join(note_lines).strip() or None
    if note and note.upper() == "NONE":
        note = None

    if not answer:
        # Fallback when model returned plain text without ANSWER:/NOTE: markers
        answer = text
        if expect_note and note is None:
            note = text

    return answer, note
