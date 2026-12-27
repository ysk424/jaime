"""Category 3 (Actions): Immediate Autopilot & NAV1/ILS controller with safety guard and readback verification."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
import re
import time
from typing import TYPE_CHECKING, Any

from .telemetry import TelemetryMonitor, TelemetrySnapshot, haversine_nm, initial_bearing_deg

if TYPE_CHECKING:
    from .flight_plan import FlightPlan

MIN_ALTITUDE_FT = 0
MAX_ALTITUDE_FT = 50000
MAX_ABS_VS_FPM = 6000
MIN_NAV_FREQ_MHZ = 108.00
MAX_NAV_FREQ_MHZ = 117.95


@dataclass(frozen=True)
class AutopilotProposal:
    """A validated AP / NAV1 action bundle executed immediately upon Captain command."""

    heading_deg: int | None = None
    heading_mode: bool | None = None
    altitude_ft: int | None = None
    altitude_mode: bool | None = None
    vertical_speed_fpm: int | None = None
    vertical_speed_mode: bool | None = None
    nav_mode: bool | None = None
    approach_mode: bool | None = None
    ap_master: bool | None = None
    nav1_freq_mhz: float | None = None
    nav1_course_deg: int | None = None
    nav1_label: str = ""
    readback_ja: str = ""
    created_at: float = field(default_factory=time.monotonic)

    def is_empty(self) -> bool:
        return all(
            v is None
            for v in (
                self.heading_deg,
                self.heading_mode,
                self.altitude_ft,
                self.altitude_mode,
                self.vertical_speed_fpm,
                self.vertical_speed_mode,
                self.nav_mode,
                self.approach_mode,
                self.ap_master,
                self.nav1_freq_mhz,
                self.nav1_course_deg,
            )
        )

    def summary_ja(self) -> str:
        """Compact cockpit-style summary of set items (e.g. 'ヘディング335、HDGオン')."""
        parts: list[str] = []
        if self.heading_deg is not None:
            parts.append(f"ヘディング{self.heading_deg:03d}")
        if self.heading_mode is not None:
            parts.append(f"HDG{'オン' if self.heading_mode else 'オフ'}")
        if self.altitude_ft is not None:
            parts.append(f"高度{self.altitude_ft:,}フィート")
        if self.altitude_mode is not None:
            parts.append(f"ALT{'オン' if self.altitude_mode else 'オフ'}")
        if self.vertical_speed_fpm is not None:
            sign = "プラス" if self.vertical_speed_fpm > 0 else ("マイナス" if self.vertical_speed_fpm < 0 else "")
            parts.append(f"VS {sign}{abs(self.vertical_speed_fpm)}")
        if self.vertical_speed_mode is not None:
            parts.append(f"VS{'オン' if self.vertical_speed_mode else 'オフ'}")
        if self.nav_mode is not None:
            parts.append(f"NAV{'オン' if self.nav_mode else 'オフ'}")
        if self.approach_mode is not None:
            parts.append(f"APR{'オン' if self.approach_mode else 'オフ'}")
        if self.nav1_freq_mhz is not None:
            label = self.nav1_label or ("ILS" if self.nav1_freq_mhz < 112.0 else "NAV1")
            parts.append(f"{label} {self.nav1_freq_mhz:.2f}")
        if self.nav1_course_deg is not None:
            parts.append(f"コース{self.nav1_course_deg:03d}")
        if self.ap_master is not None:
            parts.append(f"APマスター{'オン' if self.ap_master else 'オフ'}")
        return "、".join(parts)


@dataclass(frozen=True)
class ExecutionResult:
    ok: bool
    summary_ja: str
    warnings: tuple[str, ...] = ()
    after: TelemetrySnapshot | None = None


def validate_proposal(
    raw_args: dict[str, Any],
    snapshot: TelemetrySnapshot | None,
) -> tuple[AutopilotProposal | None, str | None]:
    """Validate requested AP / NAV1 arguments against safe flight envelopes.

    Returns (command, None) if valid, or (None, warning_reason_ja) if unsafe or invalid.
    """
    heading_deg: int | None = None
    if raw_args.get("sync_heading_to_current"):
        if snapshot is None:
            return None, "現在の磁方位をテレメトリーから取得できないため、現在方位への同期ができません。"
        heading_deg = int(round(snapshot.hdg_mag_deg)) % 360
    elif raw_args.get("heading_deg") is not None:
        h = int(round(float(raw_args["heading_deg"])))
        if h < 0 or h > 360:
            return None, f"ヘディング {h}度は 0〜360度の範囲外です。"
        heading_deg = h % 360

    altitude_ft: int | None = None
    if raw_args.get("sync_altitude_to_current"):
        if snapshot is None:
            return None, "現在高度をテレメトリーから取得できません。"
        altitude_ft = max(0, int(round(snapshot.alt_msl_ft / 100.0) * 100))
    elif raw_args.get("altitude_ft") is not None:
        alt = int(round(float(raw_args["altitude_ft"])))
        if alt < MIN_ALTITUDE_FT or alt > MAX_ALTITUDE_FT:
            return (
                None,
                f"目標高度 {alt:,}フィートは安全範囲（{MIN_ALTITUDE_FT}〜{MAX_ALTITUDE_FT:,}フィート）を超えています。",
            )
        altitude_ft = alt

    vs_fpm: int | None = None
    if raw_args.get("vertical_speed_fpm") is not None:
        vs = int(round(float(raw_args["vertical_speed_fpm"])))
        if abs(vs) > MAX_ABS_VS_FPM:
            return (
                None,
                f"昇降率 {vs:+d}fpm は安全範囲（±{MAX_ABS_VS_FPM}fpm）を超えています。",
            )
        vs_fpm = vs

    nav1_freq_mhz: float | None = None
    raw_freq = raw_args.get("nav1_freq_mhz")
    if raw_freq is None:
        raw_freq = raw_args.get("ils_freq_mhz")
    if raw_freq is not None:
        freq = round(float(raw_freq), 2)
        if freq < MIN_NAV_FREQ_MHZ or freq > MAX_NAV_FREQ_MHZ:
            return (
                None,
                f"NAV1/ILS周波数 {freq:.2f} MHz は有効範囲（{MIN_NAV_FREQ_MHZ:.2f}〜{MAX_NAV_FREQ_MHZ:.2f} MHz）外です。",
            )
        nav1_freq_mhz = freq

    nav1_course_deg: int | None = None
    if raw_args.get("nav1_course_deg") is not None:
        crs = int(round(float(raw_args["nav1_course_deg"])))
        if crs < 0 or crs > 360:
            return None, f"コース {crs}度は 0〜360度の範囲外です。"
        nav1_course_deg = crs % 360

    def _opt_bool(key: str) -> bool | None:
        val = raw_args.get(key)
        return bool(val) if val is not None else None

    ap_master = _opt_bool("ap_master")
    if ap_master is True and snapshot is not None and snapshot.on_ground:
        return None, "現在は地上滑走・駐機中のため、オートパイロットマスターをオンにできません。"

    proposal = AutopilotProposal(
        heading_deg=heading_deg,
        heading_mode=_opt_bool("heading_mode"),
        altitude_ft=altitude_ft,
        altitude_mode=_opt_bool("altitude_mode"),
        vertical_speed_fpm=vs_fpm,
        vertical_speed_mode=_opt_bool("vertical_speed_mode"),
        nav_mode=_opt_bool("nav_mode"),
        approach_mode=_opt_bool("approach_mode"),
        ap_master=ap_master,
        nav1_freq_mhz=nav1_freq_mhz,
        nav1_course_deg=nav1_course_deg,
        nav1_label=str(raw_args.get("nav1_label") or "").strip(),
        readback_ja=str(raw_args.get("readback_ja") or "").strip(),
    )
    if proposal.is_empty():
        return None, "実行する設定項目が指定されていません。"
    return proposal, None


def _ang_diff(a: float, b: float) -> float:
    return abs((a - b + 180.0) % 360.0 - 180.0)


_RUNWAY_RE = re.compile(r"(?:RWY\s*|RUNWAY\s*|ILS\s*|LOC\s*|RNAV\s*|RNP\s*)?0*([1-9]|[12]\d|3[0-6])\s*([LRC])?\b", re.IGNORECASE)
_ILS_FREQ_RE = re.compile(r"\b(10[89]\.\d{1,2}|11[01]\.\d{1,2})\b")
_COURSE_TAG_RE = re.compile(r"COURSE\s*=\s*(\d{1,3})", re.IGNORECASE)
_FREQ_TAG_RE = re.compile(r"FREQ\s*=\s*(10[89]\.\d{1,2}|11[01]\.\d{1,2})", re.IGNORECASE)
_LAT_TAG_RE = re.compile(r"LAT\s*=\s*(-?\d{1,2}(?:\.\d+)?)", re.IGNORECASE)
_LON_TAG_RE = re.compile(r"LON\s*=\s*(-?\d{1,3}(?:\.\d+)?)", re.IGNORECASE)
_NEXT_ALIASES = {"", "NEXT", "NEXT_WP", "NEXT WAYPOINT", "次", "次のウェイポイント", "次のポイント"}
_DEST_ALIASES = {"DEST", "DESTINATION", "ARRIVAL", "目的地", "到着空港", "到着地"}


@dataclass(frozen=True)
class DirectToResolution:
    """Resolved virtual Direct-To target bearing & distance for HDG-mode steering."""

    label: str
    lat_deg: float
    lon_deg: float
    bearing_mag_deg: int
    distance_nm: float
    source: str

    def format_confirmation_ja(self) -> str:
        dist_str = f"{self.distance_nm:.1f}" if self.distance_nm < 10.0 else f"{self.distance_nm:.0f}"
        return f"{self.label}へ方位{self.bearing_mag_deg:03d}、距離{dist_str}マイル、HDGオン、セットしました。"


def parse_latlon_search_result(text: str) -> tuple[float, float] | None:
    """Extract decimal (lat, lon) from structured search reply 'LAT=... LON=...'."""
    if not text or "NONE" in text.upper():
        return None
    lat_m = _LAT_TAG_RE.search(text)
    lon_m = _LON_TAG_RE.search(text)
    if not lat_m or not lon_m:
        return None
    lat = float(lat_m.group(1))
    lon = float(lon_m.group(1))
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        return None
    return (lat, lon)


def _has_coords(lat: float, lon: float) -> bool:
    return abs(lat) > 0.01 or abs(lon) > 0.01


def resolve_direct_to_target(
    target: str | None,
    snapshot: TelemetrySnapshot | None,
    flight_plan: FlightPlan | None,
    facility_lookup: Callable[[str], tuple[float, float] | None] | None = None,
    web_lookup: Callable[[str], tuple[float, float] | None] | None = None,
    airport_lookup: Callable[[str], tuple[float, float] | None] | None = None,
) -> tuple[DirectToResolution | None, str | None]:
    """Resolve a target waypoint/airport and compute magnetic bearing & distance for virtual Direct-To."""
    if snapshot is None or not _has_coords(snapshot.lat_deg, snapshot.lon_deg):
        return None, "現在の自機位置をテレメトリーから取得できないため、ダイレクト方位を計算できません。"

    raw_target = (target or "").strip()
    norm_target = raw_target.upper()

    resolved_label = ""
    resolved_latlon: tuple[float, float] | None = None
    source = ""

    def _lookup_ident(ident: str) -> tuple[tuple[float, float] | None, str]:
        up = ident.strip().upper()
        if not up:
            return None, ""
        # 1. Live GPS next waypoint match
        if (
            snapshot.gps_active_plan
            and snapshot.gps_next_id.upper() == up
            and _has_coords(snapshot.gps_next_lat_deg, snapshot.gps_next_lon_deg)
        ):
            return (snapshot.gps_next_lat_deg, snapshot.gps_next_lon_deg), "LiveGPS"
        # 2. Active .PLN match
        if flight_plan is not None:
            if flight_plan.destination_id.upper() == up and flight_plan.destination_latlon is not None:
                return flight_plan.destination_latlon, "FlightPlan"
            if flight_plan.departure_id.upper() == up and flight_plan.departure_latlon is not None:
                return flight_plan.departure_latlon, "FlightPlan"
            for wp in flight_plan.waypoints:
                if wp.ident.upper() == up and wp.latlon is not None:
                    return wp.latlon, "FlightPlan"
        # 3. Worldwide OurAirports ICAO database (same source as shitami)
        if airport_lookup is not None and len(up) <= 6 and up.isalnum():
            coords = airport_lookup(up)
            if coords is not None:
                return coords, "OurAirports"
        # 4. MSFS SimConnect nearby facility cache
        if facility_lookup is not None:
            coords = facility_lookup(up)
            if coords is not None:
                return coords, "SimConnect"
        # 5. Web search fallback
        if web_lookup is not None:
            coords = web_lookup(ident.strip())
            if coords is not None:
                return coords, "WebSearch"
        return None, ""

    if norm_target in _NEXT_ALIASES:
        # 1. Live GPS active next waypoint coordinates
        if snapshot.gps_active_plan and _has_coords(snapshot.gps_next_lat_deg, snapshot.gps_next_lon_deg):
            resolved_label = snapshot.gps_next_id or "次のウェイポイント"
            resolved_latlon = (snapshot.gps_next_lat_deg, snapshot.gps_next_lon_deg)
            source = "LiveGPS"
        # 2. Live GPS next ident via .PLN / SimConnect / Web
        if resolved_latlon is None and snapshot.gps_next_id and snapshot.gps_next_id.upper() != "MOCK":
            resolved_latlon, source = _lookup_ident(snapshot.gps_next_id)
            if resolved_latlon is not None:
                resolved_label = snapshot.gps_next_id
        # 3. Nearest unpassed waypoint (or destination) in active .PLN
        if resolved_latlon is None and flight_plan is not None:
            wp_candidates: list[tuple[float, str, tuple[float, float]]] = []
            for wp in flight_plan.waypoints:
                if wp.latlon is None:
                    continue
                if wp.ident.upper() == flight_plan.departure_id.upper():
                    continue
                d_nm = haversine_nm(snapshot.lat_deg, snapshot.lon_deg, wp.latlon[0], wp.latlon[1])
                if d_nm >= 1.0:
                    wp_candidates.append((d_nm, wp.ident, wp.latlon))
            if wp_candidates:
                wp_candidates.sort(key=lambda item: item[0])
                _, resolved_label, resolved_latlon = wp_candidates[0]
                source = "FlightPlan"
            elif flight_plan.destination_latlon is not None:
                resolved_label = flight_plan.destination_id or "目的地"
                resolved_latlon = flight_plan.destination_latlon
                source = "FlightPlan"
        # 4. Fallback to destination ICAO or GPS approach airport
        if resolved_latlon is None:
            fallback_id = (
                (flight_plan.destination_id if flight_plan is not None else "")
                or snapshot.gps_approach_airport_id
            )
            if fallback_id:
                resolved_latlon, source = _lookup_ident(fallback_id)
                if resolved_latlon is not None:
                    resolved_label = fallback_id
    elif norm_target in _DEST_ALIASES:
        dest_id = (
            (flight_plan.destination_id if flight_plan is not None else "")
            or snapshot.gps_approach_airport_id
        )
        if flight_plan is not None and flight_plan.destination_latlon is not None:
            resolved_label = dest_id or "目的地"
            resolved_latlon = flight_plan.destination_latlon
            source = "FlightPlan"
        elif dest_id:
            resolved_latlon, source = _lookup_ident(dest_id)
            if resolved_latlon is not None:
                resolved_label = dest_id
    else:
        resolved_latlon, source = _lookup_ident(raw_target)
        if resolved_latlon is not None:
            resolved_label = raw_target

    if resolved_latlon is None:
        label = raw_target or "次のウェイポイント"
        return None, f"{label}の座標を確認できませんでした。向かう方位を教えていただけますか。"

    dist_nm = haversine_nm(snapshot.lat_deg, snapshot.lon_deg, resolved_latlon[0], resolved_latlon[1])
    if dist_nm < 0.15:
        return None, f"{resolved_label}のほぼ直上（距離{dist_nm:.1f}マイル）にいます。"

    true_brg = initial_bearing_deg(snapshot.lat_deg, snapshot.lon_deg, resolved_latlon[0], resolved_latlon[1])
    mag_brg = int(round(snapshot.true_to_magnetic(true_brg))) % 360
    return (
        DirectToResolution(
            label=resolved_label,
            lat_deg=resolved_latlon[0],
            lon_deg=resolved_latlon[1],
            bearing_mag_deg=mag_brg,
            distance_nm=dist_nm,
            source=source,
        ),
        None,
    )


def normalize_runway_code(raw: str | None) -> str | None:
    """Extract normalized runway code (e.g. '12L', '33', '09R') from free text or GPS approach ID."""
    if not raw:
        return None
    m = _RUNWAY_RE.search(raw.strip())
    if not m:
        return None
    num = int(m.group(1))
    des = (m.group(2) or "").upper()
    return f"{num:02d}{des}"


def parse_ils_search_result(text: str) -> tuple[float | None, int | None]:
    """Parse ILS frequency (108.00-111.95 MHz) and optional localizer course from structured/free search text."""
    if not text:
        return None, None
    freq_m = _FREQ_TAG_RE.search(text) or _ILS_FREQ_RE.search(text)
    freq: float | None = None
    if freq_m:
        val = round(float(freq_m.group(1)), 2)
        if 108.00 <= val <= 111.95:
            freq = val
    crs: int | None = None
    crs_m = _COURSE_TAG_RE.search(text)
    if crs_m:
        cval = int(crs_m.group(1))
        if 0 <= cval <= 360:
            crs = cval % 360
    return freq, crs


class AutopilotController:
    """Executes validated Autopilot & NAV1/ILS actions immediately via TelemetryMonitor's SimConnect handle."""

    def __init__(self, monitor: TelemetryMonitor, verify_delay_s: float = 0.45):
        self.monitor = monitor
        self.verify_delay_s = verify_delay_s

    def execute(self, proposal: AutopilotProposal) -> ExecutionResult:
        if proposal.is_empty():
            return ExecutionResult(ok=False, summary_ja="実行項目がありません。")

        # 1. Set radio / target bug values first before engaging hold/approach modes
        if proposal.nav1_freq_mhz is not None:
            freq_hz = int(round(proposal.nav1_freq_mhz * 1_000_000))
            self.monitor.send_event("NAV1_RADIO_SET_HZ", freq_hz)
        if proposal.nav1_course_deg is not None:
            self.monitor.send_event("VOR1_SET", proposal.nav1_course_deg % 360)
        if proposal.heading_deg is not None:
            self.monitor.send_event("HEADING_BUG_SET", proposal.heading_deg % 360)
        if proposal.altitude_ft is not None:
            self.monitor.send_event("AP_ALT_VAR_SET_ENGLISH", proposal.altitude_ft)
        if proposal.vertical_speed_fpm is not None:
            self.monitor.send_event("AP_VS_VAR_SET_ENGLISH", proposal.vertical_speed_fpm)

        # 2. Set AP modes
        if proposal.heading_mode is not None:
            self.monitor.send_event("AP_PANEL_HEADING_ON" if proposal.heading_mode else "AP_PANEL_HEADING_OFF", 0)
        if proposal.altitude_mode is not None:
            self.monitor.send_event("AP_ALT_HOLD_ON" if proposal.altitude_mode else "AP_ALT_HOLD_OFF", 0)
        if proposal.vertical_speed_mode is not None:
            self.monitor.send_event("AP_VS_ON" if proposal.vertical_speed_mode else "AP_VS_OFF", 0)
        if proposal.nav_mode is not None:
            self.monitor.send_event("AP_NAV1_HOLD_ON" if proposal.nav_mode else "AP_NAV1_HOLD_OFF", 0)
        if proposal.approach_mode is not None:
            self.monitor.send_event("AP_APR_HOLD_ON" if proposal.approach_mode else "AP_APR_HOLD_OFF", 0)
        if proposal.ap_master is not None:
            self.monitor.send_event("AUTOPILOT_ON" if proposal.ap_master else "AUTOPILOT_OFF", 0)

        if self.verify_delay_s > 0:
            time.sleep(self.verify_delay_s)

        after = self.monitor.refresh_now(timeout_s=2.0)
        if after is None:
            return ExecutionResult(
                ok=False,
                summary_ja="コマンドは送信しましたが、反映状態の再読み取りに失敗しました。",
            )

        # Fallbacks for aircraft that require alternative events
        did_fallback = False
        if proposal.heading_mode is not None and after.ap_hdg_lock != proposal.heading_mode:
            self.monitor.send_event("AP_HDG_HOLD_ON" if proposal.heading_mode else "AP_HDG_HOLD_OFF", 0)
            did_fallback = True
        if (
            proposal.nav1_freq_mhz is not None
            and abs(after.nav1_active_mhz - proposal.nav1_freq_mhz) > 0.015
        ):
            freq_hz = int(round(proposal.nav1_freq_mhz * 1_000_000))
            self.monitor.send_event("NAV1_STBY_SET_HZ", freq_hz)
            self.monitor.send_event("NAV1_RADIO_SWAP", 0)
            did_fallback = True
        if did_fallback:
            if self.verify_delay_s > 0:
                time.sleep(0.35)
            after = self.monitor.refresh_now(timeout_s=2.0) or after

        warnings: list[str] = []
        if (
            proposal.nav1_freq_mhz is not None
            and abs(after.nav1_active_mhz - proposal.nav1_freq_mhz) > 0.015
        ):
            warnings.append(f"NAV1再読取={after.nav1_active_mhz:.2f}MHz")
        if (
            proposal.nav1_course_deg is not None
            and _ang_diff(after.nav1_obs_deg, float(proposal.nav1_course_deg)) > 1.5
        ):
            warnings.append(f"CRS再読取={after.nav1_obs_deg:.0f}°")
        if proposal.heading_deg is not None and _ang_diff(after.ap_hdg_bug_deg, float(proposal.heading_deg)) > 1.5:
            warnings.append(f"HDGバグ再読取={after.ap_hdg_bug_deg:.0f}°")
        if proposal.heading_mode is not None and after.ap_hdg_lock != proposal.heading_mode:
            warnings.append(f"HDGモード={'ON' if after.ap_hdg_lock else 'OFF'}")
        if proposal.altitude_ft is not None and abs(after.ap_alt_bug_ft - float(proposal.altitude_ft)) > 50.0:
            warnings.append(f"高度バグ再読取={after.ap_alt_bug_ft:.0f}ft")
        if proposal.altitude_mode is not None and after.ap_alt_lock != proposal.altitude_mode:
            warnings.append(f"ALTモード={'ON' if after.ap_alt_lock else 'OFF'}")
        if (
            proposal.vertical_speed_fpm is not None
            and abs(after.ap_vs_bug_fpm - float(proposal.vertical_speed_fpm)) > 50.0
        ):
            warnings.append(f"VS再読取={after.ap_vs_bug_fpm:+.0f}fpm")
        if proposal.vertical_speed_mode is not None and after.ap_vs_lock != proposal.vertical_speed_mode:
            warnings.append(f"VSモード={'ON' if after.ap_vs_lock else 'OFF'}")
        if proposal.nav_mode is not None and after.ap_nav_lock != proposal.nav_mode:
            warnings.append(f"NAVモード={'ON' if after.ap_nav_lock else 'OFF'}")
        if proposal.approach_mode is not None and after.ap_apr_lock != proposal.approach_mode:
            warnings.append(f"APRモード={'ON' if after.ap_apr_lock else 'OFF'}")
        if proposal.ap_master is not None and after.ap_master != proposal.ap_master:
            warnings.append(f"APマスター={'ON' if after.ap_master else 'OFF'}")

        if not warnings:
            return ExecutionResult(
                ok=True,
                summary_ja=f"{proposal.summary_ja()}、セットしました。",
                after=after,
            )
        return ExecutionResult(
            ok=False,
            summary_ja=f"コマンドを送信しましたが一部未反映です（{', '.join(warnings)}）。",
            warnings=tuple(warnings),
            after=after,
        )

    def execute_overhead_switches(self, cmd: OverheadSwitchCommand) -> ExecutionResult:
        """Immediately set overhead lights, No Smoking, and Seatbelt switches with read-back verification.

        Prefers MSFS 2024 SimConnect Input Events (B-vars such as AIRLINER_NO_SMOKING, AIRLINER_SEATBELTS,
        LIGHTING_LANDING_1, etc.) so 3D cockpit overhead switches and cabin signs actuate reliably; falls back
        to standard SimConnect K-events on legacy aircraft or older SimConnect.dll builds.
        """
        if cmd.is_empty():
            return ExecutionResult(ok=False, summary_ja="操作するスイッチが指定されていません。")

        # Refresh current state first so toggle-only fallback events remain idempotent
        before = self.monitor.refresh_now(timeout_s=1.5) or self.monitor.get_snapshot()

        # Preload aircraft Input Events if supported by the loaded SimConnect.dll
        if self.monitor.has_input_events:
            self.monitor.list_input_events(refresh=False, timeout_s=1.5)

        used_input_events: dict[str, tuple[str, int]] = {}
        for field_name, evt_name, is_set_event, snap_attr, _label, ie_candidates in _OVERHEAD_SWITCH_SPECS:
            desired = getattr(cmd, field_name)
            if desired is None:
                continue

            ie_match = self.monitor.resolve_input_event(ie_candidates) if ie_candidates else None
            if ie_match is not None and self.monitor.set_input_event_value(ie_match[1], 1.0 if desired else 0.0):
                used_input_events[field_name] = ie_match
                continue

            if is_set_event:
                self.monitor.send_event(evt_name, 1 if desired else 0)
            else:
                curr = getattr(before, snap_attr, None) if before is not None else None
                if curr is None or bool(curr) != bool(desired):
                    self.monitor.send_event(evt_name, 0)

        if self.verify_delay_s > 0:
            time.sleep(self.verify_delay_s)

        after = self.monitor.refresh_now(timeout_s=2.0)
        if after is None:
            return ExecutionResult(
                ok=False,
                summary_ja="コマンドは送信しましたが、反映状態の再読み取りに失敗しました。",
            )

        warnings: list[str] = []
        for field_name, _evt_name, _is_set, snap_attr, label, _ie_candidates in _OVERHEAD_SWITCH_SPECS:
            desired = getattr(cmd, field_name)
            if desired is None:
                continue
            if field_name in used_input_events:
                ie_val = self.monitor.get_input_event_value(used_input_events[field_name][1], timeout_s=1.0)
                if ie_val is not None:
                    actual_on = ie_val >= 0.5
                    if actual_on != bool(desired):
                        warnings.append(f"{label}={'ON' if actual_on else 'OFF'}")
                    continue
            actual = getattr(after, snap_attr, None)
            if actual is not None and bool(actual) != bool(desired):
                warnings.append(f"{label}={'ON' if actual else 'OFF'}")

        if not warnings:
            return ExecutionResult(
                ok=True,
                summary_ja=f"{cmd.summary_ja()}、セットしました。",
                after=after,
            )
        return ExecutionResult(
            ok=False,
            summary_ja=f"コマンドを送信しましたが一部未反映です（{', '.join(warnings)}）。",
            warnings=tuple(warnings),
            after=after,
        )


_OVERHEAD_SWITCH_SPECS: tuple[tuple[str, str, bool, str, str, tuple[str, ...]], ...] = (
    ("landing_lights", "LANDING_LIGHTS_SET", True, "landing_lights_on", "着陸灯", ("LIGHTING_LANDING_1", "LIGHTING_LANDING")),
    ("taxi_lights", "TAXI_LIGHTS_SET", True, "taxi_lights_on", "タキシング灯", ("LIGHTING_TAXI_1", "LIGHTING_TAXI")),
    ("beacon_lights", "BEACON_LIGHTS_SET", True, "beacon_lights_on", "ビーコンライト", ("LIGHTING_BEACON_1", "LIGHTING_BEACON")),
    ("nav_lights", "NAV_LIGHTS_SET", True, "nav_lights_on", "ナビライト", ("LIGHTING_NAV_1", "LIGHTING_NAV")),
    ("strobe_lights", "STROBES_SET", True, "strobe_lights_on", "ストロボライト", ("LIGHTING_STROBE_1", "LIGHTING_STROBE")),
    (
        "recognition_lights",
        "TOGGLE_RECOGNITION_LIGHTS",
        False,
        "recognition_lights_on",
        "レコグニションライト",
        ("LIGHTING_RECOGNITION_1", "LIGHTING_RECOGNITION"),
    ),
    ("wing_lights", "TOGGLE_WING_LIGHTS", False, "wing_lights_on", "ウィングライト", ("LIGHTING_WING_1", "LIGHTING_WING")),
    ("logo_lights", "TOGGLE_LOGO_LIGHTS", False, "logo_lights_on", "ロゴライト", ("LIGHTING_LOGO_1", "LIGHTING_LOGO")),
    (
        "no_smoking",
        "CABIN_NO_SMOKING_ALERT_SWITCH_TOGGLE",
        False,
        "no_smoking_on",
        "禁煙サイン",
        ("AIRLINER_NO_SMOKING", "PASSENGER_NO_SMOKING", "CABIN_NO_SMOKING", "NO_SMOKING"),
    ),
    (
        "seatbelts",
        "CABIN_SEATBELTS_ALERT_SWITCH_TOGGLE",
        False,
        "seatbelts_on",
        "シートベルトサイン",
        ("AIRLINER_SEATBELTS", "PASSENGER_SEATBELTS", "CABIN_SEATBELTS", "SEATBELTS"),
    ),
)


@dataclass(frozen=True)
class OverheadSwitchCommand:
    """Validated overhead panel switch bundle (lights, No Smoking, and Seatbelt signs)."""

    landing_lights: bool | None = None
    taxi_lights: bool | None = None
    beacon_lights: bool | None = None
    nav_lights: bool | None = None
    strobe_lights: bool | None = None
    recognition_lights: bool | None = None
    wing_lights: bool | None = None
    logo_lights: bool | None = None
    no_smoking: bool | None = None
    seatbelts: bool | None = None

    def is_empty(self) -> bool:
        return all(getattr(self, f) is None for f, *_ in _OVERHEAD_SWITCH_SPECS)

    def summary_ja(self) -> str:
        parts: list[str] = []
        for field_name, _evt, _is_set, _attr, label, _ie_candidates in _OVERHEAD_SWITCH_SPECS:
            val = getattr(self, field_name)
            if val is not None:
                parts.append(f"{label}{'オン' if val else 'オフ'}")
        return "、".join(parts)


def validate_overhead_switches(raw_args: dict[str, Any]) -> tuple[OverheadSwitchCommand | None, str | None]:
    """Parse requested overhead light / cabin sign switches into an OverheadSwitchCommand."""
    kwargs: dict[str, bool | None] = {}
    for field_name, *_ in _OVERHEAD_SWITCH_SPECS:
        val = raw_args.get(field_name)
        kwargs[field_name] = bool(val) if val is not None else None
    cmd = OverheadSwitchCommand(**kwargs)
    if cmd.is_empty():
        return None, "操作するライトまたはキャビンサインを指定してください。"
    return cmd, None
