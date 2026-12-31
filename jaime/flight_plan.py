"""Category 1 (Knowledge): MSFS 2024 .PLN flight plan loader with mission isolation & stale-plan guard."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field, replace
import os
from pathlib import Path
import re
from typing import TYPE_CHECKING
import xml.etree.ElementTree as ET

from .airports import normalize_runway_ident
from .telemetry import haversine_nm

if TYPE_CHECKING:
    from .telemetry import TelemetrySnapshot

_DMS_PART_RE = re.compile(
    r"([NSEW])\s*(\d{1,3})\s*[°*]\s*(\d{1,2})\s*'\s*(\d{1,2}(?:\.\d+)?)\s*\"",
    re.IGNORECASE,
)
_SYNTHETIC_GPS_PREFIXES = ("TIME", "USR", "USER", "MANSEQ", "VEC", "RW", "CLB", "DSC")
_ICAO_CODE_RE = re.compile(r"^[A-Z0-9]{4}$")


def parse_destination_args(
    destination: str | None,
    runway: str | None = None,
) -> tuple[str | None, str | None]:
    """Validate and normalize optional CLI destination airport (4-char code) and runway (e.g. 25R)."""
    dest_raw = (destination or "").strip()
    rwy_raw = (runway or "").strip()

    if not dest_raw:
        if rwy_raw:
            raise ValueError(
                "滑走路番号だけを指定することはできません。先に空港の4桁コードを指定してください（例: ./start.ps1 RJTT 25R）。"
            )
        return None, None

    dest_icao = dest_raw.upper()
    if not _ICAO_CODE_RE.fullmatch(dest_icao):
        raise ValueError(f"空港コードは4桁で指定してください: {destination!r}（例: RJTT, KLAX, OMAL）")

    if not rwy_raw:
        return dest_icao, None

    rwy_norm = normalize_runway_ident(rwy_raw)
    if rwy_norm is None:
        raise ValueError(f"滑走路番号の形式が正しくありません: {runway!r}（例: 25R, 34L, 16）")
    return dest_icao, rwy_norm


def parse_msfs_lla(raw: str) -> tuple[float, float] | None:
    """Parse MSFS LLA / WorldPosition string (e.g. 'N24° 15\\' 42.00\",E55° 36\\' 33.00\",+000869.00') to (lat, lon)."""
    if not raw:
        return None
    matches = _DMS_PART_RE.findall(raw)
    if len(matches) < 2:
        return None
    lat: float | None = None
    lon: float | None = None
    for hemi, deg_s, min_s, sec_s in matches[:2]:
        val = float(deg_s) + float(min_s) / 60.0 + float(sec_s) / 3600.0
        h = hemi.upper()
        if h in ("S", "W"):
            val = -val
        if h in ("N", "S"):
            lat = val
        else:
            lon = val
    if lat is None or lon is None:
        return None
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        return None
    return (lat, lon)


@dataclass(frozen=True)
class WaypointInfo:
    ident: str
    waypoint_type: str = ""
    world_position: str = ""
    latlon: tuple[float, float] | None = None


@dataclass(frozen=True)
class FlightPlan:
    source_path: Path
    title: str
    description: str
    departure_id: str
    destination_id: str
    fp_type: str
    cruising_alt_ft: float | None
    departure_name: str = ""
    destination_name: str = ""
    departure_runway: str | None = None
    departure_proc: str | None = None
    departure_pattern: str | None = None
    arrival_runway: str | None = None
    arrival_proc: str | None = None
    approach_type: str | None = None
    approach_runway: str | None = None
    approach_transition: str | None = None
    approach_pattern: str | None = None
    departure_latlon: tuple[float, float] | None = None
    destination_latlon: tuple[float, float] | None = None
    waypoints: tuple[WaypointInfo, ...] = field(default_factory=tuple)

    def all_coordinates(self) -> list[tuple[float, float]]:
        coords: list[tuple[float, float]] = []
        if self.departure_latlon is not None:
            coords.append(self.departure_latlon)
        for wp in self.waypoints:
            if wp.latlon is not None:
                coords.append(wp.latlon)
        if self.destination_latlon is not None:
            coords.append(self.destination_latlon)
        return coords

    def all_known_idents(self) -> set[str]:
        idents: set[str] = set()
        if self.departure_id:
            idents.add(self.departure_id.upper())
        if self.destination_id:
            idents.add(self.destination_id.upper())
        for wp in self.waypoints:
            if wp.ident:
                idents.add(wp.ident.upper())
        return idents

    def effective_arrival_runway(self) -> str | None:
        return self.approach_runway or self.arrival_runway

    @property
    def is_destination_only(self) -> bool:
        return self.fp_type == "DESTINATION"

    def to_prompt_text(self) -> str:
        if self.is_destination_only:
            dst_label = f"{self.destination_id} ({self.destination_name})" if self.destination_name else (self.destination_id or "不明")
            lines = [f"空港: {dst_label}"]
            rwy = self.effective_arrival_runway()
            if rwy:
                lines.append(f"滑走路: RWY {rwy}")
            return "\n".join(lines)

        dep_label = f"{self.departure_id} ({self.departure_name})" if self.departure_name else (self.departure_id or "不明")
        dst_label = f"{self.destination_id} ({self.destination_name})" if self.destination_name else (self.destination_id or "不明")
        lines = [
            f"フライトプラン ({self.source_path.name}): {self.title or f'{self.departure_id} -> {self.destination_id}'}",
            f"  種別: {self.fp_type or '不明'} / 出発: {dep_label} / 到着: {dst_label}",
        ]
        if self.cruising_alt_ft is not None and self.cruising_alt_ft > 0:
            lines.append(f"  計画巡航高度: {self.cruising_alt_ft:.0f} ft")

        dep_parts: list[str] = []
        if self.departure_runway:
            dep_parts.append(f"RWY {self.departure_runway}")
        if self.departure_proc:
            dep_parts.append(f"SID {self.departure_proc}")
        if self.departure_pattern:
            dep_parts.append(self.departure_pattern)
        if dep_parts:
            lines.append(f"  出発情報: {' / '.join(dep_parts)}")

        arr_parts: list[str] = []
        if self.arrival_runway:
            arr_parts.append(f"RWY {self.arrival_runway}")
        if self.arrival_proc:
            arr_parts.append(f"STAR {self.arrival_proc}")
        if arr_parts:
            lines.append(f"  到着情報: {' / '.join(arr_parts)}")

        app_parts: list[str] = []
        if self.approach_type:
            app_label = self.approach_type
            if self.approach_runway:
                app_label += f" RWY {self.approach_runway}"
            app_parts.append(app_label)
        elif self.approach_runway:
            app_parts.append(f"RWY {self.approach_runway}")
        if self.approach_transition:
            app_parts.append(f"Transition {self.approach_transition}")
        if self.approach_pattern:
            app_parts.append(self.approach_pattern)
        if app_parts:
            lines.append(f"  計画進入: {' / '.join(app_parts)}")

        if self.waypoints:
            wp_str = " -> ".join(wp.ident for wp in self.waypoints[:24])
            if len(self.waypoints) > 24:
                wp_str += f" ... (計{len(self.waypoints)}点)"
            lines.append(f"  ウェイポイント: {wp_str}")
        return "\n".join(lines)


def _text(parent: ET.Element | None, tag: str) -> str:
    if parent is None:
        return ""
    elem = parent.find(tag)
    if elem is None or elem.text is None:
        return ""
    return elem.text.strip()


def _format_runway(parent: ET.Element | None) -> str | None:
    num = _text(parent, "RunwayNumberFP")
    if not num:
        return None
    des_raw = _text(parent, "RunwayDesignatorFP").upper()
    des_map = {"LEFT": "L", "RIGHT": "R", "CENTER": "C", "CENTRE": "C"}
    des = des_map.get(des_raw, des_raw if des_raw in {"L", "R", "C"} else "")
    return f"{num}{des}"


def _float_or_none(raw: str) -> float | None:
    if not raw:
        return None
    try:
        val = float(raw)
        return val if val >= 0 else None
    except ValueError:
        return None


def parse_pln_file(path: Path) -> FlightPlan:
    """Parse an MSFS 2024 / 2020 SimBase.Document XML .PLN file (VFR and IFR)."""
    tree = ET.parse(path)
    root = tree.getroot()
    fp = root.find("FlightPlan.FlightPlan")
    if fp is None:
        raise ValueError(f"Invalid .PLN XML (missing FlightPlan.FlightPlan): {path}")

    dep_id = _text(fp, "DepartureID").upper()
    dst_id = _text(fp, "DestinationID").upper()
    dep_latlon = parse_msfs_lla(_text(fp, "DepartureLLA"))
    dst_latlon = parse_msfs_lla(_text(fp, "DestinationLLA"))

    dep_details = fp.find("DepartureDetails")
    dep_rwy = _format_runway(dep_details)
    dep_proc = _text(dep_details, "DepartureFP") or None

    dep_pat_elem = dep_details.find("DepartureVisualPattern") if dep_details is not None else None
    dep_pat = None
    if dep_pat_elem is not None:
        dist = _text(dep_pat_elem, "VisualPatternDistance")
        alt = _text(dep_pat_elem, "VisualPatternAltitude")
        parts = [p for p in (f"{float(dist):.1f} NM" if dist else "", f"{float(alt):.0f} ft" if alt else "") if p]
        if parts:
            dep_pat = "Visual Pattern " + ", ".join(parts)

    arr_details = fp.find("ArrivalDetails")
    arr_rwy = _format_runway(arr_details)
    arr_proc = _text(arr_details, "ArrivalFP") or None

    app_details = fp.find("ApproachDetails")
    app_type = _text(app_details, "ApproachTypeFP") or None
    app_rwy = _format_runway(app_details)
    app_trans = _text(app_details, "TransitionFP") or None

    app_pat_elem = app_details.find("ApproachVisualPattern") if app_details is not None else None
    app_pat = None
    if app_pat_elem is not None:
        ptype = _text(app_pat_elem, "ApproachVisualPatternType")
        dist = _text(app_pat_elem, "VisualPatternDistance")
        alt = _text(app_pat_elem, "VisualPatternAltitude")
        parts = [
            p
            for p in (
                ptype,
                f"{float(dist):.1f} NM" if dist else "",
                f"{float(alt):.0f} ft" if alt else "",
            )
            if p
        ]
        if parts:
            app_pat = ", ".join(parts)

    waypoints: list[WaypointInfo] = []
    for wp in fp.findall("ATCWaypoint"):
        ident = (wp.attrib.get("id") or "").strip()
        if not ident:
            continue
        wpos = _text(wp, "WorldPosition")
        latlon = parse_msfs_lla(wpos)
        waypoints.append(
            WaypointInfo(
                ident=ident,
                waypoint_type=_text(wp, "ATCWaypointType"),
                world_position=wpos,
                latlon=latlon,
            )
        )
        if latlon is not None:
            if dep_latlon is None and ident.upper() == dep_id:
                dep_latlon = latlon
            if dst_latlon is None and ident.upper() == dst_id:
                dst_latlon = latlon

    return FlightPlan(
        source_path=path.resolve(),
        title=_text(fp, "Title"),
        description=_text(fp, "Descr"),
        departure_id=dep_id,
        destination_id=dst_id,
        fp_type=_text(fp, "FPType"),
        cruising_alt_ft=_float_or_none(_text(fp, "CruisingAlt")),
        departure_name=_text(fp, "DepartureName"),
        destination_name=_text(fp, "DestinationName"),
        departure_runway=dep_rwy,
        departure_proc=dep_proc,
        departure_pattern=dep_pat,
        arrival_runway=arr_rwy,
        arrival_proc=arr_proc,
        approach_type=app_type,
        approach_runway=app_rwy,
        approach_transition=app_trans,
        approach_pattern=app_pat,
        departure_latlon=dep_latlon,
        destination_latlon=dst_latlon,
        waypoints=tuple(waypoints),
    )


def _is_meaningful_gps_ident(ident: str) -> bool:
    up = ident.strip().upper()
    if len(up) < 3 or up == "MOCK":
        return False
    return not any(up.startswith(pref) for pref in _SYNTHETIC_GPS_PREFIXES)


def is_plan_consistent_with_telemetry(
    plan: FlightPlan,
    snapshot: TelemetrySnapshot | None,
) -> tuple[bool, str | None]:
    """Verify that a .PLN file matches the live aircraft/GPS state and is not a stale remnant from a prior flight."""
    if snapshot is None or not snapshot.connected:
        return True, None

    # 1. Live GPS approach airport mismatch (strongest indicator of a different mission)
    gps_app_apt = snapshot.gps_approach_airport_id.strip().upper()
    if (
        len(gps_app_apt) >= 3
        and gps_app_apt != "MOCK"
        and plan.destination_id
        and gps_app_apt != plan.destination_id.upper()
    ):
        return False, f"GPS進入空港({gps_app_apt})と.PLN到着空港({plan.destination_id})が不一致"

    # 2. Geographic consistency check using coordinates in .PLN
    has_live_pos = abs(snapshot.lat_deg) > 0.01 or abs(snapshot.lon_deg) > 0.01
    coords = plan.all_coordinates()
    if has_live_pos and coords:
        dists = [haversine_nm(snapshot.lat_deg, snapshot.lon_deg, lat, lon) for lat, lon in coords]
        min_dist_nm = min(dists)

        # While parked/on ground, aircraft should be near departure or destination airport
        if snapshot.on_ground and plan.departure_latlon is not None:
            dep_dist = haversine_nm(
                snapshot.lat_deg, snapshot.lon_deg, plan.departure_latlon[0], plan.departure_latlon[1]
            )
            dst_dist = (
                haversine_nm(snapshot.lat_deg, snapshot.lon_deg, plan.destination_latlon[0], plan.destination_latlon[1])
                if plan.destination_latlon is not None
                else dep_dist
            )
            if min(dep_dist, dst_dist) > 15.0:
                return (
                    False,
                    f"地上現在地が.PLNの出発({plan.departure_id})・到着({plan.destination_id})から"
                    f"{min(dep_dist, dst_dist):.0f}NM離れています",
                )

        # In flight, reject plans belonging to a completely different region
        route_span_nm = 0.0
        if plan.departure_latlon is not None and plan.destination_latlon is not None:
            route_span_nm = haversine_nm(
                plan.departure_latlon[0],
                plan.departure_latlon[1],
                plan.destination_latlon[0],
                plan.destination_latlon[1],
            )
        threshold_nm = max(200.0, route_span_nm * 0.65)
        if min_dist_nm > threshold_nm:
            return False, f"現在地が.PLNルート({plan.departure_id}->{plan.destination_id})から{min_dist_nm:.0f}NM離れています"

    # 3. Live GPS waypoint check (only when .PLN has no unexpanded SID/STAR/Approach procedures)
    has_unexpanded_procs = bool(plan.departure_proc or plan.arrival_proc or plan.approach_type)
    if snapshot.gps_active_plan and not has_unexpanded_procs:
        known = plan.all_known_idents()
        live_ids = [
            ident.upper()
            for ident in (snapshot.gps_prev_id, snapshot.gps_next_id)
            if _is_meaningful_gps_ident(ident)
        ]
        if known and live_ids and not any(lid in known for lid in live_ids):
            return (
                False,
                f"ライブGPS({snapshot.gps_prev_id}->{snapshot.gps_next_id})が"
                f".PLN({plan.departure_id}->{plan.destination_id})と一致しません",
            )

    return True, None


def find_desktop_flight_pln(search_dirs: list[Path] | None = None) -> Path | None:
    """Find the fixed `flight.pln` file on Desktop (case-insensitive, checking OneDrive too)."""
    dirs = search_dirs or [Path.home() / "Desktop", Path.home() / "OneDrive" / "Desktop"]
    candidates: list[Path] = []
    for d in dirs:
        if not d.is_dir():
            continue
        for item in d.iterdir():
            if item.is_file() and item.name.lower() == "flight.pln":
                candidates.append(item)
    if not candidates:
        return None
    candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return candidates[0]


def enrich_plan_with_airports(
    plan: FlightPlan,
    airport_latlon_lookup: Callable[[str], tuple[float, float] | None] | None,
) -> FlightPlan:
    """Fill missing departure/destination coordinates in .PLN using OurAirports ICAO lookup."""
    if airport_latlon_lookup is None:
        return plan
    dep_ll = plan.departure_latlon
    dst_ll = plan.destination_latlon
    changed = False
    if dep_ll is None and plan.departure_id:
        dep_ll = airport_latlon_lookup(plan.departure_id)
        changed = changed or dep_ll is not None
    if dst_ll is None and plan.destination_id:
        dst_ll = airport_latlon_lookup(plan.destination_id)
        changed = changed or dst_ll is not None
    if not changed:
        return plan
    return replace(plan, departure_latlon=dep_ll, destination_latlon=dst_ll)


def build_destination_plan(
    airport_icao: str,
    runway: str | None = None,
    *,
    airport_name: str = "",
    airport_latlon: tuple[float, float] | None = None,
) -> FlightPlan:
    """Create a lightweight destination-only FlightPlan from CLI startup arguments."""
    icao = airport_icao.strip().upper()
    rwy = normalize_runway_ident(runway) if runway else None
    title = f"{icao} RWY {rwy}" if rwy else icao
    return FlightPlan(
        source_path=Path("<cli>"),
        title=title,
        description="",
        departure_id="",
        destination_id=icao,
        fp_type="DESTINATION",
        cruising_alt_ft=None,
        destination_name=airport_name,
        arrival_runway=rwy,
        destination_latlon=airport_latlon,
    )


class FlightPlanStore:
    """Provides the active destination (CLI startup args) or legacy .PLN flight plan.

    Priority:
      1. CLI-specified destination airport & optional runway (`destination_icao` / `destination_runway`)
      2. Explicit --pln path (if provided and `enable_pln=True`)
      3. Fixed Desktop/flight.pln (if `enable_pln=True`)
    """

    def __init__(
        self,
        pln_path: Path | None = None,
        airport_latlon_lookup: Callable[[str], tuple[float, float] | None] | None = None,
        desktop_dirs: list[Path] | None = None,
        *,
        destination_icao: str | None = None,
        destination_runway: str | None = None,
        destination_name: str = "",
        destination_latlon: tuple[float, float] | None = None,
        enable_pln: bool = True,
    ):
        self._explicit_path = pln_path
        self._airport_latlon_lookup = airport_latlon_lookup
        self._desktop_dirs = desktop_dirs
        self._enable_pln = bool(enable_pln)
        self._destination_icao = (destination_icao or "").strip().upper() or None
        self._destination_runway = normalize_runway_ident(destination_runway) if destination_runway else None
        self._destination_plan: FlightPlan | None = (
            build_destination_plan(
                self._destination_icao,
                self._destination_runway,
                airport_name=destination_name,
                airport_latlon=destination_latlon,
            )
            if self._destination_icao
            else None
        )
        self._cached_path: Path | None = None
        self._cached_mtime: float = -1.0
        self._plan: FlightPlan | None = None
        self._source_kind: str = "cli" if self._destination_plan is not None else "none"
        self._last_rejection_reason: str | None = None
        self._last_candidate_path: Path | None = None

    @property
    def source_kind(self) -> str:
        return self._source_kind

    @property
    def last_rejection_reason(self) -> str | None:
        return self._last_rejection_reason

    @property
    def last_candidate_path(self) -> Path | None:
        return self._last_candidate_path

    def clear(self) -> None:
        """Forget any cached .PLN flight plan (CLI-specified destination is preserved across mission changes)."""
        self._cached_path = None
        self._cached_mtime = -1.0
        self._plan = None
        self._source_kind = "cli" if self._destination_plan is not None else "none"
        self._last_rejection_reason = None
        self._last_candidate_path = None

    def get_plan(
        self,
        snapshot: TelemetrySnapshot | None = None,
        *,
        force_bypass_stale: bool = False,
    ) -> FlightPlan | None:
        if self._destination_plan is not None:
            self._source_kind = "cli"
            self._last_rejection_reason = None
            return self._destination_plan

        if not self._enable_pln:
            self._source_kind = "none"
            self._last_rejection_reason = None
            return None

        target: Path | None = None
        kind = "none"

        if self._explicit_path is not None:
            target = self._explicit_path
            kind = "explicit"
        else:
            target = find_desktop_flight_pln(self._desktop_dirs)
            if target is not None:
                kind = "desktop"

        if target is None or not target.is_file():
            self.clear()
            return None

        self._last_candidate_path = target.resolve()
        try:
            resolved = target.resolve()
            mtime = resolved.stat().st_mtime
            if self._cached_path != resolved or mtime != self._cached_mtime or self._plan is None:
                parsed = parse_pln_file(resolved)
                self._plan = enrich_plan_with_airports(parsed, self._airport_latlon_lookup)
                self._cached_path = resolved
                self._cached_mtime = mtime
                self._source_kind = kind
            else:
                self._source_kind = kind
        except Exception:
            self.clear()
            return None

        # Never reject an explicitly specified --pln or an explicit forced reload
        if kind != "explicit" and not force_bypass_stale and self._plan is not None:
            ok, reason = is_plan_consistent_with_telemetry(self._plan, snapshot)
            if not ok:
                self._last_rejection_reason = reason
                self._source_kind = "rejected_stale"
                return None

        self._last_rejection_reason = None
        return self._plan

    def reload_now(
        self,
        snapshot: TelemetrySnapshot | None = None,
        *,
        force: bool = False,
    ) -> FlightPlan | None:
        """Clear cache and immediately reload Desktop/flight.pln (or explicit --pln)."""
        self.clear()
        return self.get_plan(snapshot=snapshot, force_bypass_stale=force)
