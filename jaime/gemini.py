"""Shared Gemini API configuration, key loading, speech cleanup, and REST helpers."""

from __future__ import annotations

import json
import os
import re
from typing import Any
import urllib.parse
import urllib.request
import winreg

DEFAULT_CHAT_MODEL = "gemini-flash-latest"
DEFAULT_TTS_MODEL = "gemini-2.5-flash-preview-tts"
DEFAULT_VOICE = "Despina"


def load_gemini_api_key() -> str:
    """Load GEMINI_API_KEY from Windows HKCU\\Environment or process environment."""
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


def clean_for_speech(text: str) -> str:
    """Strip markdown artifacts and normalize whitespace for spoken output."""
    cleaned = re.sub(r"[*`#_]+", "", text)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def post_generate_content(
    api_key: str,
    model: str,
    payload: dict[str, Any],
    *,
    timeout_s: float = 20.0,
) -> dict[str, Any]:
    """POST a generateContent request to the Gemini REST API and return parsed JSON."""
    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key="
        + urllib.parse.quote(api_key, safe="")
    )
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        return json.loads(resp.read().decode("utf-8"))


def extract_response_text(response: dict[str, Any], *, sep: str = "") -> str:
    """Join text parts from the first candidate in a Gemini generateContent response."""
    parts = response.get("candidates", [{}])[0].get("content", {}).get("parts", [])
    return sep.join(p.get("text", "") for p in parts if p.get("text"))
