"""Category 1 (Knowledge): MSFS 2024 EFB .PLN flight plan loader and watcher."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import xml.etree.ElementTree as ET


@dataclass(frozen=True)
class WaypointInfo:
    ident: str
    waypoint_type: str = ""
    world_position: str = ""


@dataclass(frozen=True)
class FlightPlan:
    source_path: Path
    title: str
    description: str
    departure_id: str
    destination_id: str
    fp_type: str
    cruising_alt_ft: float | None
    departure_runway: str | None = None
    departure_pattern: str | None = None
    approach_type: str | None = None
    approach_pattern: str | None = None
    waypoints: tuple[WaypointInfo, ...] = field(default_factory=tuple)

    def to_prompt_text(self) -> str:
        lines = [
            f"フライトプラン ({self.source_path.name}): {self.title or f'{self.departure_id} -> {self.destination_id}'}",
            f"  種別: {self.fp_type or '不明'} / 出発: {self.departure_id or '不明'} / 到着: {self.destination_id or '不明'}",
        ]
        if self.cruising_alt_ft is not None and self.cruising_alt_ft > 0:
            lines.append(f"  計画巡航高度: {self.cruising_alt_ft:.0f} ft")
        if self.departure_runway:
            dep_extra = f" ({self.departure_pattern})" if self.departure_pattern else ""
            lines.append(f"  出発滑走路: RWY {self.departure_runway}{dep_extra}")
        if self.approach_type or self.approach_pattern:
            app_parts = [p for p in (self.approach_type, self.approach_pattern) if p]
            lines.append(f"  計画進入: {' / '.join(app_parts)}")
        if self.waypoints:
            wp_str = " -> ".join(wp.ident for wp in self.waypoints[:20])
            if len(self.waypoints) > 20:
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


def _float_or_none(raw: str) -> float | None:
    if not raw:
        return None
    try:
        val = float(raw)
        return val if val >= 0 else None
    except ValueError:
        return None


def parse_pln_file(path: Path) -> FlightPlan:
    """Parse an MSFS 2024 / 2020 SimBase.Document XML .PLN file."""
    tree = ET.parse(path)
    root = tree.getroot()
    fp = root.find("FlightPlan.FlightPlan")
    if fp is None:
        raise ValueError(f"Invalid .PLN XML (missing FlightPlan.FlightPlan): {path}")

    dep_details = fp.find("DepartureDetails")
    dep_rwy_num = _text(dep_details, "RunwayNumberFP")
    dep_rwy_des = _text(dep_details, "RunwayDesignatorFP")
    dep_rwy = f"{dep_rwy_num}{dep_rwy_des}" if dep_rwy_num else None

    dep_pat_elem = dep_details.find("DepartureVisualPattern") if dep_details is not None else None
    dep_pat = None
    if dep_pat_elem is not None:
        dist = _text(dep_pat_elem, "VisualPatternDistance")
        alt = _text(dep_pat_elem, "VisualPatternAltitude")
        parts = [p for p in (f"{float(dist):.1f} NM" if dist else "", f"{float(alt):.0f} ft" if alt else "") if p]
        if parts:
            dep_pat = "Visual Pattern " + ", ".join(parts)

    app_details = fp.find("ApproachDetails")
    app_type = _text(app_details, "ApproachTypeFP") or None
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
        waypoints.append(
            WaypointInfo(
                ident=ident,
                waypoint_type=_text(wp, "ATCWaypointType"),
                world_position=_text(wp, "WorldPosition"),
            )
        )

    return FlightPlan(
        source_path=path.resolve(),
        title=_text(fp, "Title"),
        description=_text(fp, "Descr"),
        departure_id=_text(fp, "DepartureID"),
        destination_id=_text(fp, "DestinationID"),
        fp_type=_text(fp, "FPType"),
        cruising_alt_ft=_float_or_none(_text(fp, "CruisingAlt")),
        departure_runway=dep_rwy,
        departure_pattern=dep_pat,
        approach_type=app_type,
        approach_pattern=app_pat,
        waypoints=tuple(waypoints),
    )


def find_latest_desktop_pln(search_dirs: list[Path] | None = None) -> Path | None:
    """Find the most recently modified *.pln file on the user's Desktop (case-insensitive)."""
    dirs = search_dirs or [Path.home() / "Desktop", Path.home() / "OneDrive" / "Desktop"]
    candidates: list[Path] = []
    for d in dirs:
        if not d.is_dir():
            continue
        for item in d.iterdir():
            if item.is_file() and item.suffix.lower() == ".pln":
                candidates.append(item)
    if not candidates:
        return None
    candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return candidates[0]


class FlightPlanStore:
    """Loads and hot-reloads the active .PLN flight plan whenever the file changes."""

    def __init__(self, pln_path: Path | None = None, auto_desktop: bool = True):
        self._explicit_path = pln_path
        self._auto_desktop = auto_desktop
        self._cached_path: Path | None = None
        self._cached_mtime: float = -1.0
        self._plan: FlightPlan | None = None

    def get_plan(self) -> FlightPlan | None:
        target = self._explicit_path
        if target is None and self._auto_desktop:
            target = find_latest_desktop_pln()
        if target is None or not target.is_file():
            return self._plan

        try:
            mtime = target.stat().st_mtime
            if self._cached_path == target.resolve() and mtime == self._cached_mtime:
                return self._plan
            self._plan = parse_pln_file(target)
            self._cached_path = target.resolve()
            self._cached_mtime = mtime
        except Exception:
            return self._plan
        return self._plan
