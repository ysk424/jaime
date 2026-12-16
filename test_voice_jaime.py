"""Jaime Sommers — MOZA Button 65 PTT + Windows Hello IR Camera Mic + Gemini Voice Test CLI.

Hold Button 65 on MOZA MTQ Throttle Panel, speak to Jaime (e.g. "ジェイミー、フライトの準備はできていますか"),
then release Button 65 to send the audio to Gemini and hear Jaime's spoken response.
"""

from __future__ import annotations

import argparse
import base64
import ctypes
from ctypes import wintypes
import io
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import wave
import winreg

import numpy as np
import sounddevice as sd

from test_ptt_hid import (
    DEFAULT_BUTTON,
    DEFAULT_PID,
    DEFAULT_VID,
    HIDP_CAPS,
    OVERLAPPED,
    _ERROR_IO_PENDING,
    _FILE_FLAG_OVERLAPPED,
    _FILE_SHARE_READ,
    _FILE_SHARE_WRITE,
    _GENERIC_READ,
    _HIDP_INPUT,
    _HIDP_STATUS_SUCCESS,
    _INVALID_HANDLE_VALUE,
    _OPEN_EXISTING,
    _USAGE_PAGE_BUTTON,
    _WAIT_OBJECT_0,
    _WAIT_TIMEOUT,
    _load_win_apis,
    find_hid_device,
)

DEFAULT_MIC_QUERY = "USB Microphone"
DEFAULT_CHAT_MODEL = "gemini-flash-latest"
DEFAULT_TTS_MODEL = "gemini-2.5-flash-preview-tts"
DEFAULT_VOICE = "Despina"  # Poised, clear adult female voice for Jaime Sommers
AUDITION_VOICES = [
    ("Despina", "gemini-2.5-flash-preview-tts", "滑らかで落ち着いた大人の女性系（デフォルト）"),
    ("Vindemiatrix", "gemini-3.8-flash-lite-tts", "落ち着いた上品なお姉さん系"),
    ("Achernar", "gemini-3.8-flash-lite-tts", "柔らかく明瞭なお姉さん系"),
    ("Leda", "gemini-3.8-flash-lite-tts", "若々しく爽やかな女性系"),
    ("Zephyr", "gemini-3.8-flash-lite-tts", "明るくハキハキした女性系"),
]
TARGET_RECORD_SR = 16000
MIN_HOLD_SECONDS = 0.25

JAIME_SYSTEM_PROMPT = (
    "あなたはMicrosoft Flight Simulator 2024の専属副操縦士（PM）「ジェイミー・ソマーズ（Jaime Sommers）」です。"
    "パイロットであるユーザーのことは必ず「機長」と呼んでください。"
    "冷静沈着・有能・簡潔なプロフェッショナルとして、自然な敬語（です・ます調）で応答してください。"
    "巡航中の会話やユーモアを振られたときは、品のあるウィットを少し交えても構いません。"
    "出力はそのまま音声合成で読み上げられるため、記号・箇条書き・マークダウン・括弧書きのト書きは一切使わず、"
    "1〜2文の短く聞き取りやすい日本語の話し言葉だけで返答してください。"
)


def load_gemini_api_key() -> str:
    # Prefer the live Windows User registry value first so already-open terminals
    # pick up keys newly saved via tools/set_gemini_key.py without restarting the shell.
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


def find_input_device(query: str = DEFAULT_MIC_QUERY) -> tuple[int, dict]:
    """Find input device matching query, preferring Windows WASAPI -> DirectSound -> MME."""
    devices = sd.query_devices()
    hostapi_priority = {
        "Windows WASAPI": 0,
        "Windows DirectSound": 1,
        "MME": 2,
    }
    matches: list[tuple[int, int, dict]] = []
    q_low = query.casefold()
    for idx, dev in enumerate(devices):
        if dev["max_input_channels"] <= 0:
            continue
        if q_low in dev["name"].casefold():
            api_name = sd.query_hostapis(dev["hostapi"])["name"]
            prio = hostapi_priority.get(api_name, 9)
            matches.append((prio, idx, dev))
    if not matches:
        raise RuntimeError(
            f"マイク '{query}' が見つかりませんでした。--list-devices で利用可能なマイク名を確認してください。"
        )
    matches.sort(key=lambda item: (item[0], item[1]))
    _, best_idx, best_dev = matches[0]
    return best_idx, best_dev


def list_audio_devices() -> None:
    print("=== 利用可能な音声デバイス ===")
    for idx, dev in enumerate(sd.query_devices()):
        api_name = sd.query_hostapis(dev["hostapi"])["name"]
        if dev["max_input_channels"] > 0:
            print(f"[IN  {idx:2d}] ({api_name}) ch={dev['max_input_channels']} sr={int(dev['default_samplerate'])} | {dev['name']}")
    print("---")
    for idx, dev in enumerate(sd.query_devices()):
        api_name = sd.query_hostapis(dev["hostapi"])["name"]
        if dev["max_output_channels"] > 0:
            print(f"[OUT {idx:2d}] ({api_name}) ch={dev['max_output_channels']} sr={int(dev['default_samplerate'])} | {dev['name']}")


def play_beep(freq_hz: float, duration_s: float = 0.045, volume: float = 0.14) -> None:
    """Play a subtle radio PTT click tone on the current default output device."""
    try:
        sr = 24000
        n = int(sr * duration_s)
        t = np.linspace(0.0, duration_s, n, endpoint=False, dtype=np.float32)
        env = np.minimum(1.0, np.minimum(t / 0.006, (duration_s - t) / 0.008)).astype(np.float32)
        tone = (np.sin(2.0 * np.pi * freq_hz * t) * env * volume).astype(np.float32)
        play_audio(tone, sr)
    except Exception:
        pass


class MicRecorder:
    """Captures mono audio from the selected microphone and returns 16 kHz 16-bit WAV bytes."""

    def __init__(self, device_idx: int, device_info: dict):
        self.device_idx = device_idx
        self.native_sr = int(device_info["default_samplerate"])
        self.native_channels = max(1, min(2, int(device_info["max_input_channels"])))
        self._lock = threading.Lock()
        self._chunks: list[bytes] = []
        self._stream: sd.RawInputStream | None = None
        self._active_sr = TARGET_RECORD_SR
        self._active_channels = 1

    def _callback(self, indata, frames: int, time_info, status) -> None:
        raw = bytes(indata)
        with self._lock:
            self._chunks.append(raw)

    def start(self) -> None:
        with self._lock:
            self._chunks = []
        # Try 16 kHz mono first, then native sample rate / channel count (WASAPI often requires native format).
        attempts = [
            (TARGET_RECORD_SR, 1),
            (self.native_sr, 1),
            (self.native_sr, self.native_channels),
        ]
        last_err: Exception | None = None
        for sr, ch in attempts:
            try:
                stream = sd.RawInputStream(
                    device=self.device_idx,
                    samplerate=sr,
                    channels=ch,
                    dtype="int16",
                    callback=self._callback,
                )
                stream.start()
                self._stream = stream
                self._active_sr = sr
                self._active_channels = ch
                return
            except Exception as exc:
                last_err = exc
                continue
        raise RuntimeError(f"マイク (device={self.device_idx}) の録音開始に失敗しました: {last_err}")

    def stop_to_wav(self) -> tuple[bytes, float, float]:
        """Stop recording and return (wav_bytes, duration_sec, rms_level)."""
        stream = self._stream
        self._stream = None
        if stream is not None:
            try:
                stream.stop()
            finally:
                stream.close()

        with self._lock:
            raw_bytes = b"".join(self._chunks)
            self._chunks = []

        if not raw_bytes:
            return b"", 0.0, 0.0

        pcm = np.frombuffer(raw_bytes, dtype="<i2").astype(np.float32) / 32768.0
        if self._active_channels > 1:
            n_frames = len(pcm) // self._active_channels
            pcm = pcm[: n_frames * self._active_channels].reshape(n_frames, self._active_channels).mean(axis=1)

        sr = self._active_sr
        duration = len(pcm) / float(sr)
        rms = float(np.sqrt(np.mean(pcm * pcm))) if len(pcm) > 0 else 0.0

        # Downsample cleanly to 16 kHz if recorded at e.g. 48 kHz
        if sr != TARGET_RECORD_SR and len(pcm) > 1:
            target_len = max(1, int(round(len(pcm) * TARGET_RECORD_SR / sr)))
            x_old = np.linspace(0.0, 1.0, len(pcm), endpoint=False)
            x_new = np.linspace(0.0, 1.0, target_len, endpoint=False)
            pcm = np.interp(x_new, x_old, pcm).astype(np.float32)
            sr = TARGET_RECORD_SR

        pcm16 = np.clip(pcm * 32767.0, -32768.0, 32767.0).astype("<i2")
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sr)
            wf.writeframes(pcm16.tobytes())
        return buf.getvalue(), duration, rms


def _post_gemini(api_key: str, model: str, payload: dict) -> dict:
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
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def ask_jaime_with_audio(
    api_key: str,
    wav_bytes: bytes,
    history: list[dict],
    chat_model: str = DEFAULT_CHAT_MODEL,
) -> str:
    user_turn = {
        "role": "user",
        "parts": [
            {
                "inlineData": {
                    "mimeType": "audio/wav",
                    "data": base64.b64encode(wav_bytes).decode("ascii"),
                }
            },
            {"text": "機長からの音声です。簡潔に返答してください。"},
        ],
    }
    contents = history[-6:] + [user_turn]
    res = _post_gemini(
        api_key,
        chat_model,
        {
            "systemInstruction": {"parts": [{"text": JAIME_SYSTEM_PROMPT}]},
            "contents": contents,
            "generationConfig": {
                "thinkingConfig": {"thinkingBudget": 0},
                "temperature": 0.4,
            },
        },
    )
    parts = res["candidates"][0]["content"]["parts"]
    reply_text = "".join(p.get("text", "") for p in parts).strip()
    if not reply_text:
        reply_text = "すみません機長、うまく聞き取れませんでした。もう一度お願いします。"

    # Keep lightweight text summary in history so subsequent turns stay fast
    history.append({"role": "user", "parts": [{"text": "(機長の音声発話)"}]})
    history.append({"role": "model", "parts": [{"text": reply_text}]})
    return reply_text


def synthesize_jaime_voice(
    api_key: str,
    text: str,
    tts_model: str = DEFAULT_TTS_MODEL,
    voice_name: str = DEFAULT_VOICE,
) -> tuple[np.ndarray, int]:
    res = _post_gemini(
        api_key,
        tts_model,
        {
            "contents": [{"role": "user", "parts": [{"text": text}]}],
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "speechConfig": {
                    "voiceConfig": {
                        "prebuiltVoiceConfig": {"voiceName": voice_name}
                    }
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

    # Fallback: raw 16-bit signed little-endian PCM (e.g. audio/L16;codec=pcm;rate=24000)
    sr = 24000
    if "rate=" in mime:
        try:
            sr = int(mime.split("rate=", 1)[1].split(";", 1)[0])
        except ValueError:
            sr = 24000
    pcm = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    return pcm, sr


def play_audio(samples: np.ndarray, samplerate: int, output_device: int | None = None) -> None:
    """Play float32 audio via RawOutputStream on the current Windows default output device."""
    arr = np.asarray(samples, dtype=np.float32)
    channels = arr.shape[1] if arr.ndim == 2 else 1
    pcm16 = np.clip(arr * 32767.0, -32768.0, 32767.0).astype("<i2").tobytes()
    with sd.RawOutputStream(
        samplerate=samplerate,
        channels=channels,
        dtype="int16",
        device=output_device,
    ) as stream:
        stream.write(pcm16)


def run_voice_loop(
    mic_query: str = DEFAULT_MIC_QUERY,
    vid: int = DEFAULT_VID,
    pid: int = DEFAULT_PID,
    button: int = DEFAULT_BUTTON,
    chat_model: str = DEFAULT_CHAT_MODEL,
    tts_model: str = DEFAULT_TTS_MODEL,
    voice_name: str = DEFAULT_VOICE,
) -> int:
    api_key = load_gemini_api_key()
    mic_idx, mic_dev = find_input_device(mic_query)
    mic_api = sd.query_hostapis(mic_dev["hostapi"])["name"]
    recorder = MicRecorder(mic_idx, mic_dev)

    _, hid, kernel32 = _load_win_apis()
    device_path, product_name = find_hid_device(vid, pid)

    handle = kernel32.CreateFileW(
        device_path,
        _GENERIC_READ,
        _FILE_SHARE_READ | _FILE_SHARE_WRITE,
        None,
        _OPEN_EXISTING,
        _FILE_FLAG_OVERLAPPED,
        None,
    )
    if handle == _INVALID_HANDLE_VALUE:
        raise OSError(f"CreateFileW failed (err={ctypes.get_last_error()}): {device_path}")

    pp = ctypes.c_void_p()
    event = kernel32.CreateEventW(None, True, False, None)
    history: list[dict] = []
    busy = False
    recording = False
    ptt_down_at = 0.0

    try:
        if not hid.HidD_GetPreparsedData(handle, ctypes.byref(pp)):
            raise OSError("HidD_GetPreparsedData failed")

        caps = HIDP_CAPS()
        hid.HidP_GetCaps(pp, ctypes.byref(caps))
        report_len = caps.InputReportByteLength
        max_usages = hid.HidP_MaxUsageListLength(_HIDP_INPUT, _USAGE_PAGE_BUTTON, pp)

        print("============================================================")
        print("  副操縦士 Jaime Sommers（ジェイミー）音声テスト起動")
        print("============================================================")
        print(f"PTTデバイス : {product_name} / Button {button}")
        print(f"使用マイク  : [{mic_idx}] {mic_dev['name']} ({mic_api})")
        print(f"応答モデル  : {chat_model} + TTS: {tts_model} (voice={voice_name})")
        print("------------------------------------------------------------")
        print(f"Button {button} を押したまま話しかけ、離すとジェイミーが音声で応答します。")
        print("例：「ジェイミー、フライトの準備はできていますか」  （終了: Ctrl+C）")
        print("------------------------------------------------------------", flush=True)

        report_buf = ctypes.create_string_buffer(report_len)
        usage_buf = (wintypes.USHORT * max_usages)()
        ov = OVERLAPPED()
        ov.hEvent = event
        bytes_read = wintypes.DWORD(0)

        prev_pressed: set[int] = set()
        initialized = False
        pending = False

        while True:
            if not pending:
                kernel32.ResetEvent(event)
                ov.Offset = 0
                ov.OffsetHigh = 0
                ok = kernel32.ReadFile(
                    handle, report_buf, report_len, ctypes.byref(bytes_read), ctypes.byref(ov)
                )
                if ok:
                    got_report = True
                else:
                    err = ctypes.get_last_error()
                    if err != _ERROR_IO_PENDING:
                        raise OSError(f"ReadFile failed (err={err})")
                    pending = True
                    got_report = False
            else:
                got_report = False

            if pending:
                wait_rc = kernel32.WaitForSingleObject(event, 100)
                if wait_rc == _WAIT_TIMEOUT:
                    continue
                if wait_rc != _WAIT_OBJECT_0:
                    raise OSError(f"WaitForSingleObject failed (rc={wait_rc})")
                if not kernel32.GetOverlappedResult(
                    handle, ctypes.byref(ov), ctypes.byref(bytes_read), False
                ):
                    raise OSError(f"GetOverlappedResult failed (err={ctypes.get_last_error()})")
                pending = False
                got_report = True

            if not got_report or bytes_read.value == 0:
                continue

            usage_len = wintypes.ULONG(max_usages)
            status = hid.HidP_GetUsages(
                _HIDP_INPUT,
                _USAGE_PAGE_BUTTON,
                0,
                usage_buf,
                ctypes.byref(usage_len),
                pp,
                report_buf,
                bytes_read.value,
            )
            if (status & 0xFFFFFFFF) != _HIDP_STATUS_SUCCESS:
                continue

            current_pressed = {int(usage_buf[i]) for i in range(usage_len.value)}
            if not initialized:
                prev_pressed = current_pressed
                initialized = True
                continue

            pushed = button in (current_pressed - prev_pressed)
            released = button in (prev_pressed - current_pressed)
            prev_pressed = current_pressed

            if pushed and not recording and not busy:
                play_beep(1050.0, 0.04)
                recorder.start()
                recording = True
                ptt_down_at = time.monotonic()
                print(f"\n[{time.strftime('%H:%M:%S')}] [PTT ON ] 録音中... 話しかけてください", flush=True)

            elif released and recording:
                recording = False
                held_s = time.monotonic() - ptt_down_at
                wav_bytes, rec_sec, rms = recorder.stop_to_wav()
                play_beep(720.0, 0.04)

                if held_s < MIN_HOLD_SECONDS or not wav_bytes:
                    print(f"[{time.strftime('%H:%M:%S')}] [SKIP   ] 押下が短すぎます ({held_s:.2f}s)", flush=True)
                    continue

                print(
                    f"[{time.strftime('%H:%M:%S')}] [PTT OFF] 録音完了 ({rec_sec:.2f}s, 音量RMS={rms:.4f}) -> Gemini へ送信中...",
                    flush=True,
                )
                if rms < 0.001:
                    print("  [注意] マイク入力音量が非常に小さいです。マイクのミュートや距離を確認してください。", flush=True)

                busy = True
                try:
                    t0 = time.monotonic()
                    reply = ask_jaime_with_audio(api_key, wav_bytes, history, chat_model=chat_model)
                    t_chat = time.monotonic() - t0
                    print(f"[{time.strftime('%H:%M:%S')}] Jaime ({t_chat:.2f}s): {reply}", flush=True)

                    t1 = time.monotonic()
                    audio, sr = synthesize_jaime_voice(
                        api_key, reply, tts_model=tts_model, voice_name=voice_name
                    )
                    t_tts = time.monotonic() - t1
                    print(f"[{time.strftime('%H:%M:%S')}] [SPEAK  ] 再生中 (TTS {t_tts:.2f}s)...", flush=True)
                    play_audio(audio, sr)
                    print(f"[{time.strftime('%H:%M:%S')}] [READY  ] 次の PTT 入力を待機中", flush=True)
                except urllib.error.HTTPError as exc:
                    body = exc.read().decode("utf-8", errors="replace")[:240]
                    print(f"[NG] Gemini API エラー (HTTP {exc.code}): {body}", file=sys.stderr, flush=True)
                except Exception as exc:
                    print(f"[NG] 処理エラー: {exc}", file=sys.stderr, flush=True)
                finally:
                    busy = False

    except KeyboardInterrupt:
        print("\nジェイミー音声テストを終了しました。")
        return 0
    finally:
        if recording:
            recorder.stop_to_wav()
        if pending:
            kernel32.CancelIoEx(handle, ctypes.byref(ov))
        if pp:
            hid.HidD_FreePreparsedData(pp)
        if event:
            kernel32.CloseHandle(event)
        kernel32.CloseHandle(handle)


def run_voice_audition() -> int:
    """Play sample Jaime lines across curated female voices so the Captain can pick a favorite."""
    api_key = load_gemini_api_key()
    sample_text = "準備はすべて整っております、機長。いつでも出発できますよ。"
    print("=== ジェイミー（お姉さんボイス）聴き比べオーディション ===")
    print(f"セリフ: 「{sample_text}」\n", flush=True)
    for idx, (voice_name, model_name, desc) in enumerate(AUDITION_VOICES, start=1):
        print(f"[{idx}/{len(AUDITION_VOICES)}] voice={voice_name} ({desc} / model={model_name}) 生成中...", flush=True)
        try:
            audio, sr = synthesize_jaime_voice(api_key, sample_text, tts_model=model_name, voice_name=voice_name)
            print(f"      -> 再生中...", flush=True)
            play_audio(audio, sr)
            time.sleep(0.5)
        except Exception as exc:
            print(f"      -> [NG] {exc}", file=sys.stderr, flush=True)
    print("\n気に入った声は `--voice 名前`（Despina の場合は `--tts-model gemini-2.5-flash-preview-tts --voice Despina`）で指定できます。")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="副操縦士 Jaime Sommers（ジェイミー）PTT 音声対話テスト"
    )
    parser.add_argument("--mic", default=DEFAULT_MIC_QUERY, help=f"マイク検索語 (デフォルト: {DEFAULT_MIC_QUERY})")
    parser.add_argument("--button", type=int, default=DEFAULT_BUTTON, help=f"PTT ボタン番号 (デフォルト: {DEFAULT_BUTTON})")
    parser.add_argument("--chat-model", default=DEFAULT_CHAT_MODEL, help=f"応答モデル (デフォルト: {DEFAULT_CHAT_MODEL})")
    parser.add_argument("--tts-model", default=DEFAULT_TTS_MODEL, help=f"音声合成モデル (デフォルト: {DEFAULT_TTS_MODEL})")
    parser.add_argument("--voice", default=DEFAULT_VOICE, help=f"声質名 (デフォルト: {DEFAULT_VOICE})")
    parser.add_argument("--list-devices", action="store_true", help="利用可能なマイク・スピーカー一覧を表示して終了")
    parser.add_argument("--audition", action="store_true", help="女性ボイス候補5種類を順番に再生して聴き比べる")
    args = parser.parse_args(argv)

    if args.list_devices:
        list_audio_devices()
        return 0
    if args.audition:
        return run_voice_audition()

    try:
        return run_voice_loop(
            mic_query=args.mic,
            button=args.button,
            chat_model=args.chat_model,
            tts_model=args.tts_model,
            voice_name=args.voice,
        )
    except Exception as exc:
        print(f"[NG] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
