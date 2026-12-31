"""PC-12 Approach Assistant: 3.0 deg virtual PAPI (5-level), auto height callouts, and 500ft gear warning."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
import math
from pathlib import Path
import queue
import re
import threading
import time
import wave

import numpy as np

from .airports import AirportDatabase, AirportRecord, RunwayDatabase, RunwayEndRecord, normalize_runway_ident
from .audio import play_audio
from .flight_plan import FlightPlan
from .telemetry import TelemetryMonitor, TelemetrySnapshot

# Pilatus PC-12 NGX measured static CG-to-wheel height (~5.46 ft in MSFS 2024)
PC12_GEAR_HEIGHT_FT = 5.5
# Cessna 172 Skyhawk G1000 estimated static CG-to-wheel height (fallback; alt_agl_minus_cg takes priority)
C172_GEAR_HEIGHT_FT = 3.5

# Fixed 3.0 deg PAPI glide path (standard 4-light PAPI angular bands around 3.0 deg)
DEFAULT_GLIDE_PATH_DEG = 3.0
PAPI_HIGH_DEG = 3.50
PAPI_SLIGHTLY_HIGH_DEG = 3.17
PAPI_SLIGHTLY_LOW_DEG = 2.83
PAPI_LOW_DEG = 2.50
PAPI_HYSTERESIS_DEG = 0.05

# Aiming point (PAPI ground reference) is normally ~300 m (~984 ft) beyond threshold
PAPI_AIMING_OFFSET_FT = 984.0
DEFAULT_ESTIMATED_RUNWAY_LENGTH_FT = 3000.0
FEET_PER_METER = 3.280839895
FEET_PER_NM = 6076.115485564
METERS_PER_DEG_LAT = 111_132.92

# Auto altitude callout milestones (feet above runway / wheel AGL; spoken without "feet")
ALTITUDE_CALLOUTS_FT: tuple[int, ...] = (400, 300, 200, 100, 50, 10, 5)
GEAR_CHECK_ALT_FT = 500
PAPI_MIN_ALT_FT = 100.0
PAPI_MAX_DIST_NM = 15.0
PAPI_MIN_DIST_FT = 150.0
MAX_APPROACH_START_DIST_NM = 100.0
TOUCHDOWN_CONFIRM_SECONDS = 1.2
APPROACH_POLL_INTERVAL_S = 0.10


class PapiStatus(str, Enum):
    HIGH = "papi_high"
    SLIGHTLY_HIGH = "papi_slightly_high"
    OK = "papi_ok"
    SLIGHTLY_LOW = "papi_slightly_low"
    LOW = "papi_low"


PAPI_LABELS_JA: dict[PapiStatus, str] = {
    PapiStatus.HIGH: "高い",
    PapiStatus.SLIGHTLY_HIGH: "高め",
    PapiStatus.OK: "OK",
    PapiStatus.SLIGHTLY_LOW: "低め",
    PapiStatus.LOW: "低い",
}

VOICE_FILE_SPECS: dict[str, tuple[str, str]] = {
    "retry": ("retry.wav", "もう一度お願いします"),
    "minor_airport": ("minor_airport.wav", "マイナー飛行場のためデーターが不完全です"),
    "papi_high": ("papi_high.wav", "高い"),
    "papi_slightly_high": ("papi_slightly_high.wav", "高め"),
    "papi_ok": ("papi_ok.wav", "OK"),
    "papi_slightly_low": ("papi_slightly_low.wav", "低め"),
    "papi_low": ("papi_low.wav", "低い"),
    "gear_warning": ("gear_warning.wav", "ギアがでてません"),
    "alt_400": ("alt_400.wav", "400"),
    "alt_300": ("alt_300.wav", "300"),
    "alt_200": ("alt_200.wav", "200"),
    "alt_100": ("alt_100.wav", "100"),
    "alt_50": ("alt_50.wav", "50"),
    "alt_10": ("alt_10.wav", "10"),
    "alt_5": ("alt_5.wav", "5"),
    "warn_speed_250": ("warn_speed_250.wav", "1万フィート未満です。250ノット制限に近づいています"),
    "warn_vmo": ("warn_vmo.wav", "最高速度に近づいています。速度に注意してください"),
    "warn_overspeed": ("warn_overspeed.wav", "速度超過です。減速してください"),
    "warn_flaps_speed": ("warn_flaps_speed.wav", "フラップ速度に注意してください"),
    "warn_bank": ("warn_bank.wav", "バンクが深すぎます"),
    "warn_landing_lights": ("warn_landing_lights.wav", "1万フィート通過。着陸灯がオフです"),
    "warn_taxi_speed": ("warn_taxi_speed.wav", "タキシング速度に注意してください。30ノット制限です"),
    "warn_taxi_landing_light": ("warn_taxi_landing_light.wav", "タキシング中です。着陸灯をオフにしてください"),
    "warn_beacon_off": ("warn_beacon_off.wav", "ビーコン、またはストロボがオフです"),
    "warn_g_force": ("warn_g_force.wav", "G荷重が高いです。操縦を穏やかにしてください"),
    "warn_landing_lights_approach": ("warn_landing_lights_approach.wav", "着陸灯がオフです。確認してください"),
    "warn_hard_landing": ("warn_hard_landing.wav", "ハードランディングです。着陸率に注意してください"),
}


def default_voices_dir() -> Path:
    return Path("voices") / "approach"


def offset_latlon_ft(lat_deg: float, lon_deg: float, bearing_true_deg: float, distance_ft: float) -> tuple[float, float]:
    """Move (lat_deg, lon_deg) along bearing_true_deg by distance_ft on local tangent plane."""
    dist_m = distance_ft / FEET_PER_METER
    rad = math.radians(bearing_true_deg)
    north_m = dist_m * math.cos(rad)
    east_m = dist_m * math.sin(rad)
    dlat = north_m / METERS_PER_DEG_LAT
    cos_lat = max(0.01, math.cos(math.radians(lat_deg)))
    dlon = east_m / (METERS_PER_DEG_LAT * cos_lat)
    return (lat_deg + dlat, lon_deg + dlon)


def local_runway_frame_ft(
    aircraft_lat: float,
    aircraft_lon: float,
    ref_lat: float,
    ref_lon: float,
    runway_heading_true_deg: float,
) -> tuple[float, float]:
    """Compute (along_track_before_ref_ft, cross_track_right_ft) relative to a runway reference point.

    along_track_before_ref_ft > 0 means the aircraft is still on the approach side (before ref point).
    """
    cos_lat = max(0.01, math.cos(math.radians(ref_lat)))
    dlat = aircraft_lat - ref_lat
    dlon = ((aircraft_lon - ref_lon + 180.0) % 360.0) - 180.0
    north_ft = dlat * METERS_PER_DEG_LAT * FEET_PER_METER
    east_ft = dlon * METERS_PER_DEG_LAT * cos_lat * FEET_PER_METER

    hdg_rad = math.radians(runway_heading_true_deg)
    # Unit vector along landing direction (threshold -> down runway)
    runway_n = math.cos(hdg_rad)
    runway_e = math.sin(hdg_rad)
    # Approach side is opposite the landing direction
    along_before_ft = -(north_ft * runway_n + east_ft * runway_e)
    # Cross-track positive to the right of landing direction
    cross_right_ft = -north_ft * runway_e + east_ft * runway_n
    return (along_before_ft, cross_right_ft)


def classify_papi_angle(angle_deg: float, prev: PapiStatus | None = None) -> PapiStatus:
    """Classify glide path angle (degrees) into 5 PAPI states around 3.0 deg with light hysteresis."""
    h = PAPI_HYSTERESIS_DEG if prev is not None else 0.0

    # Apply hysteresis bias favoring the previous state to prevent rapid chatter on boundaries
    t_high = PAPI_HIGH_DEG - h if prev == PapiStatus.HIGH else (PAPI_HIGH_DEG + h if prev == PapiStatus.SLIGHTLY_HIGH else PAPI_HIGH_DEG)
    t_shigh = (
        PAPI_SLIGHTLY_HIGH_DEG - h
        if prev == PapiStatus.SLIGHTLY_HIGH
        else (PAPI_SLIGHTLY_HIGH_DEG + h if prev == PapiStatus.OK else PAPI_SLIGHTLY_HIGH_DEG)
    )
    t_slow = (
        PAPI_SLIGHTLY_LOW_DEG + h
        if prev == PapiStatus.SLIGHTLY_LOW
        else (PAPI_SLIGHTLY_LOW_DEG - h if prev == PapiStatus.OK else PAPI_SLIGHTLY_LOW_DEG)
    )
    t_low = PAPI_LOW_DEG + h if prev == PapiStatus.LOW else (PAPI_LOW_DEG - h if prev == PapiStatus.SLIGHTLY_LOW else PAPI_LOW_DEG)

    if angle_deg > t_high:
        return PapiStatus.HIGH
    if angle_deg > t_shigh:
        return PapiStatus.SLIGHTLY_HIGH
    if angle_deg >= t_slow:
        return PapiStatus.OK
    if angle_deg >= t_low:
        return PapiStatus.SLIGHTLY_LOW
    return PapiStatus.LOW


@dataclass(frozen=True)
class RunwayTarget:
    """Resolved runway geometry & elevation parameters used by ApproachAssistant."""

    airport_icao: str
    airport_name: str
    runway_ident: str
    threshold_lat_deg: float
    threshold_lon_deg: float
    aiming_lat_deg: float
    aiming_lon_deg: float
    elevation_ft: float
    heading_true_deg: float
    length_ft: float | None
    glide_path_deg: float = DEFAULT_GLIDE_PATH_DEG
    is_complete: bool = True
    incomplete_reason: str | None = None
    source: str = "OurAirportsRunways"

    def summary_ja(self) -> str:
        mode = "完全データ" if self.is_complete else f"推定モード（{self.incomplete_reason or 'データ不完全'}）"
        return (
            f"{self.airport_icao} RWY {self.runway_ident} / "
            f"標高 {self.elevation_ft:.0f}ft / "
            f"開始点 ({self.threshold_lat_deg:.5f}, {self.threshold_lon_deg:.5f}) / "
            f"真方位 {self.heading_true_deg:05.1f}° / 進入角 {self.glide_path_deg:.1f}° [{mode}]"
        )


def _runway_number_deg(runway_ident: str) -> float:
    m = re.match(r"0*(3[0-6]|[12]\d|[1-9])(?:[LRC]|$)", runway_ident.strip().upper())
    if not m:
        return 0.0
    return float((int(m.group(1)) % 36) * 10)


def resolve_runway_target(
    airport_query: str | None,
    runway_raw: str | None,
    *,
    airport_db: AirportDatabase,
    runway_db: RunwayDatabase,
    snapshot: TelemetrySnapshot | None = None,
    flight_plan: FlightPlan | None = None,
    fallback_latlon: tuple[float, float] | None = None,
    fallback_elevation_ft: float | None = None,
) -> tuple[RunwayTarget | None, str | None]:
    """Resolve runway threshold coordinates, elevation, and heading; marks minor airfields as incomplete."""
    # 1. Resolve airport identifier / record
    q = (airport_query or "").strip()
    if not q and flight_plan is not None and flight_plan.destination_id:
        q = flight_plan.destination_id.strip().upper()
    if not q and snapshot is not None and snapshot.gps_approach_airport_id:
        q = snapshot.gps_approach_airport_id.strip().upper()

    apt_rec: AirportRecord | None = None
    if q:
        apt_rec = airport_db.lookup(q)
        if apt_rec is None:
            matches = airport_db.search_by_name(q, limit=1)
            if matches:
                apt_rec = matches[0]

    # 2. Resolve runway identifier (auto-match aligned runway if omitted and aircraft is nearby)
    rwy_ident = normalize_runway_ident(runway_raw)
    if not rwy_ident and flight_plan is not None:
        rwy_ident = normalize_runway_ident(flight_plan.effective_arrival_runway())
    if not rwy_ident and snapshot is not None and snapshot.gps_approach_id:
        rwy_ident = normalize_runway_ident(snapshot.gps_approach_id)

    if not rwy_ident and apt_rec is not None and snapshot is not None:
        rwy_candidates = [r for r in runway_db.lookup_runways(apt_rec.ident) if not r.closed]
        if rwy_candidates:
            best_rwy: RunwayEndRecord | None = None
            best_diff = 999.0
            ac_true = snapshot.hdg_true_deg if snapshot.hdg_true_deg is not None else snapshot.hdg_mag_deg
            for cand in rwy_candidates:
                cand_hdg = (
                    cand.heading_true_deg
                    if cand.heading_true_deg is not None
                    else snapshot.magnetic_to_true(_runway_number_deg(cand.runway_ident))
                )
                diff = abs((cand_hdg - ac_true + 180.0) % 360.0 - 180.0)
                if diff < best_diff:
                    best_diff = diff
                    best_rwy = cand
            if best_rwy is not None:
                rwy_ident = best_rwy.runway_ident

    if not rwy_ident:
        return None, "進入する滑走路番号が特定できませんでした。滑走路番号（例: 17 や 34L）を教えてください。"

    # 3. Look up runway end in OurAirports runways.csv
    rwy_rec: RunwayEndRecord | None = None
    if apt_rec is not None:
        rwy_rec = runway_db.lookup_runway(apt_rec.ident, rwy_ident)
        if rwy_rec is None and apt_rec.icao_code and apt_rec.icao_code != apt_rec.ident:
            rwy_rec = runway_db.lookup_runway(apt_rec.icao_code, rwy_ident)
    elif q:
        rwy_rec = runway_db.lookup_runway(q, rwy_ident)

    # 4. Determine true heading
    rwy_mag_est = _runway_number_deg(rwy_ident)
    est_true_hdg = snapshot.magnetic_to_true(rwy_mag_est) if snapshot is not None else rwy_mag_est
    heading_true = rwy_rec.heading_true_deg if (rwy_rec is not None and rwy_rec.heading_true_deg is not None) else est_true_hdg
    length_ft = rwy_rec.length_ft if (rwy_rec is not None and rwy_rec.length_ft is not None) else None

    # 5. Determine threshold coordinates & elevation + completeness
    missing_reasons: list[str] = []

    if rwy_rec is not None and rwy_rec.lat_deg is not None and rwy_rec.lon_deg is not None:
        thr_lat, thr_lon = rwy_rec.lat_deg, rwy_rec.lon_deg
        if rwy_rec.displaced_threshold_ft > 0.0:
            thr_lat, thr_lon = offset_latlon_ft(thr_lat, thr_lon, heading_true, rwy_rec.displaced_threshold_ft)
        has_exact_coord = True
    else:
        has_exact_coord = False
        missing_reasons.append("滑走路開始点座標なし")
        center_latlon: tuple[float, float] | None = None
        if apt_rec is not None:
            center_latlon = (apt_rec.lat_deg, apt_rec.lon_deg)
        elif flight_plan is not None and flight_plan.destination_latlon is not None:
            center_latlon = flight_plan.destination_latlon
        elif fallback_latlon is not None:
            center_latlon = fallback_latlon

        if center_latlon is None:
            return None, f"空港（{q or '未指定'}）の座標が見つかりませんでした。4桁のICAOコードを教えてください。"

        half_len = (length_ft / 2.0) if (length_ft and length_ft > 0.0) else (DEFAULT_ESTIMATED_RUNWAY_LENGTH_FT / 2.0)
        thr_lat, thr_lon = offset_latlon_ft(center_latlon[0], center_latlon[1], (heading_true + 180.0) % 360.0, half_len)

    if rwy_rec is not None and rwy_rec.elevation_ft is not None:
        elev_ft = rwy_rec.elevation_ft
        has_exact_elev = True
    else:
        has_exact_elev = False
        missing_reasons.append("滑走路標高なし")
        if apt_rec is not None:
            elev_ft = apt_rec.elevation_ft
        elif fallback_elevation_ft is not None:
            elev_ft = fallback_elevation_ft
        else:
            elev_ft = 0.0

    is_complete = has_exact_coord and has_exact_elev
    eff_len = length_ft if (length_ft and length_ft > 0.0) else DEFAULT_ESTIMATED_RUNWAY_LENGTH_FT
    aim_offset_ft = min(PAPI_AIMING_OFFSET_FT, eff_len * 0.30)
    aim_lat, aim_lon = offset_latlon_ft(thr_lat, thr_lon, heading_true, aim_offset_ft)

    icao_out = (apt_rec.icao_code if apt_rec is not None else q.upper()) or "UNKNOWN"
    name_out = apt_rec.name if apt_rec is not None else icao_out
    source = "OurAirportsRunways" if is_complete else "OurAirportsEstimated"

    return (
        RunwayTarget(
            airport_icao=icao_out,
            airport_name=name_out,
            runway_ident=rwy_ident,
            threshold_lat_deg=thr_lat,
            threshold_lon_deg=thr_lon,
            aiming_lat_deg=aim_lat,
            aiming_lon_deg=aim_lon,
            elevation_ft=elev_ft,
            heading_true_deg=heading_true % 360.0,
            length_ft=length_ft,
            glide_path_deg=DEFAULT_GLIDE_PATH_DEG,
            is_complete=is_complete,
            incomplete_reason=" / ".join(missing_reasons) if missing_reasons else None,
            source=source,
        ),
        None,
    )


def _load_wav_file(path: Path) -> tuple[np.ndarray, int]:
    """Load a PCM WAV file (16-bit or 8-bit, mono or stereo) into float32 samples + samplerate."""
    with wave.open(str(path), "rb") as wf:
        sr = wf.getframerate()
        ch = wf.getnchannels()
        sw = wf.getsampwidth()
        raw = wf.readframes(wf.getnframes())
    if sw == 2:
        pcm = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    elif sw == 1:
        pcm = (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
    elif sw == 4:
        pcm = np.frombuffer(raw, dtype="<i4").astype(np.float32) / 2147483648.0
    else:
        raise ValueError(f"未対応のWAVビット深度 ({sw * 8}bit): {path}")
    if ch > 1:
        pcm = pcm.reshape(-1, ch)
    return pcm, sr


class ApproachVoicePlayer:
    """Zero-disk-latency preloaded WAV player with priority queue (altitude/gear > PAPI)."""

    def __init__(
        self,
        voices_dir: Path | None = None,
        on_log: Callable[[str], None] | None = None,
        audio_player: Callable[[np.ndarray, int], None] | None = None,
    ):
        self.voices_dir = voices_dir or default_voices_dir()
        self._on_log = on_log
        self._audio_player = audio_player or (lambda samples, sr: play_audio(samples, sr))
        self._clips: dict[str, tuple[np.ndarray, int]] = {}
        self._queue: queue.PriorityQueue[tuple[int, int, str]] = queue.PriorityQueue()
        self._seq = 0
        self._seq_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def _log(self, msg: str) -> None:
        if self._on_log is not None:
            self._on_log(msg)

    def reload_clips(self) -> tuple[list[str], list[str]]:
        """Preload all available WAV files into memory. Returns (loaded_keys, missing_keys)."""
        loaded: list[str] = []
        missing: list[str] = []
        new_clips: dict[str, tuple[np.ndarray, int]] = {}
        for key, (filename, _desc) in VOICE_FILE_SPECS.items():
            wav_path = self.voices_dir / filename
            if wav_path.is_file():
                try:
                    new_clips[key] = _load_wav_file(wav_path)
                    loaded.append(key)
                except Exception as exc:
                    self._log(f"[APPROACH VOICE WARN] {wav_path.name} の読込に失敗: {exc}")
                    missing.append(key)
            else:
                missing.append(key)
        self._clips = new_clips
        return loaded, missing

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._worker, name="jaime-approach-voice", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self.clear_pending()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def clear_pending(self) -> None:
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break

    def enqueue(self, key: str, *, high_priority: bool = False) -> None:
        filename, label = VOICE_FILE_SPECS.get(key, (f"{key}.wav", key))
        prio = 0 if high_priority else 1
        if high_priority:
            # Drop stale low-priority PAPI items so altitude/gear callouts are never delayed
            kept: list[tuple[int, int, str]] = []
            while True:
                try:
                    item = self._queue.get_nowait()
                    if item[0] == 0:
                        kept.append(item)
                except queue.Empty:
                    break
            for item in kept:
                self._queue.put(item)

        with self._seq_lock:
            self._seq += 1
            seq = self._seq
        self._queue.put((prio, seq, key))
        if key not in self._clips:
            self._log(f"[APPROACH CALL] {label}（WAV未配置: {self.voices_dir / filename}）")
        else:
            self._log(f"[APPROACH CALL] {label}")

    def _worker(self) -> None:
        while not self._stop_event.is_set():
            try:
                _prio, _seq, key = self._queue.get(timeout=0.1)
            except queue.Empty:
                continue
            clip = self._clips.get(key)
            if clip is None:
                continue
            samples, sr = clip
            try:
                self._audio_player(samples, sr)
            except Exception as exc:
                self._log(f"[APPROACH VOICE ERR] {key} 再生失敗: {exc}")


class ApproachAssistant:
    """Real-time PC-12 approach monitor: virtual 3.0 deg PAPI, auto height callouts, and 500ft gear warning."""

    def __init__(
        self,
        monitor: TelemetryMonitor,
        airport_db: AirportDatabase,
        runway_db: RunwayDatabase,
        *,
        voices_dir: Path | None = None,
        gear_height_ft: float = PC12_GEAR_HEIGHT_FT,
        has_retractable_gear: bool = True,
        on_status: Callable[[str], None] | None = None,
        audio_player: Callable[[np.ndarray, int], None] | None = None,
        is_suppressed: Callable[[], bool] | None = None,
    ):
        self.monitor = monitor
        self.airport_db = airport_db
        self.runway_db = runway_db
        self.gear_height_ft = gear_height_ft
        self.has_retractable_gear = bool(has_retractable_gear)
        self._on_status = on_status
        self._is_suppressed = is_suppressed
        self.voice = ApproachVoicePlayer(
            voices_dir=voices_dir,
            on_log=on_status,
            audio_player=audio_player,
        )

        self._lock = threading.Lock()
        self._active = False
        self._target: RunwayTarget | None = None
        self._last_papi: PapiStatus | None = None
        self._called_alts: set[int] = set()
        self._gear_warned = False
        self._prev_callout_alt_ft: float | None = None
        self._touchdown_since: float | None = None
        self._started_in_air = False

    def _emit_status(self, msg: str) -> None:
        if self._on_status is not None:
            self._on_status(msg)

    @property
    def active(self) -> bool:
        with self._lock:
            return self._active

    @property
    def target(self) -> RunwayTarget | None:
        with self._lock:
            return self._target

    def set_gear_height_ft(self, gear_height_ft: float) -> None:
        """Update fallback static CG-to-wheel height when switching aircraft profiles."""
        with self._lock:
            self.gear_height_ft = max(0.5, float(gear_height_ft))

    def set_retractable_gear(self, has_retractable_gear: bool) -> None:
        """Enable or disable the 500ft gear-down warning for fixed-gear aircraft (e.g. C172)."""
        with self._lock:
            self.has_retractable_gear = bool(has_retractable_gear)

    def status_summary_ja(self) -> str:
        with self._lock:
            if not self._active or self._target is None:
                return "停止中"
            papi_ja = PAPI_LABELS_JA.get(self._last_papi, "待機中") if self._last_papi else "進入コース待機中"
            return f"稼働中: {self._target.airport_icao} RWY {self._target.runway_ident} (PAPI={papi_ja})"

    def start(
        self,
        airport_query: str | None = None,
        runway: str | None = None,
        *,
        snapshot: TelemetrySnapshot | None = None,
        flight_plan: FlightPlan | None = None,
        fallback_latlon: tuple[float, float] | None = None,
        fallback_elevation_ft: float | None = None,
    ) -> tuple[RunwayTarget | None, str | None]:
        """Resolve runway parameters and start high-rate approach monitoring."""
        if self._is_suppressed is not None and self._is_suppressed():
            return None, "モードスイッチが17（自動通知オフ）のため進入補助を開始できません。スイッチを18または19に切り替えてください。"
        snap = snapshot or self.monitor.get_snapshot()
        target, err = resolve_runway_target(
            airport_query,
            runway,
            airport_db=self.airport_db,
            runway_db=self.runway_db,
            snapshot=snap,
            flight_plan=flight_plan,
            fallback_latlon=fallback_latlon,
            fallback_elevation_ft=fallback_elevation_ft,
        )
        if err is not None or target is None:
            return None, err

        # Guard against accidentally picking a stale memo airport across the world (e.g. > 100 NM away)
        if snap is not None and snap.connected and (abs(snap.lat_deg) > 0.01 or abs(snap.lon_deg) > 0.01):
            along_ft, cross_ft = local_runway_frame_ft(
                snap.lat_deg,
                snap.lon_deg,
                target.aiming_lat_deg,
                target.aiming_lon_deg,
                target.heading_true_deg,
            )
            dist_nm = math.hypot(along_ft, cross_ft) / FEET_PER_NM
            if dist_nm > MAX_APPROACH_START_DIST_NM:
                return None, (
                    f"{target.airport_icao} 滑走路{target.runway_ident}は現在地から約{dist_nm:.0f}マイル離れています。"
                    "古いメモの空港を参照している可能性があるため、進入する空港と滑走路をもう一度教えてください。"
                )

        loaded, missing = self.voice.reload_clips()
        self.voice.start()

        with self._lock:
            self._active = True
            self._target = target
            self._last_papi = None
            self._called_alts.clear()
            self._gear_warned = False
            self._prev_callout_alt_ft = None
            self._touchdown_since = None
            self._started_in_air = bool(snap is not None and not snap.on_ground)

        self._emit_status(
            f"[APPROACH ON ] {target.summary_ja()} / 事前音声 {len(loaded)}/{len(VOICE_FILE_SPECS)}件読込済"
        )
        if missing:
            self._emit_status(
                f"[APPROACH NOTE] 未配置WAV ({len(missing)}件): {self.voice.voices_dir} に配置すると音声再生されます"
            )

        if not target.is_complete:
            self.voice.enqueue("minor_airport", high_priority=True)

        # Subscribe to fast 10Hz telemetry loop
        self.monitor.add_snapshot_listener(self.on_snapshot)
        self.monitor.set_fast_poll(APPROACH_POLL_INTERVAL_S)

        # Immediately evaluate current snapshot so startup PAPI call fires right away if on final
        if snap is not None and snap.connected:
            initial_events = self.on_snapshot(snap)
            if not any(ev.startswith("papi_") for ev in initial_events):
                along_aim_ft, cross_aim_ft = local_runway_frame_ft(
                    snap.lat_deg,
                    snap.lon_deg,
                    target.aiming_lat_deg,
                    target.aiming_lon_deg,
                    target.heading_true_deg,
                )
                dist_nm = math.hypot(along_aim_ft, cross_aim_ft) / FEET_PER_NM
                self._emit_status(
                    f"[APPROACH PAPI] 待機中（目標接地帯まで {dist_nm:.1f} NM / 進入コース方向 {along_aim_ft / FEET_PER_NM:+.1f} NM・横ズレ {cross_aim_ft / FEET_PER_NM:+.1f} NM）"
                )

        return target, None

    def stop(self, reason: str = "機長指示により停止") -> bool:
        """Stop approach monitoring and restore normal 1Hz telemetry polling."""
        with self._lock:
            was_active = self._active
            self._active = False
            self._target = None
            self._last_papi = None
            self._touchdown_since = None

        self.monitor.remove_snapshot_listener(self.on_snapshot)
        self.monitor.set_fast_poll(None)
        self.voice.clear_pending()
        if was_active:
            self._emit_status(f"[APPROACH OFF] 進入補助を停止しました（{reason}）")
        return was_active

    def close(self) -> None:
        self.stop("アプリ終了")
        self.voice.stop()

    def _compute_heights(
        self,
        snap: TelemetrySnapshot,
        target: RunwayTarget,
        dist_to_thr_nm: float,
    ) -> tuple[float, float]:
        """Return (papi_height_above_rwy_ft, callout_height_ft)."""
        wheel_agl = snap.wheel_agl_ft(self.gear_height_ft)
        rwy_rel_ft = max(0.0, snap.alt_msl_ft - target.elevation_ft)
        rwy_wheel_ft = max(0.0, rwy_rel_ft - self.gear_height_ft)

        # For PAPI 3.0 deg glide path: use MSL - runway threshold elevation (immune to valleys/cliffs ahead)
        papi_h_ft = rwy_rel_ft

        # For height callouts: below 150ft (flare/touchdown) use wheel AGL; higher on approach prefer runway-relative
        if wheel_agl <= 150.0:
            callout_h_ft = wheel_agl
        elif dist_to_thr_nm <= 5.0:
            callout_h_ft = rwy_wheel_ft
        else:
            callout_h_ft = wheel_agl
        return papi_h_ft, callout_h_ft

    def on_snapshot(self, snap: TelemetrySnapshot) -> list[str]:
        """Process one telemetry sample; returns list of voice keys enqueued on this tick."""
        emitted: list[str] = []
        stop_for_touchdown = False

        with self._lock:
            if not self._active or self._target is None:
                return emitted
            target = self._target

            if not snap.on_ground:
                self._started_in_air = True
                self._touchdown_since = None
            elif self._started_in_air:
                # Confirm touchdown after sustained ground contact to avoid bounce false stops
                if self._touchdown_since is None:
                    self._touchdown_since = snap.timestamp
                elif (snap.timestamp - self._touchdown_since) >= TOUCHDOWN_CONFIRM_SECONDS:
                    stop_for_touchdown = True

            if not stop_for_touchdown:
                along_aim_ft, cross_aim_ft = local_runway_frame_ft(
                    snap.lat_deg,
                    snap.lon_deg,
                    target.aiming_lat_deg,
                    target.aiming_lon_deg,
                    target.heading_true_deg,
                )
                along_thr_ft, cross_thr_ft = local_runway_frame_ft(
                    snap.lat_deg,
                    snap.lon_deg,
                    target.threshold_lat_deg,
                    target.threshold_lon_deg,
                    target.heading_true_deg,
                )
                dist_thr_nm = math.hypot(along_thr_ft, cross_thr_ft) / FEET_PER_NM
                papi_h_ft, callout_h_ft = self._compute_heights(snap, target, dist_thr_nm)

                prev_alt = self._prev_callout_alt_ft
                self._prev_callout_alt_ft = callout_h_ft

                # 1. Initialize already-passed callouts on first sample so we don't fire higher milestones
                if prev_alt is None:
                    for m in ALTITUDE_CALLOUTS_FT:
                        if callout_h_ft <= m:
                            self._called_alts.add(m)
                    # If started already between 100ft and 500ft with gear up, warn immediately (retractable only)
                    if (
                        self.has_retractable_gear
                        and 100.0 <= callout_h_ft <= GEAR_CHECK_ALT_FT
                        and not snap.gear_down_and_locked
                    ):
                        self._gear_warned = True
                        emitted.append("gear_warning")
                else:
                    # 2. 500ft landing gear check (when descending across 500ft; retractable gear only)
                    if (
                        self.has_retractable_gear
                        and not self._gear_warned
                        and prev_alt > GEAR_CHECK_ALT_FT >= callout_h_ft
                    ):
                        self._gear_warned = True
                        if not snap.gear_down_and_locked:
                            emitted.append("gear_warning")

                    # 3. Auto height callouts: 400, 300, 200, 100, 50, 10, 5 (descending)
                    crossed = [
                        m
                        for m in ALTITUDE_CALLOUTS_FT
                        if m not in self._called_alts and prev_alt > m >= callout_h_ft
                    ]
                    if crossed:
                        # Mark all crossed milestones as done and speak the lowest (most current) one
                        for m in crossed:
                            self._called_alts.add(m)
                        lowest = min(crossed)
                        emitted.append(f"alt_{lowest}")

                # 4. 5-level virtual PAPI (starts immediately on assist start within 15 NM, calls on every state change)
                horiz_aim_ft = math.hypot(along_aim_ft, cross_aim_ft)
                dist_aim_nm = horiz_aim_ft / FEET_PER_NM
                in_papi_envelope = (
                    not snap.on_ground
                    and PAPI_MIN_DIST_FT <= horiz_aim_ft <= (PAPI_MAX_DIST_NM * FEET_PER_NM)
                    and dist_aim_nm <= PAPI_MAX_DIST_NM
                    and (along_aim_ft >= -300.0 or horiz_aim_ft >= 1200.0)
                    and callout_h_ft >= PAPI_MIN_ALT_FT
                )
                if in_papi_envelope:
                    # Use straight-line horizontal distance to aiming point so PAPI works right from base/wide final
                    glide_angle_deg = math.degrees(math.atan2(papi_h_ft, horiz_aim_ft))
                    new_papi = classify_papi_angle(glide_angle_deg, prev=self._last_papi)
                    if new_papi != self._last_papi:
                        self._last_papi = new_papi
                        emitted.append(new_papi.value)

        for key in emitted:
            is_high = key.startswith("alt_") or key in ("gear_warning", "minor_airport")
            self.voice.enqueue(key, high_priority=is_high)

        if stop_for_touchdown:
            self.stop("着地検知により自動停止")

        return emitted
