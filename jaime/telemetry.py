"""Category 2 (Co-pilot Glass Cockpit): Continuous SimConnect telemetry, mission tracking, and ILS lookup."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from ctypes import addressof, c_char, sizeof
from dataclasses import dataclass
import math
from pathlib import Path
import re
import struct
import threading
import time
from typing import Any

from simconnect import (
    DATA_FACILITY_AIRPORT,
    DATA_FACILITY_NDB,
    DATA_FACILITY_VOR,
    DATA_FACILITY_WAYPOINT,
    FACILITY_LIST_TYPE_AIRPORT,
    FACILITY_LIST_TYPE_NDB,
    FACILITY_LIST_TYPE_VOR,
    FACILITY_LIST_TYPE_WAYPOINT,
    MockSimConnect,
    RECV_AIRPORT_LIST,
    RECV_EVENT,
    RECV_EVENT_FILENAME,
    RECV_FACILITIES_LIST,
    RECV_ID_VOR_LIST_HAS_GLIDE_SLOPE,
    RECV_ID_VOR_LIST_HAS_LOCALIZER,
    RECV_NDB_LIST,
    RECV_SYSTEM_STATE,
    RECV_VOR_LIST,
    RECV_WAYPOINT_LIST,
    SimConnect,
)

NM_PER_METER = 1.0 / 1852.0
EARTH_RADIUS_NM = 3440.065

_SYS_EVT_FLIGHT_LOADED = 9101
_SYS_EVT_FLIGHT_PLAN_ACTIVATED = 9102
_SYS_EVT_FLIGHT_PLAN_DEACTIVATED = 9103

GLASS_COCKPIT_SIMVARS: list[dict[str, str]] = [
    {"name": "TITLE"},
    {"name": "PLANE LATITUDE", "units": "degrees"},
    {"name": "PLANE LONGITUDE", "units": "degrees"},
    {"name": "PLANE ALTITUDE", "units": "feet"},
    {"name": "PLANE ALT ABOVE GROUND", "units": "feet"},
    {"name": "PLANE ALT ABOVE GROUND MINUS CG", "units": "feet"},
    {"name": "RADIO HEIGHT", "units": "feet"},
    {"name": "AIRSPEED INDICATED", "units": "knots"},
    {"name": "AIRSPEED BARBER POLE", "units": "knots"},
    {"name": "GROUND VELOCITY", "units": "knots"},
    {"name": "VERTICAL SPEED", "units": "feet per minute"},
    {"name": "PLANE HEADING DEGREES MAGNETIC", "units": "degrees"},
    {"name": "PLANE HEADING DEGREES TRUE", "units": "degrees"},
    {"name": "PLANE PITCH DEGREES", "units": "degrees"},
    {"name": "PLANE BANK DEGREES", "units": "degrees"},
    {"name": "SIM ON GROUND", "units": "bool"},
    {"name": "AUTOPILOT MASTER", "units": "bool"},
    {"name": "AUTOPILOT FLIGHT DIRECTOR ACTIVE", "units": "bool"},
    {"name": "AUTOPILOT HEADING LOCK", "units": "bool"},
    {"name": "AUTOPILOT HEADING LOCK DIR", "units": "degrees"},
    {"name": "AUTOPILOT ALTITUDE LOCK", "units": "bool"},
    {"name": "AUTOPILOT ALTITUDE LOCK VAR", "units": "feet"},
    {"name": "AUTOPILOT VERTICAL HOLD", "units": "bool"},
    {"name": "AUTOPILOT VERTICAL HOLD VAR", "units": "feet per minute"},
    {"name": "AUTOPILOT NAV1 LOCK", "units": "bool"},
    {"name": "AUTOPILOT APPROACH HOLD", "units": "bool"},
    {"name": "NAV ACTIVE FREQUENCY:1", "units": "MHz"},
    {"name": "NAV STANDBY FREQUENCY:1", "units": "MHz"},
    {"name": "NAV IDENT:1"},
    {"name": "NAV OBS:1", "units": "degrees"},
    {"name": "NAV HAS LOCALIZER:1", "units": "bool"},
    {"name": "NAV HAS GLIDE SLOPE:1", "units": "bool"},
    {"name": "FLAPS HANDLE PERCENT", "units": "percent"},
    {"name": "GEAR HANDLE POSITION", "units": "bool"},
    {"name": "GEAR TOTAL PCT EXTENDED", "units": "percent"},
    {"name": "OVERSPEED WARNING", "units": "bool"},
    {"name": "STALL WARNING", "units": "bool"},
    {"name": "LIGHT LANDING", "units": "bool"},
    {"name": "LIGHT TAXI", "units": "bool"},
    {"name": "LIGHT BEACON", "units": "bool"},
    {"name": "LIGHT NAV", "units": "bool"},
    {"name": "LIGHT STROBE", "units": "bool"},
    {"name": "LIGHT RECOGNITION", "units": "bool"},
    {"name": "LIGHT WING", "units": "bool"},
    {"name": "LIGHT LOGO", "units": "bool"},
    {"name": "CABIN NO SMOKING ALERT SWITCH", "units": "bool"},
    {"name": "CABIN SEATBELTS ALERT SWITCH", "units": "bool"},
    # Live GPS / Flight plan progress SimVars
    {"name": "GPS IS ACTIVE FLIGHT PLAN", "units": "bool"},
    {"name": "GPS FLIGHT PLAN WP COUNT", "units": "number"},
    {"name": "GPS FLIGHT PLAN WP INDEX", "units": "number"},
    {"name": "GPS WP PREV ID"},
    {"name": "GPS WP NEXT ID"},
    {"name": "GPS WP NEXT LAT", "units": "degrees"},
    {"name": "GPS WP NEXT LON", "units": "degrees"},
    {"name": "GPS WP BEARING", "units": "degrees"},
    {"name": "GPS WP DISTANCE", "units": "meters"},
    {"name": "GPS WP DESIRED TRACK", "units": "degrees"},
    {"name": "GPS WP ETE", "units": "seconds"},
    {"name": "GPS ETE", "units": "seconds"},
    {"name": "GPS APPROACH AIRPORT ID"},
    {"name": "GPS APPROACH APPROACH ID"},
    {"name": "GPS APPROACH TRANSITION ID"},
    {"name": "GPS IS APPROACH LOADED", "units": "bool"},
    {"name": "GPS IS APPROACH ACTIVE", "units": "bool"},
]


def haversine_nm(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance between two lat/lon coordinates in nautical miles."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    return 2.0 * EARTH_RADIUS_NM * math.asin(min(1.0, math.sqrt(max(0.0, a))))


def initial_bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Initial great-circle true bearing from (lat1, lon1) to (lat2, lon2) in degrees [0, 360)."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    x = math.sin(dl) * math.cos(p2)
    y = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return math.degrees(math.atan2(x, y)) % 360.0


def format_clock_direction_ja(relative_bearing_deg: float) -> tuple[str, int]:
    """Convert nose-relative bearing [0, 360) into 36-sector clock direction in Japanese.

    12 o'clock = straight ahead (0 deg). Each 10-degree sector (0..35) maps to
    '<hour>時', '<hour>時より少し右' (+10 deg), or '<hour>時より少し左' (-10 deg).
    Example: 100 deg -> sector 10 -> ('3時より少し右', 10).
    """
    sector = int(round((relative_bearing_deg % 360.0) / 10.0)) % 36
    hour_idx = ((sector + 1) // 3) % 12
    hour = 12 if hour_idx == 0 else hour_idx
    offset_code = (sector + 1) % 3  # 0: -10 deg (少し左), 1: 0 deg (ちょうど), 2: +10 deg (少し右)
    if offset_code == 0:
        return (f"{hour}時より少し左", sector)
    if offset_code == 2:
        return (f"{hour}時より少し右", sector)
    return (f"{hour}時", sector)


def relative_bearing_to_target_deg(
    snapshot: TelemetrySnapshot,
    target_lat_deg: float,
    target_lon_deg: float,
) -> float:
    """Compute relative bearing [0, 360) from aircraft nose (0 = dead ahead, 90 = right) to target."""
    true_brg = initial_bearing_deg(snapshot.lat_deg, snapshot.lon_deg, target_lat_deg, target_lon_deg)
    if snapshot.hdg_true_deg is not None:
        return (true_brg - snapshot.hdg_true_deg) % 360.0
    mag_brg = snapshot.true_to_magnetic(true_brg)
    return (mag_brg - snapshot.hdg_mag_deg) % 360.0


def _ang_diff_deg(a: float, b: float) -> float:
    return abs((a - b + 180.0) % 360.0 - 180.0)


def _fmt_ete(seconds: float) -> str:
    if seconds <= 0:
        return "--"
    total_s = int(round(seconds))
    h, rem = divmod(total_s, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}時間{m:02d}分"
    if m > 0:
        return f"{m}分{s:02d}秒"
    return f"{s}秒"


def _decode_cstr(raw: bytes | str) -> str:
    if isinstance(raw, bytes):
        return raw.split(b"\x00", 1)[0].decode("utf-8", errors="replace").strip()
    return str(raw).strip()


def _parse_runway_heading(runway: str | None) -> float | None:
    if not runway:
        return None
    m = re.search(r"(\d{1,2})", runway.upper())
    if not m:
        return None
    num = int(m.group(1))
    if not (1 <= num <= 36):
        return None
    return float((num % 36) * 10)


@dataclass(frozen=True)
class IlsFacility:
    """ILS / Localizer entry resolved from MSFS SimConnect facility database."""

    ident: str
    freq_mhz: float
    localizer_deg: float
    has_glideslope: bool
    lat_deg: float
    lon_deg: float
    distance_nm: float | None = None


def parse_vor_facility_entries(
    payload: bytes,
    array_size: int,
) -> list[IlsFacility]:
    """Decode SIMCONNECT_DATA_FACILITY_VOR entries robustly across pack(1) and aligned MSFS layouts."""
    if array_size <= 0 or not payload:
        return []
    stride = len(payload) // array_size
    if stride < sizeof(DATA_FACILITY_VOR):
        return []

    results: list[IlsFacility] = []
    for i in range(array_size):
        chunk = payload[i * stride : (i + 1) * stride]
        if len(chunk) < 77:
            continue

        # Try pack(1) layout first (9-byte ICAO + 3*double + float + DWORD + DWORD + float = 49 bytes)
        # Fallback to 8-byte aligned layout (9-byte ICAO + 3-byte pad = offset 12, or 12/16-byte header)
        parsed: IlsFacility | None = None
        for coord_offset in (9, 12, 16):
            if coord_offset + 40 > len(chunk):
                continue
            try:
                lat, lon, _alt, _magvar, freq_hz, flags, loc_deg = struct.unpack_from(
                    "<dddfIIf", chunk, coord_offset
                )
            except struct.error:
                continue
            freq_mhz = freq_hz / 1_000_000.0
            if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
                continue
            if not (108.0 <= freq_mhz <= 118.0):
                continue
            if not (flags & RECV_ID_VOR_LIST_HAS_LOCALIZER):
                continue
            if not (-360.0 <= loc_deg <= 720.0):
                continue
            ident = _decode_cstr(chunk[: min(coord_offset, 9)])
            parsed = IlsFacility(
                ident=ident,
                freq_mhz=round(freq_mhz, 2),
                localizer_deg=float(loc_deg) % 360.0,
                has_glideslope=bool(flags & RECV_ID_VOR_LIST_HAS_GLIDE_SLOPE),
                lat_deg=lat,
                lon_deg=lon,
            )
            break
        if parsed is not None:
            results.append(parsed)
    return results


def parse_facility_coord_entries(
    payload: bytes,
    array_size: int,
    min_entry_size: int | None = None,
) -> dict[str, tuple[float, float]]:
    """Decode any SIMCONNECT_DATA_FACILITY_* list (Airport/Waypoint/NDB/VOR) into {IDENT: (lat, lon)}."""
    if array_size <= 0 or not payload:
        return {}
    stride = len(payload) // array_size
    min_sz = min_entry_size if min_entry_size is not None else sizeof(DATA_FACILITY_AIRPORT)
    if stride < min_sz:
        return {}

    coords: dict[str, tuple[float, float]] = {}
    for i in range(array_size):
        chunk = payload[i * stride : (i + 1) * stride]
        if len(chunk) < 33:
            continue
        for coord_offset in (9, 12, 16):
            if coord_offset + 24 > len(chunk):
                continue
            try:
                lat, lon, _alt = struct.unpack_from("<ddd", chunk, coord_offset)
            except struct.error:
                continue
            if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
                continue
            ident = _decode_cstr(chunk[: min(coord_offset, 9)]).upper()
            if ident:
                coords[ident] = (lat, lon)
            break
    return coords


def parse_airport_facility_entries(
    payload: bytes,
    array_size: int,
) -> dict[str, tuple[float, float]]:
    """Decode SIMCONNECT_DATA_FACILITY_AIRPORT entries into {ICAO: (lat, lon)}."""
    return parse_facility_coord_entries(payload, array_size, min_entry_size=sizeof(DATA_FACILITY_AIRPORT))


def select_best_ils(
    candidates: list[IlsFacility],
    runway: str | None = None,
    target_latlon: tuple[float, float] | None = None,
    max_distance_nm: float = 8.0,
) -> IlsFacility | None:
    """Choose the best matching ILS localizer for a target airport position and runway."""
    if not candidates:
        return None
    rwy_hdg = _parse_runway_heading(runway)
    scored: list[tuple[float, IlsFacility]] = []

    for cand in candidates:
        # Standard ILS band is 108.10-111.95 MHz
        if not (108.0 <= cand.freq_mhz <= 112.0):
            continue
        dist_nm: float | None = None
        if target_latlon is not None:
            dist_nm = haversine_nm(target_latlon[0], target_latlon[1], cand.lat_deg, cand.lon_deg)
            if dist_nm > max_distance_nm:
                continue
        hdg_pen = 0.0
        if rwy_hdg is not None:
            diff = _ang_diff_deg(cand.localizer_deg, rwy_hdg)
            if diff > 40.0:
                continue
            hdg_pen = diff
        gs_bonus = -5.0 if cand.has_glideslope else 0.0
        score = hdg_pen * 2.0 + (dist_nm or 0.0) * 3.0 + gs_bonus
        scored.append(
            (
                score,
                IlsFacility(
                    ident=cand.ident,
                    freq_mhz=cand.freq_mhz,
                    localizer_deg=cand.localizer_deg,
                    has_glideslope=cand.has_glideslope,
                    lat_deg=cand.lat_deg,
                    lon_deg=cand.lon_deg,
                    distance_nm=dist_nm,
                ),
            )
        )

    if not scored:
        return None
    scored.sort(key=lambda item: item[0])
    return scored[0][1]


@dataclass(frozen=True)
class TelemetrySnapshot:
    timestamp: float
    connected: bool
    title: str
    lat_deg: float
    lon_deg: float
    alt_msl_ft: float
    alt_agl_ft: float
    ias_kt: float
    gs_kt: float
    vs_fpm: float
    hdg_mag_deg: float
    pitch_deg: float
    bank_deg: float
    on_ground: bool
    ap_master: bool
    fd_active: bool
    ap_hdg_lock: bool
    ap_hdg_bug_deg: float
    ap_alt_lock: bool
    ap_alt_bug_ft: float
    ap_vs_lock: bool
    ap_vs_bug_fpm: float
    ap_nav_lock: bool
    flaps_pct: float
    gear_down: bool
    ap_apr_lock: bool = False
    nav1_active_mhz: float = 0.0
    nav1_standby_mhz: float = 0.0
    nav1_ident: str = ""
    nav1_obs_deg: float = 0.0
    nav1_has_loc: bool = False
    nav1_has_gs: bool = False
    gps_active_plan: bool = False
    gps_wp_count: int = 0
    gps_wp_index: int = 0
    gps_prev_id: str = ""
    gps_next_id: str = ""
    gps_next_lat_deg: float = 0.0
    gps_next_lon_deg: float = 0.0
    gps_wp_bearing_deg: float | None = None
    gps_wp_distance_nm: float = 0.0
    gps_desired_track_deg: float = 0.0
    gps_wp_ete_s: float = 0.0
    gps_total_ete_s: float = 0.0
    gps_approach_airport_id: str = ""
    gps_approach_id: str = ""
    gps_approach_transition_id: str = ""
    gps_is_approach_loaded: bool = False
    gps_is_approach_active: bool = False
    hdg_true_deg: float | None = None
    alt_agl_minus_cg_ft: float | None = None
    radio_height_ft: float | None = None
    gear_extended_pct: float | None = None
    barber_pole_kt: float | None = None
    overspeed_warning: bool = False
    stall_warning: bool = False
    landing_lights_on: bool | None = None
    taxi_lights_on: bool | None = None
    beacon_lights_on: bool | None = None
    nav_lights_on: bool | None = None
    strobe_lights_on: bool | None = None
    recognition_lights_on: bool | None = None
    wing_lights_on: bool | None = None
    logo_lights_on: bool | None = None
    no_smoking_on: bool | None = None
    seatbelts_on: bool | None = None

    def true_to_magnetic(self, true_deg: float) -> float:
        """Convert true bearing to magnetic heading using live MSFS magnetic variation."""
        if self.hdg_true_deg is None:
            return true_deg % 360.0
        mag_offset = (self.hdg_mag_deg - self.hdg_true_deg + 180.0) % 360.0 - 180.0
        return (true_deg + mag_offset) % 360.0

    def magnetic_to_true(self, mag_deg: float) -> float:
        """Convert magnetic heading to true heading using live MSFS magnetic variation."""
        if self.hdg_true_deg is None:
            return mag_deg % 360.0
        mag_offset = (self.hdg_mag_deg - self.hdg_true_deg + 180.0) % 360.0 - 180.0
        return (mag_deg - mag_offset) % 360.0

    def wheel_agl_ft(self, gear_height_estimate_ft: float = 5.5) -> float:
        """Estimated main-wheel height above surface in feet (PC-12 NGX measured static CG height ~5.5 ft)."""
        if self.alt_agl_minus_cg_ft is not None:
            return max(0.0, self.alt_agl_minus_cg_ft)
        if self.radio_height_ft is not None:
            return max(0.0, self.radio_height_ft)
        return max(0.0, self.alt_agl_ft - gear_height_estimate_ft)

    @property
    def gear_down_and_locked(self) -> bool:
        """True when landing gear is extended and locked (handles both 0..1 ratio and 0..100 percent from MSFS)."""
        if self.gear_extended_pct is not None:
            val = self.gear_extended_pct
            # MSFS 2024 SimConnect returns GEAR TOTAL PCT EXTENDED in 0.0..1.0 even with units='percent'
            if 0.0 <= val <= 1.05:
                return val >= 0.95
            return val >= 95.0
        return self.gear_down

    @classmethod
    def from_simdata(cls, data: dict[str, Any], ts: float | None = None) -> TelemetrySnapshot:
        dist_m = float(data.get("GPS WP DISTANCE") or 0.0)
        raw_true_hdg = data.get("PLANE HEADING DEGREES TRUE")
        raw_wp_brg = data.get("GPS WP BEARING")
        raw_agl_cg = data.get("PLANE ALT ABOVE GROUND MINUS CG")
        raw_radio_h = data.get("RADIO HEIGHT")
        raw_gear_pct = data.get("GEAR TOTAL PCT EXTENDED")
        raw_barber = data.get("AIRSPEED BARBER POLE")
        raw_ldg_light = data.get("LIGHT LANDING")
        raw_taxi_light = data.get("LIGHT TAXI")
        raw_bcn_light = data.get("LIGHT BEACON")
        raw_nav_light = data.get("LIGHT NAV")
        raw_str_light = data.get("LIGHT STROBE")
        raw_rec_light = data.get("LIGHT RECOGNITION")
        raw_wng_light = data.get("LIGHT WING")
        raw_lgo_light = data.get("LIGHT LOGO")
        raw_no_smk = data.get("CABIN NO SMOKING ALERT SWITCH")
        raw_seatbelt = data.get("CABIN SEATBELTS ALERT SWITCH")
        return cls(
            timestamp=ts if ts is not None else time.time(),
            connected=True,
            title=str(data.get("TITLE") or "Unknown Aircraft"),
            lat_deg=float(data.get("PLANE LATITUDE") or 0.0),
            lon_deg=float(data.get("PLANE LONGITUDE") or 0.0),
            alt_msl_ft=float(data.get("PLANE ALTITUDE") or 0.0),
            alt_agl_ft=float(data.get("PLANE ALT ABOVE GROUND") or 0.0),
            alt_agl_minus_cg_ft=float(raw_agl_cg) if raw_agl_cg is not None else None,
            radio_height_ft=float(raw_radio_h) if raw_radio_h is not None else None,
            ias_kt=float(data.get("AIRSPEED INDICATED") or 0.0),
            barber_pole_kt=float(raw_barber) if raw_barber is not None else None,
            gs_kt=float(data.get("GROUND VELOCITY") or 0.0),
            vs_fpm=float(data.get("VERTICAL SPEED") or 0.0),
            hdg_mag_deg=float(data.get("PLANE HEADING DEGREES MAGNETIC") or 0.0) % 360.0,
            hdg_true_deg=(float(raw_true_hdg) % 360.0) if raw_true_hdg is not None else None,
            pitch_deg=float(data.get("PLANE PITCH DEGREES") or 0.0),
            bank_deg=float(data.get("PLANE BANK DEGREES") or 0.0),
            on_ground=bool(data.get("SIM ON GROUND")),
            ap_master=bool(data.get("AUTOPILOT MASTER")),
            fd_active=bool(data.get("AUTOPILOT FLIGHT DIRECTOR ACTIVE")),
            ap_hdg_lock=bool(data.get("AUTOPILOT HEADING LOCK")),
            ap_hdg_bug_deg=float(data.get("AUTOPILOT HEADING LOCK DIR") or 0.0) % 360.0,
            ap_alt_lock=bool(data.get("AUTOPILOT ALTITUDE LOCK")),
            ap_alt_bug_ft=float(data.get("AUTOPILOT ALTITUDE LOCK VAR") or 0.0),
            ap_vs_lock=bool(data.get("AUTOPILOT VERTICAL HOLD")),
            ap_vs_bug_fpm=float(data.get("AUTOPILOT VERTICAL HOLD VAR") or 0.0),
            ap_nav_lock=bool(data.get("AUTOPILOT NAV1 LOCK")),
            ap_apr_lock=bool(data.get("AUTOPILOT APPROACH HOLD")),
            nav1_active_mhz=float(data.get("NAV ACTIVE FREQUENCY:1") or 0.0),
            nav1_standby_mhz=float(data.get("NAV STANDBY FREQUENCY:1") or 0.0),
            nav1_ident=str(data.get("NAV IDENT:1") or "").strip(),
            nav1_obs_deg=float(data.get("NAV OBS:1") or 0.0) % 360.0,
            nav1_has_loc=bool(data.get("NAV HAS LOCALIZER:1")),
            nav1_has_gs=bool(data.get("NAV HAS GLIDE SLOPE:1")),
            flaps_pct=float(data.get("FLAPS HANDLE PERCENT") or 0.0),
            gear_down=bool(data.get("GEAR HANDLE POSITION")),
            gear_extended_pct=float(raw_gear_pct) if raw_gear_pct is not None else None,
            overspeed_warning=bool(data.get("OVERSPEED WARNING")),
            stall_warning=bool(data.get("STALL WARNING")),
            landing_lights_on=bool(raw_ldg_light) if raw_ldg_light is not None else None,
            taxi_lights_on=bool(raw_taxi_light) if raw_taxi_light is not None else None,
            beacon_lights_on=bool(raw_bcn_light) if raw_bcn_light is not None else None,
            nav_lights_on=bool(raw_nav_light) if raw_nav_light is not None else None,
            strobe_lights_on=bool(raw_str_light) if raw_str_light is not None else None,
            recognition_lights_on=bool(raw_rec_light) if raw_rec_light is not None else None,
            wing_lights_on=bool(raw_wng_light) if raw_wng_light is not None else None,
            logo_lights_on=bool(raw_lgo_light) if raw_lgo_light is not None else None,
            no_smoking_on=bool(raw_no_smk) if raw_no_smk is not None else None,
            seatbelts_on=bool(raw_seatbelt) if raw_seatbelt is not None else None,
            gps_active_plan=bool(data.get("GPS IS ACTIVE FLIGHT PLAN")),
            gps_wp_count=int(round(float(data.get("GPS FLIGHT PLAN WP COUNT") or 0.0))),
            gps_wp_index=int(round(float(data.get("GPS FLIGHT PLAN WP INDEX") or 0.0))),
            gps_prev_id=str(data.get("GPS WP PREV ID") or "").strip(),
            gps_next_id=str(data.get("GPS WP NEXT ID") or "").strip(),
            gps_next_lat_deg=float(data.get("GPS WP NEXT LAT") or 0.0),
            gps_next_lon_deg=float(data.get("GPS WP NEXT LON") or 0.0),
            gps_wp_bearing_deg=(float(raw_wp_brg) % 360.0) if raw_wp_brg is not None else None,
            gps_wp_distance_nm=dist_m * NM_PER_METER,
            gps_desired_track_deg=float(data.get("GPS WP DESIRED TRACK") or 0.0) % 360.0,
            gps_wp_ete_s=float(data.get("GPS WP ETE") or 0.0),
            gps_total_ete_s=float(data.get("GPS ETE") or 0.0),
            gps_approach_airport_id=str(data.get("GPS APPROACH AIRPORT ID") or "").strip(),
            gps_approach_id=str(data.get("GPS APPROACH APPROACH ID") or "").strip(),
            gps_approach_transition_id=str(data.get("GPS APPROACH TRANSITION ID") or "").strip(),
            gps_is_approach_loaded=bool(data.get("GPS IS APPROACH LOADED")),
            gps_is_approach_active=bool(data.get("GPS IS APPROACH ACTIVE")),
        )

    def to_glass_cockpit_text(self) -> str:
        """Format as concise co-pilot PFD/MFD state for Gemini context."""
        # SimConnect sign convention: negative pitch = nose up, negative bank = right bank
        nose_dir = "機首上げ" if self.pitch_deg < -0.5 else ("機首下げ" if self.pitch_deg > 0.5 else "水平")
        bank_dir = "右バンク" if self.bank_deg < -1.0 else ("左バンク" if self.bank_deg > 1.0 else "水平")
        ap_modes = []
        if self.ap_hdg_lock:
            ap_modes.append("HDG")
        if self.ap_nav_lock:
            ap_modes.append("NAV")
        if self.ap_apr_lock:
            ap_modes.append("APR")
        if self.ap_alt_lock:
            ap_modes.append("ALT")
        if self.ap_vs_lock:
            ap_modes.append("VS")
        modes_str = "+".join(ap_modes) if ap_modes else "なし"

        lines = [
            f"機体: {self.title} ({'地上' if self.on_ground else '飛行中'})",
            f"位置: 北緯/南緯 {self.lat_deg:.5f}, 東経/西経 {self.lon_deg:.5f}",
            f"高度: 海抜 {self.alt_msl_ft:.0f} ft (対地 AGL {self.alt_agl_ft:.0f} ft)",
            f"速度: IAS {self.ias_kt:.0f} kt / 対地速度 GS {self.gs_kt:.0f} kt / 昇降率 VS {self.vs_fpm:+.0f} fpm",
            f"方位・姿勢: 磁方位 {self.hdg_mag_deg:05.1f}° ({nose_dir} {abs(self.pitch_deg):.1f}°, {bank_dir} {abs(self.bank_deg):.1f}°)",
            f"オートパイロット: Master={'ON' if self.ap_master else 'OFF'} / FD={'ON' if self.fd_active else 'OFF'} / 稼働モード={modes_str}",
            f"AP目標値: HDGバグ={self.ap_hdg_bug_deg:03.0f}° / 目標高度={self.ap_alt_bug_ft:.0f} ft / 目標VS={self.ap_vs_bug_fpm:+.0f} fpm",
            f"機体構成: フラップ {self.flaps_pct:.0f}% / ギア={'ダウン' if self.gear_down else 'アップ'}",
        ]

        overhead_parts: list[str] = []
        if self.landing_lights_on is not None:
            overhead_parts.append(f"着陸灯={'ON' if self.landing_lights_on else 'OFF'}")
        if self.taxi_lights_on is not None:
            overhead_parts.append(f"タキシー灯={'ON' if self.taxi_lights_on else 'OFF'}")
        if self.beacon_lights_on is not None:
            overhead_parts.append(f"ビーコン={'ON' if self.beacon_lights_on else 'OFF'}")
        if self.nav_lights_on is not None:
            overhead_parts.append(f"NAV灯={'ON' if self.nav_lights_on else 'OFF'}")
        if self.strobe_lights_on is not None:
            overhead_parts.append(f"ストロボ={'ON' if self.strobe_lights_on else 'OFF'}")
        if self.no_smoking_on is not None:
            overhead_parts.append(f"禁煙={'ON' if self.no_smoking_on else 'OFF'}")
        if self.seatbelts_on is not None:
            overhead_parts.append(f"シートベルト={'ON' if self.seatbelts_on else 'OFF'}")
        if overhead_parts:
            lines.append("オーバーヘッド(ライト・サイン): " + " / ".join(overhead_parts))

        if self.nav1_active_mhz > 0:
            sig_parts: list[str] = []
            if self.nav1_ident:
                sig_parts.append(f"ID={self.nav1_ident}")
            if self.nav1_has_loc:
                sig_parts.append("LOC受信")
            if self.nav1_has_gs:
                sig_parts.append("GS受信")
            sig_str = f" [{' / '.join(sig_parts)}]" if sig_parts else ""
            lines.append(
                f"NAV1無線: Active {self.nav1_active_mhz:.2f} MHz / STBY {self.nav1_standby_mhz:.2f} MHz / "
                f"CRS {self.nav1_obs_deg:03.0f}°{sig_str}"
            )

        if self.gps_active_plan:
            leg = f"{self.gps_prev_id or '?'} -> {self.gps_next_id or '?'}"
            wp_pos = f"{self.gps_wp_index}/{self.gps_wp_count}" if self.gps_wp_count > 0 else "-"
            wp_clock_str = ""
            if abs(self.gps_next_lat_deg) > 0.01 or abs(self.gps_next_lon_deg) > 0.01:
                rel_wp = relative_bearing_to_target_deg(self, self.gps_next_lat_deg, self.gps_next_lon_deg)
                wp_clock_ja, _ = format_clock_direction_ja(rel_wp)
                wp_clock_str = f" ({wp_clock_ja})"
            elif self.gps_wp_bearing_deg is not None:
                rel_wp = (self.gps_wp_bearing_deg - self.hdg_mag_deg) % 360.0
                wp_clock_ja, _ = format_clock_direction_ja(rel_wp)
                wp_clock_str = f" ({wp_clock_ja})"
            lines.append(
                f"GPS航法: レグ {leg} (WP {wp_pos}) / 次WP距離 {self.gps_wp_distance_nm:.1f} NM{wp_clock_str} / "
                f"推奨針路 DTK {self.gps_desired_track_deg:03.0f}° / 次WP ETE {_fmt_ete(self.gps_wp_ete_s)} / "
                f"目的地まで {_fmt_ete(self.gps_total_ete_s)}"
            )

        if self.gps_is_approach_loaded or self.gps_approach_airport_id or self.gps_approach_id:
            app_state = "ACTIVE" if self.gps_is_approach_active else "LOADED"
            trans = f" / Transition {self.gps_approach_transition_id}" if self.gps_approach_transition_id else ""
            lines.append(
                f"GPS進入({app_state}): {self.gps_approach_airport_id or '?'} {self.gps_approach_id or '?'}{trans}"
            )

        return "\n".join(lines)


class TelemetryMonitor:
    """Owns the SimConnect connection and polls glass-cockpit telemetry, mission state, and facilities."""

    def __init__(
        self,
        poll_interval_s: float = 1.0,
        dll_path: str | None = None,
        use_mock: bool = False,
        flight_plan_poll_interval_s: float = 10.0,
        on_mission_change: Callable[[str], None] | None = None,
    ):
        self.poll_interval_s = max(0.25, poll_interval_s)
        self.dll_path = dll_path
        self.use_mock = use_mock
        self.flight_plan_poll_interval_s = max(2.0, flight_plan_poll_interval_s)
        self._on_mission_change = on_mission_change

        self._sc_lock = threading.RLock()
        self._sc: SimConnect | MockSimConnect | None = None
        self._input_events_cache: dict[str, int] | None = None
        self._input_events_upper: dict[str, tuple[str, int]] = {}
        self._snapshot_lock = threading.Lock()
        self._snapshot: TelemetrySnapshot | None = None
        self._active_pln_path: Path | None = None
        self._last_pln_query: float = 0.0
        self._sys_state_req_id: int = 9000
        self._mission_generation: int = 0
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._fast_poll_interval_s: float | None = None
        self._snapshot_listeners: list[Callable[[TelemetrySnapshot], None]] = []
        self._thread: threading.Thread | None = None
        self._last_error: str | None = None

    def set_fast_poll(self, interval_s: float | None) -> None:
        """Temporarily accelerate telemetry polling (e.g. 0.1s during approach assist) and wake loop immediately."""
        with self._snapshot_lock:
            self._fast_poll_interval_s = max(0.05, float(interval_s)) if interval_s is not None else None
        self._wake_event.set()

    def add_snapshot_listener(self, cb: Callable[[TelemetrySnapshot], None]) -> None:
        with self._snapshot_lock:
            if cb not in self._snapshot_listeners:
                self._snapshot_listeners.append(cb)

    def remove_snapshot_listener(self, cb: Callable[[TelemetrySnapshot], None]) -> None:
        with self._snapshot_lock:
            self._snapshot_listeners = [fn for fn in self._snapshot_listeners if fn != cb]

    @property
    def connected(self) -> bool:
        with self._sc_lock:
            return self._sc is not None

    @property
    def has_input_events(self) -> bool:
        with self._sc_lock:
            return self._sc is not None and bool(getattr(self._sc, "has_input_events", False))

    def _clear_input_events_cache(self) -> None:
        with self._sc_lock:
            self._input_events_cache = None
            self._input_events_upper = {}

    @property
    def last_error(self) -> str | None:
        return self._last_error

    @property
    def mission_generation(self) -> int:
        with self._snapshot_lock:
            return self._mission_generation

    def _notify_mission_change(self, reason: str) -> None:
        self._clear_input_events_cache()
        with self._snapshot_lock:
            self._mission_generation += 1
            self._active_pln_path = None
        cb = self._on_mission_change
        if cb is not None:
            try:
                cb(reason)
            except Exception:
                pass

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._ensure_connected()
        if self.connected:
            self.refresh_now()
            self.query_active_flight_plan_path()
        self._thread = threading.Thread(target=self._loop, name="jaime-telemetry", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None
        with self._sc_lock:
            if self._sc is not None:
                try:
                    self._sc.Close()
                except Exception:
                    pass
                self._sc = None
            self._input_events_cache = None
            self._input_events_upper = {}

    def _register_system_events(self, sc: SimConnect) -> None:
        """Subscribe to MSFS flight/mission lifecycle events so stale mission data is purged immediately."""

        def _on_filename_event(recv: Any) -> bool:
            ev_id = getattr(recv, "uEventID", None)
            if ev_id not in (_SYS_EVT_FLIGHT_LOADED, _SYS_EVT_FLIGHT_PLAN_ACTIVATED):
                return False
            fname = _decode_cstr(getattr(recv, "szFileName", b""))
            if ev_id == _SYS_EVT_FLIGHT_LOADED:
                self._notify_mission_change(f"FlightLoaded ({Path(fname).name if fname else 'new flight'})")
                return True
            if ev_id == _SYS_EVT_FLIGHT_PLAN_ACTIVATED:
                candidate = Path(fname) if fname else None
                with self._snapshot_lock:
                    self._active_pln_path = candidate if (candidate and candidate.is_file()) else None
                return True
            return False

        def _on_sys_event(recv: Any) -> bool:
            ev_id = getattr(recv, "uEventID", None)
            if ev_id == _SYS_EVT_FLIGHT_PLAN_DEACTIVATED:
                with self._snapshot_lock:
                    self._active_pln_path = None
                return True
            return False

        try:
            sc.add_receiver(RECV_EVENT_FILENAME, _on_filename_event)
            sc.add_receiver(RECV_EVENT, _on_sys_event)
            sc.SubscribeToSystemEvent(_SYS_EVT_FLIGHT_LOADED, "FlightLoaded")
            sc.SubscribeToSystemEvent(_SYS_EVT_FLIGHT_PLAN_ACTIVATED, "FlightPlanActivated")
            sc.SubscribeToSystemEvent(_SYS_EVT_FLIGHT_PLAN_DEACTIVATED, "FlightPlanDeactivated")
        except Exception:
            pass

    def _ensure_connected(self) -> bool:
        with self._sc_lock:
            if self._sc is not None:
                return True
            try:
                if self.use_mock:
                    self._sc = MockSimConnect(name="JaimeCoPilot")
                else:
                    sc = SimConnect(name="JaimeCoPilot", dll_path=self.dll_path, verbose=False)
                    self._register_system_events(sc)
                    self._sc = sc
                self._input_events_cache = None
                self._input_events_upper = {}
                self._last_error = None
                return True
            except Exception as exc:
                self._last_error = str(exc)
                self._sc = None
                return False

    def _detect_mission_jump(self, prev: TelemetrySnapshot | None, curr: TelemetrySnapshot) -> str | None:
        """Fallback mission-change detector if MSFS skips a FlightLoaded system event."""
        if prev is None:
            return None
        if prev.title and curr.title and prev.title != curr.title:
            return f"機体変更 ({prev.title} -> {curr.title})"
        dt = curr.timestamp - prev.timestamp
        if (
            0.0 <= dt <= 30.0
            and (abs(prev.lat_deg) > 0.01 or abs(prev.lon_deg) > 0.01)
            and (abs(curr.lat_deg) > 0.01 or abs(curr.lon_deg) > 0.01)
        ):
            moved_nm = haversine_nm(prev.lat_deg, prev.lon_deg, curr.lat_deg, curr.lon_deg)
            if moved_nm > 15.0:
                return f"別地点へ移動検知 ({moved_nm:.0f} NM)"
        return None

    def refresh_now(self, timeout_s: float = 1.5) -> TelemetrySnapshot | None:
        """Read a fresh snapshot immediately (thread-safe with AP event writes)."""
        with self._sc_lock:
            if self._sc is None:
                if not self._ensure_connected():
                    return None
            assert self._sc is not None
            try:
                data = self._sc.get_simdata(GLASS_COCKPIT_SIMVARS, timeout_seconds=timeout_s)
            except Exception as exc:
                self._last_error = str(exc)
                try:
                    self._sc.Close()
                except Exception:
                    pass
                self._sc = None
                self._input_events_cache = None
                self._input_events_upper = {}
                return None

        if not data:
            return self.get_snapshot()

        snap = TelemetrySnapshot.from_simdata(data)
        with self._snapshot_lock:
            prev = self._snapshot
            self._snapshot = snap
            listeners = list(self._snapshot_listeners)

        jump_reason = self._detect_mission_jump(prev, snap)
        if jump_reason is not None:
            self._notify_mission_change(jump_reason)
        for cb in listeners:
            try:
                cb(snap)
            except Exception:
                pass
        return snap

    def query_active_flight_plan_path(self, timeout_s: float = 0.8) -> Path | None:
        """Query MSFS 2024 SimConnect RequestSystemState('FlightPlan') for the active .PLN path.

        Clears any previously cached path whenever MSFS responds with an empty or missing path.
        """
        with self._sc_lock:
            if self.use_mock or self._sc is None or not isinstance(self._sc, SimConnect):
                return self._active_pln_path

            sc = self._sc
            self._sys_state_req_id += 1
            req_id = self._sys_state_req_id
            found: list[str] = []

            def _on_state(recv: Any) -> bool:
                if getattr(recv, "dwRequestID", None) != req_id:
                    return False
                found.append(_decode_cstr(getattr(recv, "szString", b"")))
                return True

            inst = sc.add_receiver(RECV_SYSTEM_STATE, _on_state)
            try:
                sc.RequestSystemState(req_id, "FlightPlan")
                deadline = time.monotonic() + max(0.1, timeout_s)
                while not found:
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        break
                    if not sc.receive(rem):
                        break
            except Exception:
                return self.get_active_flight_plan_path()
            finally:
                sc.remove_receiver(inst)
                self._last_pln_query = time.monotonic()

        if found:
            raw_path = found[0]
            candidate = Path(raw_path) if raw_path else None
            with self._snapshot_lock:
                self._active_pln_path = candidate if (candidate and candidate.is_file()) else None
        return self.get_active_flight_plan_path()

    def lookup_nearby_ils(
        self,
        airport_icao: str | None = None,
        runway: str | None = None,
        target_latlon: tuple[float, float] | None = None,
        timeout_s: float = 1.2,
    ) -> IlsFacility | None:
        """Query MSFS 2024 SimConnect's local VOR/Airport facility cache for a matching ILS."""
        with self._sc_lock:
            if self.use_mock or self._sc is None or not isinstance(self._sc, SimConnect):
                return None

            sc = self._sc
            resolved_latlon = target_latlon

            # 1. If airport coordinates aren't provided, try resolving from nearby airport list
            if resolved_latlon is None and airport_icao:
                icao_upper = airport_icao.strip().upper()
                self._sys_state_req_id += 1
                apt_req_id = self._sys_state_req_id
                apt_coords: dict[str, tuple[float, float]] = {}
                apt_done = False

                def _on_airports(recv: Any) -> bool:
                    nonlocal apt_done
                    if getattr(recv, "dwRequestID", None) != apt_req_id:
                        return False
                    header_sz = sizeof(RECV_FACILITIES_LIST)
                    total_sz = int(getattr(recv, "dwSize", 0))
                    arr_sz = int(getattr(recv, "dwArraySize", 0))
                    if total_sz > header_sz and arr_sz > 0:
                        buf = (c_char * total_sz).from_address(addressof(recv))
                        apt_coords.update(parse_airport_facility_entries(bytes(buf)[header_sz:], arr_sz))
                    entry_no = int(getattr(recv, "dwEntryNumber", 0))
                    out_of = int(getattr(recv, "dwOutOf", 1))
                    if out_of <= 0 or entry_no + 1 >= out_of:
                        apt_done = True
                    return True

                apt_rx = sc.add_receiver(RECV_AIRPORT_LIST, _on_airports)
                try:
                    sc.RequestFacilitiesList(FACILITY_LIST_TYPE_AIRPORT, apt_req_id)
                    deadline = time.monotonic() + min(0.8, timeout_s)
                    while not apt_done:
                        rem = deadline - time.monotonic()
                        if rem <= 0 or not sc.receive(rem):
                            break
                except Exception:
                    pass
                finally:
                    sc.remove_receiver(apt_rx)
                resolved_latlon = apt_coords.get(icao_upper)

            # 2. Request nearby VOR/ILS facility list
            self._sys_state_req_id += 1
            vor_req_id = self._sys_state_req_id
            ils_candidates: list[IlsFacility] = []
            vor_done = False

            def _on_vors(recv: Any) -> bool:
                nonlocal vor_done
                if getattr(recv, "dwRequestID", None) != vor_req_id:
                    return False
                header_sz = sizeof(RECV_FACILITIES_LIST)
                total_sz = int(getattr(recv, "dwSize", 0))
                arr_sz = int(getattr(recv, "dwArraySize", 0))
                if total_sz > header_sz and arr_sz > 0:
                    buf = (c_char * total_sz).from_address(addressof(recv))
                    ils_candidates.extend(parse_vor_facility_entries(bytes(buf)[header_sz:], arr_sz))
                entry_no = int(getattr(recv, "dwEntryNumber", 0))
                out_of = int(getattr(recv, "dwOutOf", 1))
                if out_of <= 0 or entry_no + 1 >= out_of:
                    vor_done = True
                return True

            vor_rx = sc.add_receiver(RECV_VOR_LIST, _on_vors)
            try:
                sc.RequestFacilitiesList(FACILITY_LIST_TYPE_VOR, vor_req_id)
                deadline = time.monotonic() + max(0.3, timeout_s)
                while not vor_done:
                    rem = deadline - time.monotonic()
                    if rem <= 0 or not sc.receive(rem):
                        break
            except Exception:
                return None
            finally:
                sc.remove_receiver(vor_rx)

        # If target airport is specified but we couldn't locate it in the nearby bubble,
        # avoid accidentally matching a different nearby airport's runway.
        if airport_icao and resolved_latlon is None:
            return None

        return select_best_ils(ils_candidates, runway=runway, target_latlon=resolved_latlon)

    def lookup_facility_latlon(
        self,
        ident: str,
        timeout_s: float = 1.2,
    ) -> tuple[float, float] | None:
        """Search MSFS 2024 nearby facility caches (Airport, Waypoint, VOR, NDB) for an identifier's coordinates."""
        target = ident.strip().upper()
        if not target:
            return None

        with self._sc_lock:
            if self.use_mock or self._sc is None or not isinstance(self._sc, SimConnect):
                return None

            sc = self._sc
            facility_queries = (
                (FACILITY_LIST_TYPE_AIRPORT, RECV_AIRPORT_LIST, sizeof(DATA_FACILITY_AIRPORT)),
                (FACILITY_LIST_TYPE_WAYPOINT, RECV_WAYPOINT_LIST, sizeof(DATA_FACILITY_WAYPOINT)),
                (FACILITY_LIST_TYPE_VOR, RECV_VOR_LIST, sizeof(DATA_FACILITY_VOR)),
                (FACILITY_LIST_TYPE_NDB, RECV_NDB_LIST, sizeof(DATA_FACILITY_NDB)),
            )
            per_query_timeout = max(0.25, timeout_s / len(facility_queries))

            for list_type, recv_cls, min_sz in facility_queries:
                self._sys_state_req_id += 1
                req_id = self._sys_state_req_id
                found_coords: dict[str, tuple[float, float]] = {}
                done = False

                def _on_list(recv: Any, _req_id: int = req_id, _min_sz: int = min_sz) -> bool:
                    nonlocal done
                    if getattr(recv, "dwRequestID", None) != _req_id:
                        return False
                    header_sz = sizeof(RECV_FACILITIES_LIST)
                    total_sz = int(getattr(recv, "dwSize", 0))
                    arr_sz = int(getattr(recv, "dwArraySize", 0))
                    if total_sz > header_sz and arr_sz > 0:
                        buf = (c_char * total_sz).from_address(addressof(recv))
                        found_coords.update(
                            parse_facility_coord_entries(bytes(buf)[header_sz:], arr_sz, min_entry_size=_min_sz)
                        )
                    entry_no = int(getattr(recv, "dwEntryNumber", 0))
                    out_of = int(getattr(recv, "dwOutOf", 1))
                    if out_of <= 0 or entry_no + 1 >= out_of:
                        done = True
                    return True

                rx = sc.add_receiver(recv_cls, _on_list)
                try:
                    sc.RequestFacilitiesList(list_type, req_id)
                    deadline = time.monotonic() + per_query_timeout
                    while not done:
                        rem = deadline - time.monotonic()
                        if rem <= 0 or not sc.receive(rem):
                            break
                except Exception:
                    continue
                finally:
                    sc.remove_receiver(rx)

                if target in found_coords:
                    return found_coords[target]
        return None

    def get_active_flight_plan_path(self) -> Path | None:
        with self._snapshot_lock:
            return self._active_pln_path

    def get_snapshot(self) -> TelemetrySnapshot | None:
        with self._snapshot_lock:
            return self._snapshot

    def send_event(self, event_name: str, data: int = 0) -> None:
        """Thread-safe SimConnect event dispatch sharing the monitor's live handle."""
        with self._sc_lock:
            if self._sc is None and not self._ensure_connected():
                raise ConnectionError(f"MSFS 2024 に接続されていません: {self._last_error}")
            assert self._sc is not None
            self._sc.send_event(event_name, data)

    def list_input_events(self, refresh: bool = False, timeout_s: float = 2.0) -> dict[str, int]:
        """Enumerate MSFS 2024 aircraft Input Events (B-vars) with per-aircraft caching."""
        with self._sc_lock:
            if self._sc is None and not self._ensure_connected():
                return {}
            assert self._sc is not None
            if not getattr(self._sc, "has_input_events", False):
                return {}
            if not refresh and self._input_events_cache is not None:
                return dict(self._input_events_cache)
            try:
                found = self._sc.enumerate_input_events(timeout_seconds=timeout_s)
            except Exception:
                return {}
            if found:
                self._input_events_cache = dict(found)
                self._input_events_upper = {k.upper(): (k, v) for k, v in found.items()}
                return dict(found)
            return {}

    def resolve_input_event(
        self,
        candidate_names: Sequence[str],
        refresh: bool = False,
        timeout_s: float = 2.0,
    ) -> tuple[str, int] | None:
        """Resolve the first matching MSFS 2024 Input Event (name, hash) from ordered candidate names."""
        if not candidate_names:
            return None
        with self._sc_lock:
            if refresh or self._input_events_cache is None:
                self.list_input_events(refresh=refresh, timeout_s=timeout_s)
            for cand in candidate_names:
                hit = self._input_events_upper.get(cand.strip().upper())
                if hit is not None:
                    return hit
            return None

    def get_input_event_value(self, event_hash: int, timeout_s: float = 1.0) -> float | None:
        """Read current numeric value of an MSFS 2024 Input Event by hash."""
        with self._sc_lock:
            if self._sc is None and not self._ensure_connected():
                return None
            assert self._sc is not None
            if not getattr(self._sc, "has_input_events", False):
                return None
            try:
                val = self._sc.get_input_event(event_hash, timeout_seconds=timeout_s)
            except Exception:
                return None
            if isinstance(val, (int, float)):
                return float(val)
            return None

    def set_input_event_value(self, event_hash: int, value: float) -> bool:
        """Write a numeric value to an MSFS 2024 Input Event by hash."""
        with self._sc_lock:
            if self._sc is None and not self._ensure_connected():
                raise ConnectionError(f"MSFS 2024 に接続されていません: {self._last_error}")
            assert self._sc is not None
            if not getattr(self._sc, "has_input_events", False):
                return False
            self._sc.set_input_event(event_hash, float(value))
            return True

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            self._wake_event.clear()
            if self._ensure_connected():
                with self._snapshot_lock:
                    interval = self._fast_poll_interval_s or self.poll_interval_s
                self.refresh_now(timeout_s=min(1.0, max(0.3, interval * 3.0)))
                if time.monotonic() - self._last_pln_query >= self.flight_plan_poll_interval_s:
                    self.query_active_flight_plan_path(timeout_s=0.5)
                self._wake_event.wait(interval)
            else:
                self._wake_event.wait(3.0)
