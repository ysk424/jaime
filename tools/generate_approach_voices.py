"""Generate local pre-recorded WAV voice clips for Jaime Approach Assistant using Gemini TTS (Despina).

All generated WAV files are saved under voices/approach/ (Git-ignored & blocked from public tree audit).
"""

from __future__ import annotations

import argparse
import base64
import io
import json
from pathlib import Path
import time
import urllib.error
import urllib.parse
import urllib.request
import wave

import numpy as np

from jaime.approach import VOICE_FILE_SPECS, default_voices_dir
from jaime.gemini import DEFAULT_TTS_MODEL, DEFAULT_VOICE, load_gemini_api_key

# Crisp spoken phrases for Japanese cockpit callouts (no "feet" per Captain preference)
SPOKEN_PHRASES_JA: dict[str, str] = {
    "retry": "もう一度お願いします。",
    "minor_airport": "マイナー飛行場のため、データが不完全です。",
    "papi_high": "高い。",
    "papi_slightly_high": "高め。",
    "papi_ok": "オーケー。",
    "papi_slightly_low": "ひくめ。",
    "papi_low": "低い。",
    "gear_warning": "ギアが出てません。",
    "alt_400": "400",
    "alt_300": "さんびゃく。",
    "alt_200": "200",
    "alt_100": "ひゃく。",
    "alt_50": "ごじゅう。",
    "alt_10": "じゅう。",
    "alt_5": "ご。",
    "warn_speed_250": "一万フィート未満です。250ノット制限に近づいています。",
    "warn_vmo": "最高速度に近づいています。速度に注意してください。",
    "warn_overspeed": "速度超過です。減速してください。",
    "warn_flaps_speed": "フラップ速度に注意してください。",
    "warn_bank": "バンクが深すぎます。",
    "warn_landing_lights": "一万フィート通過。着陸灯がオフです。",
    "warn_taxi_speed": "タキシング速度に注意してください。30ノット制限です。",
    "warn_taxi_landing_light": "タキシング中です。着陸灯をオフにしてください。",
    "warn_beacon_off": "ビーコン、またはストロボがオフです。",
    "warn_g_force": "ジー荷重が高いです。操縦を穏やかにしてください。",
    "warn_landing_lights_approach": "着陸灯がオフです。確認してください。",
    "warn_hard_landing": "ハードランディングです。着陸率に注意してください。",
}

# Optional GPWS-style English altitude numbers (katakana for crisp Japanese voice delivery)
SPOKEN_PHRASES_EN_NUMBERS: dict[str, str] = {
    **SPOKEN_PHRASES_JA,
    "alt_400": "フォーハンドレッド。",
    "alt_300": "スリーハンドレッド。",
    "alt_200": "ツーハンドレッド。",
    "alt_100": "ワンハンドレッド。",
    "alt_50": "フィフティー。",
    "alt_10": "テン。",
    "alt_5": "ファイブ。",
}


def trim_silence(samples: np.ndarray, sr: int, threshold: float = 0.008, pad_ms: float = 20.0) -> np.ndarray:
    """Trim leading and trailing silence so approach callouts play with zero dead-air lag."""
    if samples.size == 0:
        return samples
    mono = samples.mean(axis=1) if samples.ndim == 2 else samples
    active = np.flatnonzero(np.abs(mono) >= threshold)
    if active.size == 0:
        return samples
    pad = int(sr * (pad_ms / 1000.0))
    start = max(0, int(active[0]) - pad)
    end = min(len(mono), int(active[-1]) + pad + 1)
    return samples[start:end]


def synthesize_gemini_tts(
    api_key: str,
    phrase: str,
    *,
    model: str = DEFAULT_TTS_MODEL,
    voice: str = DEFAULT_VOICE,
    timeout_s: float = 30.0,
) -> tuple[np.ndarray, int]:
    """Call Gemini TTS REST API and return (float32 samples, samplerate)."""
    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key="
        + urllib.parse.quote(api_key, safe="")
    )
    prompt_variants = [
        f"航空機の副操縦士として、落ち着いて短く明瞭に次の言葉だけを読み上げてください: {phrase}",
        f"Say clearly and concisely in Japanese: {phrase}",
        phrase,
    ]
    res: dict | None = None
    last_raw: dict | None = None
    for prompt in prompt_variants:
        payload = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "speechConfig": {
                    "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice}}
                },
            },
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            cand_res = json.loads(resp.read().decode("utf-8"))
        last_raw = cand_res
        cands = cand_res.get("candidates") or []
        if cands and "content" in cands[0] and cands[0]["content"].get("parts"):
            res = cand_res
            break
    if res is None:
        raise KeyError(f"TTS応答にaudio contentがありません: {last_raw}")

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


def write_wav_pcm16(path: Path, samples: np.ndarray, sr: int) -> float:
    """Save float32 audio as 16-bit PCM WAV and return duration in seconds."""
    arr = np.asarray(samples, dtype=np.float32)
    ch = arr.shape[1] if arr.ndim == 2 else 1
    pcm16 = np.clip(arr * 32767.0, -32768.0, 32767.0).astype("<i2")
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(ch)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm16.tobytes())
    return len(arr) / float(sr)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate Jaime approach callout WAV files via Gemini TTS.")
    parser.add_argument("--out-dir", type=Path, default=default_voices_dir(), help="出力フォルダ (デフォルト: voices/approach)")
    parser.add_argument("--voice", default=DEFAULT_VOICE, help=f"Gemini TTS ボイス名 (デフォルト: {DEFAULT_VOICE})")
    parser.add_argument("--model", default=DEFAULT_TTS_MODEL, help=f"Gemini TTS モデル (デフォルト: {DEFAULT_TTS_MODEL})")
    parser.add_argument("--en-numbers", action="store_true", help="高度コールを英語読み（フォーハンドレッド/テン/ファイブ等）にする")
    parser.add_argument("--only", default="", help="カンマ区切りで特定キーのみ生成 (例: alt_10,alt_5)")
    parser.add_argument("--force", action="store_true", help="既存のWAVファイルを上書きする")
    args = parser.parse_args(argv)

    api_key = load_gemini_api_key()
    phrases = SPOKEN_PHRASES_EN_NUMBERS if args.en_numbers else SPOKEN_PHRASES_JA
    selected = [k.strip() for k in args.only.split(",") if k.strip()] if args.only else list(VOICE_FILE_SPECS.keys())

    unknown = [k for k in selected if k not in VOICE_FILE_SPECS]
    if unknown:
        print(f"[NG] 不明なキー: {', '.join(unknown)}")
        return 1

    print(f"出力先: {args.out_dir.resolve()} / voice={args.voice} / model={args.model}")
    ok_count = 0
    for idx, key in enumerate(selected, start=1):
        filename, _desc = VOICE_FILE_SPECS[key]
        out_path = args.out_dir / filename
        if out_path.is_file() and not args.force:
            print(f"[{idx:2d}/{len(selected):2d}] SKIP {filename} (既存 / --force で上書き)")
            ok_count += 1
            continue

        phrase = phrases[key]
        last_err: Exception | None = None
        for attempt in range(3):
            try:
                samples, sr = synthesize_gemini_tts(api_key, phrase, model=args.model, voice=args.voice)
                trimmed = trim_silence(samples, sr)
                dur = write_wav_pcm16(out_path, trimmed, sr)
                print(f"[{idx:2d}/{len(selected):2d}] OK   {filename:24s} ({dur:.2f}s) <- {phrase}")
                ok_count += 1
                last_err = None
                break
            except urllib.error.HTTPError as exc:
                body = exc.read().decode("utf-8", errors="replace")[:160]
                last_err = RuntimeError(f"HTTP {exc.code}: {body}")
                if exc.code == 429:
                    time.sleep(15.0 * (attempt + 1))
                    continue
                if exc.code in (500, 503):
                    time.sleep(3.0 * (attempt + 1))
                    continue
                break
            except Exception as exc:
                last_err = exc
                time.sleep(1.5 * (attempt + 1))
        if last_err is not None:
            print(f"[{idx:2d}/{len(selected):2d}] FAIL {filename}: {last_err}")

    print(f"完了: {ok_count}/{len(selected)} ファイル準備OK ({args.out_dir})")
    return 0 if ok_count == len(selected) else 1


if __name__ == "__main__":
    raise SystemExit(main())
