"""Always-on MSFS 2024 Career Mode flight-rule guard (zero API cost, pre-penalty local warnings)."""

from __future__ import annotations

from collections.abc import Callable
import threading

from .approach import ApproachVoicePlayer
from .telemetry import TelemetryMonitor, TelemetrySnapshot

# MSFS 2024 Career Mode airspace & structural pre-penalty thresholds (warn BEFORE MSFS deducts points)
BELOW_10K_ALT_FT = 10_000.0
BELOW_10K_CAUTION_KT = 240.0
BELOW_10K_OVERSPEED_KT = 248.0

VMO_CAUTION_MARGIN_KT = 8.0
VMO_OVERSPEED_MARGIN_KT = 2.0
MIN_VALID_BARBER_POLE_KT = 60.0

# Pilatus PC-12 NGX flap speed limits (Vfe: Flaps 15 = 165 kt, Flaps 30/40 = 130 kt) with 5 kt warning buffer
PC12_FLAPS_LOW_WARN_KT = 160.0  # Flaps 5%..50% (Flaps 15)
PC12_FLAPS_HIGH_WARN_KT = 125.0  # Flaps > 50% (Flaps 30 / 40)

EXCESSIVE_BANK_DEG = 35.0
EXCESSIVE_BANK_HOLD_S = 1.5

DEFAULT_COOLDOWN_S = 18.0
STALL_COOLDOWN_S = 8.0


class FlightGuard:
    """Monitors live telemetry continuously and warns Captain before MSFS 2024 Career Mode penalties trigger."""

    def __init__(
        self,
        monitor: TelemetryMonitor,
        voice: ApproachVoicePlayer,
        *,
        enabled: bool = True,
        cooldown_s: float = DEFAULT_COOLDOWN_S,
        on_status: Callable[[str], None] | None = None,
    ):
        self.monitor = monitor
        self.voice = voice
        self.cooldown_s = max(3.0, cooldown_s)
        self._on_status = on_status

        self._lock = threading.Lock()
        self._enabled = enabled
        self._running = False
        self._last_fired: dict[str, float] = {}
        self._bank_over_since: float | None = None
        self._prev_alt_msl_ft: float | None = None
        self._landing_light_checked = False

    def _emit_status(self, msg: str) -> None:
        if self._on_status is not None:
            self._on_status(msg)

    @property
    def enabled(self) -> bool:
        with self._lock:
            return self._enabled

    def status_summary_ja(self) -> str:
        return "監視中（10,000ft 250kt・高度別Vmo・フラップ速度・急バンク・着陸灯）" if self.enabled else "停止中"

    def start(self) -> None:
        with self._lock:
            if self._running:
                return
            self._running = True
        self.voice.start()
        self.monitor.add_snapshot_listener(self.on_snapshot)

    def stop(self) -> None:
        with self._lock:
            self._running = False
        self.monitor.remove_snapshot_listener(self.on_snapshot)

    def set_enabled(self, enabled: bool) -> bool:
        with self._lock:
            self._enabled = bool(enabled)
            if not self._enabled:
                self._bank_over_since = None
        self._emit_status(f"[FLIGHT GUARD] 常時フライト監視を{'再開' if enabled else '停止'}しました")
        return self._enabled

    def reset_for_mission(self) -> None:
        with self._lock:
            self._last_fired.clear()
            self._bank_over_since = None
            self._prev_alt_msl_ft = None
            self._landing_light_checked = False

    def _can_fire(self, key: str, now_ts: float, cooldown: float | None = None) -> bool:
        cd = self.cooldown_s if cooldown is None else cooldown
        last = self._last_fired.get(key)
        if last is not None and (now_ts - last) < cd:
            return False
        self._last_fired[key] = now_ts
        return True

    def on_snapshot(self, snap: TelemetrySnapshot) -> list[str]:
        """Evaluate one telemetry sample against flight rules; returns list of warning keys emitted."""
        emitted: list[str] = []

        with self._lock:
            if not self._enabled or not snap.connected:
                return emitted

            now_ts = snap.timestamp
            if snap.on_ground:
                self._bank_over_since = None
                self._prev_alt_msl_ft = snap.alt_msl_ft
                self._landing_light_checked = False
                return emitted

            ias = snap.ias_kt
            alt = snap.alt_msl_ft
            barber = snap.barber_pole_kt
            valid_barber = barber is not None and barber >= MIN_VALID_BARBER_POLE_KT

            # 1. Overspeed / Vmo / Below-10,000ft 250kt rule (warn BEFORE MSFS penalty!)
            # Note: Stall warning is intentionally omitted so it does not overlap cockpit stick-shaker/horn audio.
            overspeed_triggered = (
                snap.overspeed_warning
                or (valid_barber and ias >= (barber - VMO_OVERSPEED_MARGIN_KT))  # type: ignore[operator]
                or (alt < BELOW_10K_ALT_FT and ias >= BELOW_10K_OVERSPEED_KT)
            )
            if overspeed_triggered:
                if self._can_fire("warn_overspeed", now_ts):
                    # Also suppress caution immediately after hard overspeed
                    self._last_fired["warn_vmo"] = now_ts
                    self._last_fired["warn_speed_250"] = now_ts
                    emitted.append("warn_overspeed")
            else:
                if alt < BELOW_10K_ALT_FT and ias >= BELOW_10K_CAUTION_KT:
                    if self._can_fire("warn_speed_250", now_ts):
                        emitted.append("warn_speed_250")
                elif valid_barber and ias >= (barber - VMO_CAUTION_MARGIN_KT):  # type: ignore[operator]
                    if self._can_fire("warn_vmo", now_ts):
                        emitted.append("warn_vmo")

            # 3. Flaps overspeed pre-warning (PC-12 Vfe limits: 15 deg -> 165 kt, 30/40 deg -> 130 kt)
            if snap.flaps_pct >= 5.0:
                flap_warn_kt = PC12_FLAPS_HIGH_WARN_KT if snap.flaps_pct > 50.0 else PC12_FLAPS_LOW_WARN_KT
                if ias >= flap_warn_kt:
                    if self._can_fire("warn_flaps_speed", now_ts):
                        emitted.append("warn_flaps_speed")

            # 4. Excessive bank angle (> 35 deg sustained >= 1.5s)
            if abs(snap.bank_deg) >= EXCESSIVE_BANK_DEG:
                if self._bank_over_since is None:
                    self._bank_over_since = now_ts
                elif (now_ts - self._bank_over_since) >= EXCESSIVE_BANK_HOLD_S:
                    if self._can_fire("warn_bank", now_ts):
                        emitted.append("warn_bank")
            else:
                self._bank_over_since = None

            # 5. Descending through 10,000 ft MSL -> landing lights check
            prev_alt = self._prev_alt_msl_ft
            self._prev_alt_msl_ft = alt
            if alt > BELOW_10K_ALT_FT + 300.0:
                self._landing_light_checked = False
            if (
                prev_alt is not None
                and not self._landing_light_checked
                and prev_alt > BELOW_10K_ALT_FT >= alt
            ):
                self._landing_light_checked = True
                if snap.landing_lights_on is False:
                    if self._can_fire("warn_landing_lights", now_ts):
                        emitted.append("warn_landing_lights")

        for key in emitted:
            self.voice.enqueue(key, high_priority=(key == "warn_overspeed"))
        return emitted
