"""AFK autopilot guard (MOZA toggle 27=ON / 28=OFF): pauses MSFS and calls out before trouble."""

from __future__ import annotations

from collections.abc import Callable
import threading

from .airports import AirportDatabase
from .flight_plan import FlightPlanStore
from .telemetry import (
    TelemetryMonitor,
    TelemetrySnapshot,
    haversine_nm,
    relative_bearing_to_target_deg,
)

AFK_AIRPORT_PROXIMITY_NM = 20.0
AFK_ALT_DROP_LIMIT_FT = 500.0
AFK_ALT_CLIMB_LIMIT_FT = 1000.0
AFK_HEADING_DEV_LIMIT_DEG = 30.0
AFK_ALT_CAPTURE_BAND_FT = 150.0
AFK_ALT_BUG_CHANGE_FT = 50.0
AFK_REPEAT_ALERT_INTERVAL_S = 10.0
AFK_PAUSE_EVENT = "PAUSE_TOGGLE"
AFK_ALERT_SPEECH_JA = "大変です機長！"


def compute_destination_heading_diff_deg(
    snap: TelemetrySnapshot,
    dest_latlon: tuple[float, float],
) -> float:
    """Return absolute angle [0, 180] between aircraft nose heading and bearing to destination."""
    rel_brg = relative_bearing_to_target_deg(snap, dest_latlon[0], dest_latlon[1])
    return abs((rel_brg + 180.0) % 360.0 - 180.0)


class AfkGuard:
    """Watches an autopilot-controlled flight while the Captain is away (MOZA Button 27).

    Triggers Jaime voice callout + a single SimConnect PAUSE_TOGGLE when ANY condition hits:
      - Within 20 NM of destination airport (crossing from > 20 NM into <= 20 NM)
      - >= 500 ft below captured AP ALT target
      - >= 1,000 ft above captured AP ALT target
      - Heading deviates > 30 deg from bearing to destination airport (while > 20 NM away)

    PAUSE_TOGGLE is sent ONLY ONCE to avoid accidentally unpausing. After triggering, the
    voice alert repeats periodically until the toggle is returned to Button 28.
    """

    def __init__(
        self,
        monitor: TelemetryMonitor,
        *,
        flight_plan_store: FlightPlanStore | None = None,
        airport_db: AirportDatabase | None = None,
        speaker: Callable[[str], None] | None = None,
        on_status: Callable[[str], None] | None = None,
        armed: bool = False,
        pause_event: str = AFK_PAUSE_EVENT,
        repeat_alert_interval_s: float = AFK_REPEAT_ALERT_INTERVAL_S,
    ):
        self.monitor = monitor
        self.flight_plan_store = flight_plan_store
        self.airport_db = airport_db
        self._speaker = speaker
        self._on_status = on_status
        self.pause_event = pause_event
        self.repeat_alert_interval_s = max(2.0, float(repeat_alert_interval_s))

        self._lock = threading.Lock()
        self._armed = bool(armed)
        self._triggered = False
        self._trigger_reason: str | None = None
        self._last_alert_ts: float = -1.0
        self._prev_dest_dist_nm: float | None = None
        self._tracked_alt_bug_ft: float | None = None
        self._alt_captured = False

    def _emit_status(self, msg: str) -> None:
        if self._on_status is not None:
            self._on_status(msg)

    @property
    def armed(self) -> bool:
        with self._lock:
            return self._armed

    @property
    def triggered(self) -> bool:
        with self._lock:
            return self._triggered

    def _reset_tracking_locked(self) -> None:
        self._triggered = False
        self._trigger_reason = None
        self._last_alert_ts = -1.0
        self._prev_dest_dist_nm = None
        self._tracked_alt_bug_ft = None
        self._alt_captured = False

    def set_armed(self, armed: bool, *, button: int | None = None, silent: bool = False) -> bool:
        with self._lock:
            changed = self._armed != bool(armed)
            self._armed = bool(armed)
            self._reset_tracking_locked()
        if not silent and changed:
            btn_str = f"Button {button} -> " if button is not None else ""
            state = "ON（離席監視・APオン時のみ有効）" if armed else "OFF（通常）"
            self._emit_status(f"[AFK SW  ] {btn_str}{state}")
        return bool(armed)

    def reset_for_mission(self) -> None:
        with self._lock:
            self._reset_tracking_locked()

    def status_summary_ja(self) -> str:
        with self._lock:
            if not self._armed:
                return "OFF（27:AFK監視ON / 28:OFF）"
            if self._triggered:
                return "作動済（ポーズ送信済・28番に戻すとリセット）"
            return "ON（APオン時: 目的地20NM・下500ft・上1000ft・方位±30°超でポーズ）"

    def _resolve_destination(self, snap: TelemetrySnapshot) -> tuple[str, tuple[float, float]] | None:
        if self.flight_plan_store is not None:
            plan = self.flight_plan_store.get_plan(snapshot=snap)
            if plan is not None and plan.destination_latlon is not None:
                return (plan.destination_id or "目的地", plan.destination_latlon)
            if plan is not None and plan.destination_id and self.airport_db is not None:
                ll = self.airport_db.lookup_latlon(plan.destination_id)
                if ll is not None:
                    return (plan.destination_id, ll)
        if snap.gps_approach_airport_id and self.airport_db is not None:
            icao = snap.gps_approach_airport_id.strip().upper()
            ll = self.airport_db.lookup_latlon(icao)
            if ll is not None:
                return (icao, ll)
        return None

    def _pause_sim_once(self) -> bool:
        """Send PAUSE_TOGGLE strictly once (never retry, to avoid accidentally unpausing)."""
        try:
            self.monitor.send_event(self.pause_event, 0)
            return True
        except Exception as exc:
            self._emit_status(f"[AFK ERR ] シムポーズ送信失敗 ({self.pause_event}): {exc}")
            return False

    def _speak(self, text: str) -> None:
        if self._speaker is not None:
            try:
                self._speaker(text)
            except Exception:
                pass

    def on_snapshot(self, snap: TelemetrySnapshot) -> str | None:
        """Evaluate one telemetry sample; returns Japanese alert message if spoken, else None."""
        reason_ja: str | None = None
        repeat_alert: str | None = None

        with self._lock:
            if not self._armed or not snap.connected:
                return None

            # Already triggered: NEVER send PAUSE_TOGGLE again; repeat voice callout until Button 28
            if self._triggered:
                if (
                    self._trigger_reason is not None
                    and self._last_alert_ts >= 0.0
                    and (snap.timestamp - self._last_alert_ts) >= self.repeat_alert_interval_s
                ):
                    self._last_alert_ts = snap.timestamp
                    repeat_alert = AFK_ALERT_SPEECH_JA
                else:
                    return None
            else:
                # Only active while airborne with Autopilot Master engaged
                if snap.on_ground or not snap.ap_master:
                    self._prev_dest_dist_nm = None
                    self._tracked_alt_bug_ft = None
                    self._alt_captured = False
                    return None

                # 1. Destination airport 20 NM proximity (edge crossing > 20 NM -> <= 20 NM)
                dest = self._resolve_destination(snap)
                dest_label = ""
                dest_latlon: tuple[float, float] | None = None
                dist_nm: float | None = None
                if dest is not None and (abs(snap.lat_deg) > 0.01 or abs(snap.lon_deg) > 0.01):
                    dest_label, dest_latlon = dest
                    dist_nm = haversine_nm(snap.lat_deg, snap.lon_deg, dest_latlon[0], dest_latlon[1])
                    prev_dist = self._prev_dest_dist_nm
                    self._prev_dest_dist_nm = dist_nm
                    if prev_dist is not None and prev_dist > AFK_AIRPORT_PROXIMITY_NM >= dist_nm:
                        reason_ja = f"{dest_label}まで20マイルです。ポーズします。"
                else:
                    self._prev_dest_dist_nm = None

                # 2. Altitude deviation from captured AP ALT bug (-500 ft / +1,000 ft)
                if reason_ja is None and snap.ap_alt_lock and snap.ap_alt_bug_ft > 0.0:
                    bug_ft = snap.ap_alt_bug_ft
                    if (
                        self._tracked_alt_bug_ft is None
                        or abs(bug_ft - self._tracked_alt_bug_ft) > AFK_ALT_BUG_CHANGE_FT
                    ):
                        self._tracked_alt_bug_ft = bug_ft
                        self._alt_captured = False
                    dev_ft = snap.alt_msl_ft - bug_ft
                    if not self._alt_captured:
                        if abs(dev_ft) <= AFK_ALT_CAPTURE_BAND_FT:
                            self._alt_captured = True
                    else:
                        if dev_ft <= -AFK_ALT_DROP_LIMIT_FT:
                            reason_ja = f"航路より下に{abs(dev_ft):.0f}フィート離れました。ポーズします。"
                        elif dev_ft >= AFK_ALT_CLIMB_LIMIT_FT:
                            reason_ja = f"航路より上に{dev_ft:.0f}フィート離れました。ポーズします。"
                else:
                    self._tracked_alt_bug_ft = None
                    self._alt_captured = False

                # 3. Heading deviation from destination airport (> ±30 deg while > 20 NM away)
                if (
                    reason_ja is None
                    and dest_latlon is not None
                    and dist_nm is not None
                    and dist_nm > AFK_AIRPORT_PROXIMITY_NM
                ):
                    hdg_diff_deg = compute_destination_heading_diff_deg(snap, dest_latlon)
                    if hdg_diff_deg > AFK_HEADING_DEV_LIMIT_DEG:
                        reason_ja = (
                            f"目的地{dest_label}から方位が{hdg_diff_deg:.0f}度ずれています。ポーズします。"
                        )

                if reason_ja is not None:
                    self._triggered = True
                    self._trigger_reason = reason_ja
                    self._last_alert_ts = snap.timestamp

        if repeat_alert is not None:
            self._emit_status(f"[AFK CALL] {repeat_alert}")
            self._speak(repeat_alert)
            return repeat_alert

        if reason_ja is not None:
            paused = self._pause_sim_once()
            self._emit_status(f"[AFK CALL] {reason_ja} ({self.pause_event}={'OK' if paused else 'ERR'})")
            self._speak(AFK_ALERT_SPEECH_JA)
        return reason_ja
