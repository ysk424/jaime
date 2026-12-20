"""Plain-text flight notepad shared between Jaime (voice tools) and the Captain (manual text editing)."""

from __future__ import annotations

from pathlib import Path
import threading

DEFAULT_MEMO_FILENAME = "jaime_memo.local.txt"
MAX_PROMPT_CHARS = 4000


def default_memo_path() -> Path:
    """Return the default git-ignored plain-text memo file in the repository root."""
    return Path(__file__).resolve().parents[1] / DEFAULT_MEMO_FILENAME


class FlightNotepad:
    """Persistent UTF-8 plain-text notepad that stays alive across Live idle disconnects and mission loads.

    Always reads directly from disk so manual edits in Windows Notepad take effect immediately.
    Cleared only when the Captain explicitly requests to erase all notes.
    """

    def __init__(self, path: Path | None = None, *, create_if_missing: bool = True):
        self.path = (path or default_memo_path()).expanduser().resolve()
        self._lock = threading.RLock()
        if create_if_missing:
            self.ensure_exists()

    def ensure_exists(self) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if not self.path.exists():
                self.path.write_text("", encoding="utf-8", newline="\n")

    def read_text(self) -> str:
        """Read the latest notepad text from disk (including any manual edits)."""
        with self._lock:
            if not self.path.is_file():
                return ""
            try:
                return self.path.read_text(encoding="utf-8-sig").strip()
            except UnicodeDecodeError:
                return self.path.read_text(encoding="cp932", errors="replace").strip()

    def line_count(self) -> int:
        text = self.read_text()
        if not text:
            return 0
        return sum(1 for line in text.splitlines() if line.strip())

    def is_empty(self) -> bool:
        return not self.read_text()

    def add_entry(self, content: str, *, replace: bool = False) -> str:
        """Append (or replace) a memo entry in the plain-text file and return the updated full text."""
        cleaned_lines = [line.rstrip() for line in content.strip().splitlines() if line.strip()]
        if not cleaned_lines:
            return self.read_text()
        normalized = "\n".join(cleaned_lines)

        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            existing = "" if replace else self.read_text()
            if existing:
                updated = existing + "\n" + normalized
            else:
                updated = normalized
            self.path.write_text(updated + "\n", encoding="utf-8", newline="\n")
            return updated

    def clear(self) -> int:
        """Erase all entries from the notepad file and return how many non-empty lines were removed."""
        with self._lock:
            removed_lines = self.line_count()
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text("", encoding="utf-8", newline="\n")
            return removed_lines

    def summary_status(self) -> str:
        count = self.line_count()
        if count == 0:
            return f"{self.path.name}（空）"
        return f"{self.path.name}（現在 {count} 行）"

    def to_prompt_text(self) -> str:
        text = self.read_text()
        if not text:
            return "（現在メモはありません）"
        if len(text) > MAX_PROMPT_CHARS:
            return text[:MAX_PROMPT_CHARS] + "\n...（以下省略）"
        return text
