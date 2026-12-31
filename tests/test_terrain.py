"""Unit tests for Jaime's external `hyoko` terrain elevation integration."""

from __future__ import annotations

import asyncio
from pathlib import Path
import time
from typing import Any

from jaime.autopilot import AutopilotController
from jaime.flight_plan import FlightPlan, WaypointInfo
from jaime.live_brain import GeminiLiveBrain, _build_live_tools
from jaime.telemetry import TelemetryMonitor, TelemetrySnapshot
from jaime.terrain import (
    RouteTerrainChecker,
    build_route_points,
    format_terrain_reply_ja,
    select_zoom_for_points,
)


def _make_plan(cruising_alt_ft: float | None = 14000.0) -> FlightPlan:
    return FlightPlan(
        source_path=Path("test.pln"),
        title="RJTT -> RJAF",
        description="",
        departure_id="RJTT",
        destination_id="RJAF",
        fp_type="VFR",
        cruising_alt_ft=cruising_alt_ft,
        departure_latlon=(35.5533, 139.7811),
        destination_latlon=(36.1668, 137.9227),
        waypoints=(
            # Duplicate of departure (common in MSFS .PLN files) must be collapsed.
            WaypointInfo(ident="RJTT", latlon=(35.5533, 139.7811)),
            WaypointInfo(ident="FUJI", latlon=(35.3606, 138.7274)),
            WaypointInfo(ident="RJAF", latlon=(36.1668, 137.9227)),
        ),
    )


def _make_snapshot() -> TelemetrySnapshot:
    return TelemetrySnapshot(
        timestamp=time.time(),
        connected=True,
        title="PC-12",
        lat_deg=35.40,
        lon_deg=139.20,
        alt_msl_ft=10000.0,
        alt_agl_ft=5000.0,
        ias_kt=180.0,
        gs_kt=190.0,
        vs_fpm=0.0,
        hdg_mag_deg=260.0,
        pitch_deg=0.0,
        bank_deg=0.0,
        on_ground=False,
        ap_master=True,
        fd_active=True,
        ap_hdg_lock=False,
        ap_hdg_bug_deg=260.0,
        ap_alt_lock=True,
        ap_alt_bug_ft=10000.0,
        ap_vs_lock=False,
        ap_vs_bug_fpm=0.0,
        ap_nav_lock=True,
        flaps_pct=0.0,
        gear_down=False,
        gps_next_id="FUJI",
        gps_next_lat_deg=35.3606,
        gps_next_lon_deg=138.7274,
    )


def test_build_route_points_deduplicates_and_supports_from_current() -> None:
    plan = _make_plan()
    pts, label = build_route_points(plan)
    assert label == "フライトプラン上"
    assert [p["ident"] for p in pts] == ["RJTT", "FUJI", "RJAF"]

    snap = _make_snapshot()
    cur_pts, cur_label = build_route_points(plan, snapshot=snap, from_current=True)
    assert cur_label == "現在地からの経路"
    assert [p["ident"] for p in cur_pts] == ["現在地", "FUJI", "RJAF"]

    gps_only, gps_label = build_route_points(None, snapshot=snap, from_current=False)
    assert gps_label == "現在地から次のウェイポイント"
    assert [p["ident"] for p in gps_only] == ["現在地", "FUJI"]

    dst_pts, dst_label = build_route_points(None, snapshot=snap, destination=("LROP", 44.5718, 26.1033))
    assert dst_label == "現在地からLROPまで"
    assert [p["ident"] for p in dst_pts] == ["現在地", "LROP"]


def test_select_zoom_for_points_scales_down_for_long_routes() -> None:
    short = [{"lat": 35.0, "lon": 139.0}, {"lat": 35.5, "lon": 139.5}]
    medium = [{"lat": 35.0, "lon": 139.0}, {"lat": 37.0, "lon": 139.0}]
    long_leg = [{"lat": 35.0, "lon": 139.0}, {"lat": 40.0, "lon": 139.0}]
    assert select_zoom_for_points(short) == 10
    assert select_zoom_for_points(medium) == 9
    assert select_zoom_for_points(long_leg) == 8


def test_short_airport_search_uses_word_boundary() -> None:
    from jaime.airports import AirportDatabase, parse_ourairports_csv

    csv_text = (
        "id,ident,type,name,latitude_deg,longitude_deg,elevation_ft,iso_country,municipality,icao_code\n"
        "1,US-10096,small_airport,Drop Field,33.1251,-97.3461,700,US,Krum,\n"
        "2,LROP,large_airport,Bucharest Henri Coanda,44.5718,26.1033,314,RO,Bucharest,LROP\n"
    )
    db = AirportDatabase()
    db._by_ident = parse_ourairports_csv(csv_text)
    assert db.search_by_name("ROP") == []
    assert [r.icao_code for r in db.search_by_name("LROP")] == ["LROP"]


def test_ptt_listener_reconnects_after_hid_disconnect(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading
    from jaime import ptt as ptt_mod

    listener = object.__new__(ptt_mod.HidPttListener)
    listener.vid = 0x231D
    listener.pid = 0x0200
    listener.button = 5
    listener.device_path = "dev1"
    listener.product_name = "VKB"

    stop_event = threading.Event()
    attempts = [0]
    disconnects = [0]
    statuses: list[str] = []

    def fake_stream(path, cb, stop_event=None):
        attempts[0] += 1
        if attempts[0] == 1:
            raise OSError("GetOverlappedResult failed (err=1167)")
        stop_event.set()

    monkeypatch.setattr(ptt_mod, "_stream_hid_buttons", fake_stream)
    monkeypatch.setattr(ptt_mod, "find_hid_device", lambda v, p: ("dev2", "VKB"))
    listener.run(
        on_push=lambda: None,
        on_release=lambda: None,
        on_status=statuses.append,
        on_disconnect=lambda: disconnects.__setitem__(0, disconnects[0] + 1),
        stop_event=stop_event,
        retry_delay_s=0.01,
    )
    assert attempts[0] == 2
    assert disconnects[0] == 1
    assert any("再接続待機中" in s for s in statuses)
    assert any("再接続しました" in s for s in statuses)


def test_format_terrain_reply_ja_with_clearance_and_warning() -> None:
    res = {
        "max_elevation_ft": 12201,
        "max_elevation_m": 3719.0,
        "corridor_nm": 3.0,
        "segment": {"from": "RJTT", "to": "FUJI"},
    }
    ok_msg = format_terrain_reply_ja(res, flight_plan=_make_plan(cruising_alt_ft=14000.0))
    assert "12,201フィート" in ok_msg
    assert "RJTT〜FUJI間" in ok_msg
    assert "約1,799フィート" in ok_msg

    warn_msg = format_terrain_reply_ja(res, flight_plan=_make_plan(cruising_alt_ft=10000.0))
    assert "地形を下回っています" in warn_msg


def test_live_brain_tool_calls_hyoko_checker_and_caches() -> None:
    tool_names = [d["name"] for d in _build_live_tools()[0]["functionDeclarations"]]
    assert "get_route_max_elevation" in tool_names

    calls: list[dict[str, Any]] = []

    def fake_runner(cmd, cwd, payload, timeout_s):
        calls.append(payload)
        return {
            "max_elevation_ft": 12201,
            "max_elevation_m": 3719.0,
            "location": {"lat": 35.3605, "lon": 138.7264},
            "segment": {"from": "RJTT", "to": "FUJI"},
            "corridor_nm": payload["corridor_nm"],
            "zoom": payload["zoom"],
            "tile_count": 15,
            "failed_tiles": 0,
            "source": "aws-terrain-tiles-terrarium",
        }

    checker = RouteTerrainChecker(
        command_resolver=lambda: (["hyoko"], None),
        runner=fake_runner,
    )
    monitor = TelemetryMonitor(poll_interval_s=5.0, use_mock=True)
    autopilot = AutopilotController(monitor)
    brain = GeminiLiveBrain(api_key="test-key", autopilot=autopilot, terrain_checker=checker)
    try:
        logs: list[str] = []
        plan = _make_plan(cruising_alt_ft=14000.0)
        res1, end1 = asyncio.run(
            brain._handle_tool_call(
                {"name": "get_route_max_elevation", "args": {}},
                _make_snapshot(),
                plan,
                logs,
            )
        )
        assert end1 is False
        assert res1["status"] == "ok"
        assert "12,201フィート" in res1["reply"]
        assert res1["cache_hit"] is False
        assert len(calls) == 1

        # Second call hits in-memory cache without re-running hyoko.
        res2, _ = asyncio.run(
            brain._handle_tool_call(
                {"name": "get_route_max_elevation", "args": {}},
                _make_snapshot(),
                plan,
                logs,
            )
        )
        assert res2["cache_hit"] is True
        assert len(calls) == 1

        # No flight plan and no GPS snapshot returns clean not_found reply.
        res_empty, _ = asyncio.run(
            brain._handle_tool_call(
                {"name": "get_route_max_elevation", "args": {}},
                None,
                None,
                logs,
            )
        )
        assert res_empty["status"] == "not_found"
    finally:
        brain.close()


def test_build_route_points_with_destination_only_plan() -> None:
    from jaime.flight_plan import build_destination_plan

    dest_plan = build_destination_plan("RJTT", "25R", airport_latlon=(35.5523, 139.7797))
    points, scope = build_route_points(flight_plan=dest_plan, snapshot=_make_snapshot())
    assert [p["ident"] for p in points] == ["現在地", "RJTT"]
    assert scope == "現在地からRJTTまで"
