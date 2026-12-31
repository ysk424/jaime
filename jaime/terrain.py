"""External terrain elevation tool adapter calling sibling `hyoko` CLI via JSON stdin/stdout."""

from __future__ import annotations

from collections.abc import Callable, Sequence
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
from typing import TYPE_CHECKING, Any

from .telemetry import haversine_nm

if TYPE_CHECKING:
    from .flight_plan import FlightPlan
    from .telemetry import TelemetrySnapshot

DEFAULT_CORRIDOR_NM = 3.0
DEFAULT_ZOOM = 10
DEFAULT_TIMEOUT_SECONDS = 25.0


def select_zoom_for_points(points: Sequence[dict[str, Any]]) -> int:
    """Choose an adaptive Terrarium zoom to keep tile count fast (~8-20 tiles)."""
    if len(points) < 2:
        return DEFAULT_ZOOM
    total_nm = 0.0
    for i in range(len(points) - 1):
        a, b = points[i], points[i + 1]
        total_nm += haversine_nm(float(a["lat"]), float(a["lon"]), float(b["lat"]), float(b["lon"]))
    if total_nm <= 80.0:
        return 10
    if total_nm <= 220.0:
        return 9
    return 8


def _is_valid_latlon(lat: float, lon: float) -> bool:
    if not (math.isfinite(lat) and math.isfinite(lon)):
        return False
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        return False
    return not (abs(lat) < 1e-6 and abs(lon) < 1e-6)


def _append_unique_point(
    points: list[dict[str, Any]],
    ident: str,
    lat: float,
    lon: float,
) -> None:
    if not _is_valid_latlon(lat, lon):
        return
    if points:
        prev = points[-1]
        if abs(prev["lat"] - lat) < 1e-5 and abs(prev["lon"] - lon) < 1e-5:
            # Prefer a non-empty identifier if the previous duplicate lacked one.
            if not prev["ident"] and ident:
                prev["ident"] = ident
            return
    points.append({"ident": ident.strip(), "lat": float(lat), "lon": float(lon)})


def build_route_points(
    flight_plan: FlightPlan | None,
    snapshot: TelemetrySnapshot | None = None,
    from_current: bool = False,
    destination: tuple[str, float, float] | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """Build ordered route points JSON array from active FlightPlan and/or live GPS snapshot.

    Returns (points, scope_label_ja).
    """
    points: list[dict[str, Any]] = []

    if destination is not None and snapshot is not None and _is_valid_latlon(snapshot.lat_deg, snapshot.lon_deg):
        dest_ident, dest_lat, dest_lon = destination
        _append_unique_point(points, "現在地", snapshot.lat_deg, snapshot.lon_deg)
        _append_unique_point(points, dest_ident or "目的地", dest_lat, dest_lon)
        if len(points) >= 2:
            return points, f"現在地から{dest_ident or '目的地'}まで"

    if from_current and snapshot is not None and _is_valid_latlon(snapshot.lat_deg, snapshot.lon_deg):
        _append_unique_point(points, "現在地", snapshot.lat_deg, snapshot.lon_deg)
        if _is_valid_latlon(snapshot.gps_next_lat_deg, snapshot.gps_next_lon_deg):
            _append_unique_point(
                points,
                snapshot.gps_next_id or "次WP",
                snapshot.gps_next_lat_deg,
                snapshot.gps_next_lon_deg,
            )
        if flight_plan is not None and flight_plan.destination_latlon is not None:
            dlat, dlon = flight_plan.destination_latlon
            _append_unique_point(points, flight_plan.destination_id or "目的地", dlat, dlon)
        return points, "現在地からの経路"

    if flight_plan is not None:
        if flight_plan.departure_latlon is not None:
            dlat, dlon = flight_plan.departure_latlon
            _append_unique_point(points, flight_plan.departure_id or "出発地", dlat, dlon)
        for wp in flight_plan.waypoints:
            if wp.latlon is not None:
                _append_unique_point(points, wp.ident, wp.latlon[0], wp.latlon[1])
        if (
            not points
            and flight_plan.destination_latlon is not None
            and snapshot is not None
            and _is_valid_latlon(snapshot.lat_deg, snapshot.lon_deg)
        ):
            alat, alon = flight_plan.destination_latlon
            dest_label = flight_plan.destination_id or "目的地"
            _append_unique_point(points, "現在地", snapshot.lat_deg, snapshot.lon_deg)
            _append_unique_point(points, dest_label, alat, alon)
            return points, f"現在地から{dest_label}まで"
        if flight_plan.destination_latlon is not None:
            alat, alon = flight_plan.destination_latlon
            _append_unique_point(points, flight_plan.destination_id or "目的地", alat, alon)
        if points:
            return points, "フライトプラン上"

    if snapshot is not None and _is_valid_latlon(snapshot.lat_deg, snapshot.lon_deg):
        _append_unique_point(points, "現在地", snapshot.lat_deg, snapshot.lon_deg)
        if _is_valid_latlon(snapshot.gps_next_lat_deg, snapshot.gps_next_lon_deg):
            _append_unique_point(
                points,
                snapshot.gps_next_id or "次WP",
                snapshot.gps_next_lat_deg,
                snapshot.gps_next_lon_deg,
            )
            return points, "現在地から次のウェイポイント"

    return points, "フライトプラン上"


def resolve_hyoko_command() -> tuple[list[str], Path | None]:
    """Locate the external `hyoko` CLI executable or sibling repository."""
    env_cmd = (os.environ.get("HYOKO_CMD") or "").strip()
    if env_cmd:
        return [env_cmd], None

    which_cmd = shutil.which("hyoko")
    if which_cmd:
        return [which_cmd], None

    sibling = Path(__file__).resolve().parents[2] / "hyoko"
    if (sibling / "hyoko" / "__main__.py").is_file():
        return [sys.executable, "-m", "hyoko"], sibling

    raise FileNotFoundError(
        "外部ツール hyoko が見つかりません。../hyoko を配置するか PATH / HYOKO_CMD に登録してください。"
    )


def _default_run_cli(
    cmd: Sequence[str],
    cwd: Path | None,
    payload: dict[str, Any],
    timeout_s: float,
) -> dict[str, Any]:
    proc = subprocess.run(
        list(cmd),
        cwd=str(cwd) if cwd is not None else None,
        input=json.dumps(payload, ensure_ascii=False),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=timeout_s,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if proc.returncode != 0:
        err_detail = (proc.stderr or proc.stdout or "").strip()
        try:
            err_obj = json.loads(err_detail)
            if isinstance(err_obj, dict) and err_obj.get("error"):
                err_detail = str(err_obj["error"])
        except Exception:
            pass
        raise RuntimeError(err_detail or f"hyoko 実行エラー (exit {proc.returncode})")
    data = json.loads(proc.stdout)
    if not isinstance(data, dict) or "max_elevation_ft" not in data:
        raise RuntimeError("hyoko の出力 JSON 形式が不正です。")
    return data


def format_terrain_reply_ja(
    result: dict[str, Any],
    scope_label: str = "フライトプラン上",
    flight_plan: FlightPlan | None = None,
) -> str:
    """Format a concise cockpit-radio Japanese answer from a hyoko JSON result."""
    max_ft = int(result["max_elevation_ft"])
    corridor_nm = float(result.get("corridor_nm", DEFAULT_CORRIDOR_NM))
    seg = result.get("segment") or {}
    seg_from = str(seg.get("from") or "").strip()
    seg_to = str(seg.get("to") or "").strip()

    corridor_str = f"{corridor_nm:.0f}" if corridor_nm.is_integer() else f"{corridor_nm:.1f}"
    if seg_from and seg_to and seg_from != seg_to:
        where_str = f"（{seg_from}〜{seg_to}間、左右{corridor_str}マイル幅）"
    elif seg_from:
        where_str = f"（{seg_from}付近、半径{corridor_str}マイル）"
    else:
        where_str = f"（左右{corridor_str}マイル幅）"

    reply = f"{scope_label}で一番高い地点の標高は{max_ft:,}フィートです{where_str}。"

    if flight_plan is not None and flight_plan.cruising_alt_ft is not None and flight_plan.cruising_alt_ft > 0:
        cruise_ft = int(round(flight_plan.cruising_alt_ft))
        diff_ft = cruise_ft - max_ft
        if diff_ft >= 0:
            reply += f"計画巡航高度{cruise_ft:,}フィートとの差は約{diff_ft:,}フィートです。"
        else:
            reply += f"計画巡航高度{cruise_ft:,}フィートは地形を下回っています。ご注意ください。"
    return reply


class RouteTerrainChecker:
    """Caches and queries route max terrain elevation via the external `hyoko` CLI."""

    def __init__(
        self,
        command_resolver: Callable[[], tuple[list[str], Path | None]] = resolve_hyoko_command,
        runner: Callable[[Sequence[str], Path | None, dict[str, Any], float], dict[str, Any]] = _default_run_cli,
        timeout_s: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        self._command_resolver = command_resolver
        self._runner = runner
        self.timeout_s = timeout_s
        self._lock = threading.Lock()
        self._cache: dict[tuple[Any, ...], dict[str, Any]] = {}

    def query_points(
        self,
        points: Sequence[dict[str, Any]],
        corridor_nm: float = DEFAULT_CORRIDOR_NM,
        zoom: int | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Run `hyoko` for the given points. Returns (result_dict, cache_hit)."""
        if not points:
            raise ValueError("座標が空のため最高標高を調べられません。")
        corridor_val = max(0.0, min(50.0, float(corridor_nm)))
        zoom_val = select_zoom_for_points(points) if zoom is None else max(4, min(13, int(zoom)))

        cache_key = (
            tuple((str(p.get("ident") or ""), round(float(p["lat"]), 4), round(float(p["lon"]), 4)) for p in points),
            round(corridor_val, 2),
            zoom_val,
        )
        with self._lock:
            cached = self._cache.get(cache_key)
            if cached is not None:
                return dict(cached), True

        cmd, cwd = self._command_resolver()
        payload = {
            "points": list(points),
            "corridor_nm": corridor_val,
            "zoom": zoom_val,
        }
        result = self._runner(cmd, cwd, payload, self.timeout_s)
        with self._lock:
            if len(self._cache) >= 32:
                self._cache.pop(next(iter(self._cache)))
            self._cache[cache_key] = dict(result)
        return result, False
