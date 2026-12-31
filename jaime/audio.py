"""Audio capture (Windows Hello IR Camera mic) and shared-mode playback (Virtual Desktop / PC)."""

from __future__ import annotations

from collections import deque
import io
import threading
import time
import wave

import numpy as np
import sounddevice as sd

DEFAULT_MIC_QUERY = "USB Microphone"
TARGET_RECORD_SR = 16000
PRE_ROLL_SECONDS = 0.20
POST_ROLL_SECONDS = 0.15
SILENCE_PAD_SECONDS = 0.15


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


class StreamingPcmPlayer:
    """Streams raw 16-bit mono PCM chunks directly to the current default speaker with minimal latency."""

    def __init__(self, samplerate: int = 24000, output_device: int | None = None):
        self.samplerate = samplerate
        self.output_device = output_device
        self._stream: sd.RawOutputStream | None = None
        self._bytes_written = 0

    def write(self, pcm16_bytes: bytes) -> None:
        if not pcm16_bytes:
            return
        if self._stream is None:
            self._stream = sd.RawOutputStream(
                samplerate=self.samplerate,
                channels=1,
                dtype="int16",
                device=self.output_device,
            )
            self._stream.start()
        self._stream.write(pcm16_bytes)
        self._bytes_written += len(pcm16_bytes)

    def close(self) -> None:
        if self._stream is not None:
            try:
                self._stream.stop()
            finally:
                self._stream.close()
                self._stream = None

    @property
    def bytes_written(self) -> int:
        return self._bytes_written

    def __enter__(self) -> StreamingPcmPlayer:
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()


def play_beep(freq_hz: float, duration_s: float = 0.04, volume: float = 0.14, blocking: bool = False) -> None:
    """Play a subtle radio PTT click tone on the current default output device (non-blocking by default)."""
    def _worker() -> None:
        try:
            sr = 24000
            n = int(sr * duration_s)
            t = np.linspace(0.0, duration_s, n, endpoint=False, dtype=np.float32)
            env = np.minimum(1.0, np.minimum(t / 0.006, (duration_s - t) / 0.008)).astype(np.float32)
            tone = (np.sin(2.0 * np.pi * freq_hz * t) * env * volume).astype(np.float32)
            play_audio(tone, sr)
        except Exception:
            pass

    if blocking:
        _worker()
    else:
        threading.Thread(target=_worker, name="jaime-beep", daemon=True).start()


class MicRecorder:
    """Always-ready ring-buffered mic recorder with zero-latency PTT capture, pre-roll, and post-roll.

    Keeps the input stream warm in shared mode so even ultra-short commands like 'チェック' or 'OK'
    never lose their opening or trailing syllables.
    """

    def __init__(
        self,
        device_idx: int,
        device_info: dict,
        pre_roll_s: float = PRE_ROLL_SECONDS,
        post_roll_s: float = POST_ROLL_SECONDS,
        silence_pad_s: float = SILENCE_PAD_SECONDS,
    ):
        self.device_idx = device_idx
        self.native_sr = int(device_info["default_samplerate"])
        self.native_channels = max(1, min(2, int(device_info["max_input_channels"])))
        self.pre_roll_s = max(0.0, pre_roll_s)
        self.post_roll_s = max(0.0, post_roll_s)
        self.silence_pad_s = max(0.0, silence_pad_s)

        self._lock = threading.Lock()
        self._pre_roll: deque[bytes] = deque()
        self._pre_roll_bytes = 0
        self._max_pre_roll_bytes = 0
        self._recording = False
        self._chunks: list[bytes] = []
        self._stream: sd.RawInputStream | None = None
        self._active_sr = TARGET_RECORD_SR
        self._active_channels = 1
        self._last_callback_at = 0.0

    def _callback(self, indata, frames: int, time_info, status) -> None:
        raw = bytes(indata)
        with self._lock:
            self._last_callback_at = time.monotonic()
            if self._recording:
                self._chunks.append(raw)
            elif self._max_pre_roll_bytes > 0:
                self._pre_roll.append(raw)
                self._pre_roll_bytes += len(raw)
                while self._pre_roll_bytes > self._max_pre_roll_bytes and len(self._pre_roll) > 1:
                    old = self._pre_roll.popleft()
                    self._pre_roll_bytes -= len(old)

    def open_stream(self) -> None:
        """Open and keep the microphone stream warm so PTT capture starts with 0ms latency."""
        if self._stream is not None:
            return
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
                bytes_per_sec = sr * ch * 2
                with self._lock:
                    self._max_pre_roll_bytes = int(bytes_per_sec * self.pre_roll_s)
                    self._pre_roll.clear()
                    self._pre_roll_bytes = 0
                return
            except Exception as exc:
                last_err = exc
                continue
        raise RuntimeError(f"マイク (device={self.device_idx}) のストリーム開始に失敗しました: {last_err}")

    def close(self) -> None:
        stream = self._stream
        self._stream = None
        with self._lock:
            self._recording = False
            self._chunks = []
            self._pre_roll.clear()
            self._pre_roll_bytes = 0
        if stream is not None:
            try:
                stream.stop()
            finally:
                stream.close()

    def _is_stream_healthy(self) -> bool:
        stream = self._stream
        if stream is None:
            return False
        try:
            return bool(stream.active)
        except Exception:
            return False

    def reopen_stream(self) -> None:
        """Close and reopen the microphone input stream after a device glitch."""
        self.close()
        self.open_stream()

    def start(self) -> None:
        if not self._is_stream_healthy():
            self.reopen_stream()
        with self._lock:
            # Seed recording with pre-roll buffer so opening syllables ("チェッ...") are never clipped
            self._chunks = list(self._pre_roll)
            self._pre_roll.clear()
            self._pre_roll_bytes = 0
            self._recording = True

    def stop_to_wav(self) -> tuple[bytes, float, float]:
        if self.post_roll_s > 0 and self._recording:
            # Capture trailing syllables ("...ク") briefly after button release
            time.sleep(self.post_roll_s)

        with self._lock:
            self._recording = False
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

        if sr != TARGET_RECORD_SR and len(pcm) > 1:
            target_len = max(1, int(round(len(pcm) * TARGET_RECORD_SR / sr)))
            x_old = np.linspace(0.0, 1.0, len(pcm), endpoint=False)
            x_new = np.linspace(0.0, 1.0, target_len, endpoint=False)
            pcm = np.interp(x_new, x_old, pcm).astype(np.float32)
            sr = TARGET_RECORD_SR

        if self.silence_pad_s > 0:
            pad_samples = int(sr * self.silence_pad_s)
            pad = np.zeros(pad_samples, dtype=np.float32)
            pcm = np.concatenate([pad, pcm, pad])

        pcm16 = np.clip(pcm * 32767.0, -32768.0, 32767.0).astype("<i2")
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sr)
            wf.writeframes(pcm16.tobytes())
        return buf.getvalue(), duration, rms
