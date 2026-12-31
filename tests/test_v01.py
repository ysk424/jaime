"""Unit tests for Jaime: flight plan mission isolation, telemetry, immediate AP/ILS execution, and facility parsing."""

from __future__ import annotations

import asyncio
from pathlib import Path
import struct
import time

import pytest
from simconnect import RECV_ID_VOR_LIST_HAS_GLIDE_SLOPE, RECV_ID_VOR_LIST_HAS_LOCALIZER

from jaime.airports import AirportDatabase, parse_ourairports_csv
from jaime.app import build_parser
from jaime.autopilot import (
    AutopilotController,
    normalize_runway_code,
    parse_ils_search_result,
    parse_latlon_search_result,
    resolve_direct_to_target,
    validate_overhead_switches,
    validate_proposal,
)
from jaime.flight_plan import (
    FlightPlanStore,
    build_destination_plan,
    parse_destination_args,
    parse_msfs_lla,
    parse_pln_file,
)
from jaime.live_brain import GeminiLiveBrain, _build_live_tools
from jaime.notepad import FlightNotepad
from jaime.screen import CapturedScreen, ScreenCapturer, parse_screen_inspection_result
from jaime.telemetry import (
    IlsFacility,
    TelemetryMonitor,
    TelemetrySnapshot,
    initial_bearing_deg,
    parse_airport_facility_entries,
    parse_vor_facility_entries,
    select_best_ils,
)

SAMPLE_MSFS2024_PLN = """<?xml version="1.0" encoding="UTF-8"?>
<SimBase.Document>
    <FlightPlan.FlightPlan>
        <DepartureID>OMAK</DepartureID>
        <DestinationID>OMAL</DestinationID>
        <Title>OMAK - OMAL</Title>
        <Descr>Flight from OMAK to OMAL</Descr>
        <FPType>VFR</FPType>
        <CruisingAlt>-1.000</CruisingAlt>
        <DepartureLLA>N24° 15' 42.00",E55° 36' 33.00",+000869.00</DepartureLLA>
        <DestinationLLA>N24° 15' 42.00",E55° 36' 33.00",+000869.00</DestinationLLA>
        <DepartureDetails>
            <RunwayNumberFP>33</RunwayNumberFP>
            <DepartureVisualPattern>
                <VisualPatternDistance>1.500</VisualPatternDistance>
                <VisualPatternAltitude>1500.000</VisualPatternAltitude>
            </DepartureVisualPattern>
        </DepartureDetails>
        <ApproachDetails>
            <ApproachVisualPattern>
                <ApproachVisualPatternType>Long Final</ApproachVisualPatternType>
                <VisualPatternDistance>1.500</VisualPatternDistance>
                <VisualPatternAltitude>1500.000</VisualPatternAltitude>
            </ApproachVisualPattern>
        </ApproachDetails>
        <ATCWaypoint id="OMAK">
            <ATCWaypointType>Airport</ATCWaypointType>
            <WorldPosition>N24° 15' 42.00",E55° 36' 33.00",+000869.00</WorldPosition>
        </ATCWaypoint>
        <ATCWaypoint id="ALAIN">
            <ATCWaypointType>Intersection</ATCWaypointType>
            <WorldPosition>N24° 18' 00.00",E55° 40' 00.00",+003000.00</WorldPosition>
        </ATCWaypoint>
        <ATCWaypoint id="OMAL">
            <ATCWaypointType>Airport</ATCWaypointType>
            <WorldPosition>N24° 15' 42.00",E55° 36' 33.00",+000869.00</WorldPosition>
        </ATCWaypoint>
    </FlightPlan.FlightPlan>
</SimBase.Document>
"""


def _sample_snapshot(
    hdg: float = 335.2,
    alt: float = 3500.0,
    on_ground: bool = False,
    lat: float = 24.2617,
    lon: float = 55.6092,
    gps_app_apt: str = "",
    gps_app_id: str = "",
) -> TelemetrySnapshot:
    return TelemetrySnapshot(
        timestamp=time.time(),
        connected=True,
        title="Microsoft Vision Jet Executive Seating",
        lat_deg=lat,
        lon_deg=lon,
        alt_msl_ft=alt,
        alt_agl_ft=2500.0 if not on_ground else 3.0,
        ias_kt=160.0 if not on_ground else 0.0,
        gs_kt=170.0 if not on_ground else 0.0,
        vs_fpm=0.0,
        hdg_mag_deg=hdg,
        pitch_deg=-1.0,
        bank_deg=0.0,
        on_ground=on_ground,
        ap_master=False,
        fd_active=True,
        ap_hdg_lock=False,
        ap_hdg_bug_deg=0.0,
        ap_alt_lock=False,
        ap_alt_bug_ft=0.0,
        ap_vs_lock=False,
        ap_vs_bug_fpm=0.0,
        ap_nav_lock=False,
        flaps_pct=0.0,
        gear_down=on_ground,
        gps_approach_airport_id=gps_app_apt,
        gps_approach_id=gps_app_id,
    )


def test_parse_msfs2024_pln_and_lla(tmp_path: Path) -> None:
    lla = parse_msfs_lla('N24° 15\' 42.00",E55° 36\' 33.00",+000869.00')
    assert lla is not None
    assert abs(lla[0] - 24.261667) < 0.001
    assert abs(lla[1] - 55.609167) < 0.001

    sw = parse_msfs_lla('S33* 56\' 46.00",W118* 24\' 29.00",+000125.00')
    assert sw is not None and sw[0] < -33.9 and sw[1] < -118.4

    pln_file = tmp_path / "flight.PLN"
    pln_file.write_text(SAMPLE_MSFS2024_PLN, encoding="utf-8")

    plan = parse_pln_file(pln_file)
    assert plan.departure_id == "OMAK"
    assert plan.destination_id == "OMAL"
    assert plan.fp_type == "VFR"
    assert plan.cruising_alt_ft is None  # -1.000 treated as unset
    assert plan.departure_runway == "33"
    assert plan.departure_latlon is not None
    assert "Long Final" in (plan.approach_pattern or "")
    assert [w.ident for w in plan.waypoints] == ["OMAK", "ALAIN", "OMAL"]

    prompt_txt = plan.to_prompt_text()
    assert "OMAK" in prompt_txt and "OMAL" in prompt_txt and "RWY 33" in prompt_txt

    store = FlightPlanStore(pln_path=pln_file)
    assert store.get_plan() == plan


def test_stale_flight_plan_rejected_and_cleared_between_missions(tmp_path: Path) -> None:
    pln_file = tmp_path / "flight.PLN"
    pln_file.write_text(SAMPLE_MSFS2024_PLN, encoding="utf-8")

    store = FlightPlanStore(desktop_dirs=[tmp_path])

    # 1. Matching aircraft location at OMAK -> accepted from fixed desktop/flight.pln (case-insensitive)
    matching_snap = _sample_snapshot(lat=24.2617, lon=55.6092, on_ground=True)
    loaded = store.get_plan(snapshot=matching_snap)
    assert loaded is not None and loaded.destination_id == "OMAL"
    assert store.source_kind == "desktop"

    # 2. New career mission starts in Japan (RJTT) while stale flight.pln remains on Desktop -> rejected!
    tokyo_snap = _sample_snapshot(lat=35.5494, lon=139.7798, on_ground=True)
    stale = store.get_plan(snapshot=tokyo_snap)
    assert stale is None
    assert store.source_kind == "rejected_stale"
    assert store.last_rejection_reason is not None

    # 3. Same region but GPS approach airport points to a different mission airport (OMDB != OMAL) -> rejected!
    diff_apt_snap = _sample_snapshot(lat=24.2617, lon=55.6092, on_ground=False, gps_app_apt="OMDB", gps_app_id="ILS 30L")
    stale_apt = store.get_plan(snapshot=diff_apt_snap)
    assert stale_apt is None
    assert "OMDB" in (store.last_rejection_reason or "")

    # 4. Overwriting flight.pln reloads automatically; removing it clears cached plan immediately
    assert store.get_plan(snapshot=matching_snap) is not None
    pln_file.unlink()
    assert store.get_plan(snapshot=matching_snap) is None
    assert store.source_kind == "none"


def test_validate_proposal_ap_and_nav1_safety_guards() -> None:
    air_snap = _sample_snapshot(hdg=335.4, alt=4520.0, on_ground=False)
    cmd, err = validate_proposal(
        {
            "sync_heading_to_current": True,
            "heading_mode": True,
            "nav1_freq_mhz": 109.30,
            "nav1_course_deg": 120,
            "approach_mode": True,
        },
        air_snap,
    )
    assert err is None and cmd is not None
    assert cmd.heading_deg == 335
    assert cmd.heading_mode is True
    assert cmd.nav1_freq_mhz == 109.30
    assert cmd.nav1_course_deg == 120
    assert cmd.approach_mode is True
    assert "ILS 109.30" in cmd.summary_ja()

    # Out-of-envelope altitude rejected
    _, err_alt = validate_proposal({"altitude_ft": 85000}, air_snap)
    assert err_alt is not None

    # Out-of-envelope VS rejected
    _, err_vs = validate_proposal({"vertical_speed_fpm": -9000}, air_snap)
    assert err_vs is not None

    # Out-of-band NAV1 frequency rejected
    _, err_freq = validate_proposal({"nav1_freq_mhz": 128.50}, air_snap)
    assert err_freq is not None

    # AP master ON blocked while on ground
    gnd_snap = _sample_snapshot(on_ground=True)
    _, err_gnd = validate_proposal({"ap_master": True}, gnd_snap)
    assert err_gnd is not None


def test_live_brain_immediate_ap_auto_ils_and_session_end(tmp_path: Path) -> None:
    ifr_xml = """<?xml version="1.0" encoding="UTF-8"?>
<SimBase.Document>
    <FlightPlan.FlightPlan>
        <DepartureID>OMAL</DepartureID>
        <DestinationID>OBBI</DestinationID>
        <Title>OMAL - OBBI</Title>
        <Descr>Flight from OMAL to OBBI</Descr>
        <FPType>IFR</FPType>
        <CruisingAlt>14000.000</CruisingAlt>
        <ApproachDetails>
            <ApproachTypeFP>ILS</ApproachTypeFP>
            <RunwayNumberFP>12</RunwayNumberFP>
            <RunwayDesignatorFP>LEFT</RunwayDesignatorFP>
            <TransitionFP>BHR</TransitionFP>
        </ApproachDetails>
    </FlightPlan.FlightPlan>
</SimBase.Document>
"""
    pln_path = tmp_path / "CUSTOMFLIGHT.PLN"
    pln_path.write_text(ifr_xml, encoding="utf-8")
    plan = parse_pln_file(pln_path)

    monitor = TelemetryMonitor(poll_interval_s=5.0, use_mock=True)
    monitor.start()
    ap = AutopilotController(monitor=monitor, verify_delay_s=0.0)
    live = GeminiLiveBrain(api_key="dummy", autopilot=ap, idle_timeout_s=10.0)
    try:
        snap = _sample_snapshot(hdg=270.0, on_ground=False)
        logs: list[str] = []

        # 1. Immediate AP execution (no two-phase proposal)
        resp1, end1 = asyncio.run(
            live._handle_tool_call(
                {
                    "id": "c1",
                    "name": "set_autopilot_actions",
                    "args": {"sync_heading_to_current": True, "heading_mode": True},
                },
                snap,
                plan,
                logs,
            )
        )
        assert resp1["status"] == "executed_ok"
        assert end1 is False
        assert "270" in resp1["summary"] and "セットしました" in resp1["summary"]
        after = monitor.refresh_now()
        assert after is not None and round(after.ap_hdg_bug_deg) == 270 and after.ap_hdg_lock is True

        # 2. Auto ILS lookup (SimConnect facility hit) -> immediate NAV1 Active + Course tuning
        monitor.lookup_nearby_ils = lambda _apt, _rwy, _ll=None: IlsFacility(  # type: ignore[method-assign]
            ident="IBHR",
            freq_mhz=109.50,
            localizer_deg=121.0,
            has_glideslope=True,
            lat_deg=26.27,
            lon_deg=50.63,
            distance_nm=0.8,
        )
        resp2, end2 = asyncio.run(
            live._handle_tool_call(
                {"id": "c2", "name": "set_ils_for_runway", "args": {}},
                snap,
                plan,
                logs,
            )
        )
        assert resp2["status"] == "executed_ok"
        assert "109.50" in resp2["summary"] and "セットしました" in resp2["summary"]
        assert end2 is False
        after_ils = monitor.refresh_now()
        assert after_ils is not None
        assert abs(after_ils.nav1_active_mhz - 109.50) < 0.01
        assert round(after_ils.nav1_obs_deg) == 121

        # 3. Auto ILS fallback via Web Search when outside SimConnect local bubble
        monitor.lookup_nearby_ils = lambda _apt, _rwy, _ll=None: None  # type: ignore[method-assign]
        live._lookup_ils_via_web_sync = lambda _apt, _rwy: (110.90, 301)  # type: ignore[method-assign]
        resp3, _ = asyncio.run(
            live._handle_tool_call(
                {"id": "c3", "name": "set_ils_for_runway", "args": {"runway": "30R"}},
                snap,
                plan,
                logs,
            )
        )
        assert resp3["status"] == "executed_ok"
        assert resp3["source"] == "WebSearch"
        after_web = monitor.refresh_now()
        assert after_web is not None and abs(after_web.nav1_active_mhz - 110.90) < 0.01

        # 4. Explicit end_session
        resp4, end4 = asyncio.run(
            live._handle_tool_call({"id": "c4", "name": "end_session", "args": {}}, snap, plan, logs)
        )
        assert resp4["status"] == "ending"
        assert end4 is True
    finally:
        live.close()
        monitor.stop()


def test_facility_binary_parsers_and_ils_helpers() -> None:
    # Pack a synthetic pack(1) 77-byte SIMCONNECT_DATA_FACILITY_VOR entry (ILS with localizer + glideslope)
    icao = b"IBHR\x00\x00\x00\x00\x00"
    flags = RECV_ID_VOR_LIST_HAS_LOCALIZER | RECV_ID_VOR_LIST_HAS_GLIDE_SLOPE
    vor_entry = icao + struct.pack(
        "<dddfIIfdddf",
        26.2708,
        50.6336,
        2.0,
        2.5,
        109_500_000,
        flags,
        121.0,
        26.2700,
        50.6300,
        2.0,
        3.0,
    )
    assert len(vor_entry) == 77
    parsed = parse_vor_facility_entries(vor_entry, 1)
    assert len(parsed) == 1
    assert parsed[0].ident == "IBHR"
    assert abs(parsed[0].freq_mhz - 109.50) < 0.001
    assert parsed[0].has_glideslope is True

    # Also test 8-byte aligned 80-byte entry (3 bytes padding after 9-byte ICAO)
    aligned_entry = icao + b"\x00\x00\x00" + struct.pack(
        "<dddfIIfdddf",
        26.2708,
        50.6336,
        2.0,
        2.5,
        110_300_000,
        flags,
        301.0,
        26.2700,
        50.6300,
        2.0,
        3.0,
    )
    parsed_aligned = parse_vor_facility_entries(aligned_entry, 1)
    assert len(parsed_aligned) == 1
    assert abs(parsed_aligned[0].freq_mhz - 110.30) < 0.001

    best = select_best_ils(
        parsed + parsed_aligned,
        runway="12L",
        target_latlon=(26.2708, 50.6336),
    )
    assert best is not None and abs(best.freq_mhz - 109.50) < 0.001

    # Airport facility parser
    apt_entry = b"OBBI\x00\x00\x00\x00\x00" + struct.pack("<ddd", 26.2708, 50.6336, 2.0)
    apts = parse_airport_facility_entries(apt_entry, 1)
    assert "OBBI" in apts and abs(apts["OBBI"][0] - 26.2708) < 0.001

    # Runway & search-result parsing helpers
    assert normalize_runway_code("ILS 12L") == "12L"
    assert normalize_runway_code("RWY 9") == "09"
    assert parse_ils_search_result("FREQ=109.30 COURSE=121") == (109.30, 121)
    assert parse_ils_search_result("FREQ=NONE") == (None, None)


def test_mission_change_detection_on_aircraft_or_location_jump() -> None:
    events: list[str] = []
    monitor = TelemetryMonitor(poll_interval_s=5.0, use_mock=True, on_mission_change=events.append)
    s1 = _sample_snapshot(lat=24.26, lon=55.61, on_ground=True)
    s2 = _sample_snapshot(lat=35.55, lon=139.78, on_ground=True)
    reason = monitor._detect_mission_jump(s1, s2)
    assert reason is not None
    monitor._notify_mission_change(reason)
    assert monitor.mission_generation == 1
    assert len(events) == 1


def test_gps_and_nav1_glass_cockpit_formatting() -> None:
    snap = TelemetrySnapshot.from_simdata(
        {
            "TITLE": "Microsoft Vision Jet Executive Seating",
            "PLANE ALTITUDE": 14000.0,
            "AUTOPILOT APPROACH HOLD": 1,
            "NAV ACTIVE FREQUENCY:1": 109.50,
            "NAV STANDBY FREQUENCY:1": 110.30,
            "NAV IDENT:1": "IBHR",
            "NAV OBS:1": 121.0,
            "NAV HAS LOCALIZER:1": 1,
            "NAV HAS GLIDE SLOPE:1": 1,
            "GPS IS ACTIVE FLIGHT PLAN": 1,
            "GPS FLIGHT PLAN WP COUNT": 15.0,
            "GPS FLIGHT PLAN WP INDEX": 4.0,
            "GPS WP PREV ID": "SUVDU",
            "GPS WP NEXT ID": "GIDOB",
            "GPS WP DISTANCE": 18520.0,
            "GPS WP DESIRED TRACK": 312.0,
            "GPS WP ETE": 185.0,
            "GPS ETE": 2400.0,
            "GPS APPROACH AIRPORT ID": "OBBI",
            "GPS APPROACH APPROACH ID": "ILS 12L",
            "GPS APPROACH TRANSITION ID": "BHR",
            "GPS IS APPROACH LOADED": 1,
        }
    )
    txt = snap.to_glass_cockpit_text()
    assert "SUVDU -> GIDOB" in txt
    assert "4/15" in txt
    assert "10.0 NM" in txt
    assert "312°" in txt
    assert "APR" in txt
    assert "109.50 MHz" in txt
    assert "LOC受信" in txt and "GS受信" in txt
    assert "OBBI ILS 12L" in txt


def test_virtual_direct_to_bearing_magvar_and_live_execution(tmp_path: Path) -> None:
    # 1. Pure bearing & magnetic variation math (due North -> true 0°, magvar +7°W => mag 007°)
    assert abs(initial_bearing_deg(35.0, 139.0, 36.0, 139.0) - 0.0) < 0.01
    assert abs(initial_bearing_deg(35.0, 139.0, 35.0, 140.0) - 90.0) < 0.5
    assert parse_latlon_search_result("LAT=35.5494 LON=139.7798") == (35.5494, 139.7798)
    assert parse_latlon_search_result("LAT=NONE") is None

    # Aircraft heading true 000°, magnetic 007° (7° West magvar, like Tokyo)
    tokyo_snap = TelemetrySnapshot.from_simdata(
        {
            "TITLE": "Vision Jet",
            "PLANE LATITUDE": 35.0,
            "PLANE LONGITUDE": 139.0,
            "PLANE HEADING DEGREES MAGNETIC": 7.0,
            "PLANE HEADING DEGREES TRUE": 0.0,
            "GPS IS ACTIVE FLIGHT PLAN": 1,
            "GPS WP NEXT ID": "HANED",
            "GPS WP NEXT LAT": 36.0,
            "GPS WP NEXT LON": 139.0,
        }
    )
    res_gps, err_gps = resolve_direct_to_target("", tokyo_snap, None)
    assert err_gps is None and res_gps is not None
    assert res_gps.label == "HANED"
    assert res_gps.bearing_mag_deg == 7
    assert abs(res_gps.distance_nm - 60.0) < 0.5
    assert res_gps.source == "LiveGPS"
    assert "HANEDへ方位007" in res_gps.format_confirmation_ja()

    # 2. Live brain direct_to_waypoint using .PLN when Live GPS has no active plan
    pln_file = tmp_path / "CUSTOMFLIGHT.PLN"
    pln_file.write_text(SAMPLE_MSFS2024_PLN, encoding="utf-8")
    plan = parse_pln_file(pln_file)

    monitor = TelemetryMonitor(poll_interval_s=5.0, use_mock=True)
    monitor.start()
    ap = AutopilotController(monitor=monitor, verify_delay_s=0.0)
    offline_db = AirportDatabase(cache_path=tmp_path / "no_airports.csv", allow_network=False)
    live = GeminiLiveBrain(
        api_key="dummy",
        autopilot=ap,
        idle_timeout_s=10.0,
        airport_db=offline_db,
    )
    try:
        # Position just south-west of ALAIN (N24°18', E55°40' = 24.300, 55.667) -> NE heading ~055°
        snap_pln = _sample_snapshot(lat=24.20, lon=55.55, on_ground=False)
        logs: list[str] = []
        resp, ended = asyncio.run(
            live._handle_tool_call(
                {"id": "d1", "name": "direct_to_waypoint", "args": {"target": "ALAIN"}},
                snap_pln,
                plan,
                logs,
            )
        )
        assert resp["status"] == "executed_ok"
        assert ended is False
        assert "ALAIN" in resp["summary"] and "HDGオン、セットしました" in resp["summary"]
        after = monitor.refresh_now()
        assert after is not None
        assert after.ap_hdg_lock is True
        assert 40 <= after.ap_hdg_bug_deg <= 65

        # 3. Web fallback for named target outside .PLN, OurAirports, and SimConnect bubble
        live._lookup_coords_via_web_sync = lambda _q, _s: (25.2528, 55.3644)  # type: ignore[method-assign]
        resp2, _ = asyncio.run(
            live._handle_tool_call(
                {"id": "d2", "name": "direct_to_waypoint", "args": {"target": "Burj Khalifa"}},
                snap_pln,
                plan,
                logs,
            )
        )
        assert resp2["status"] == "executed_ok"
        assert resp2["source"] == "WebSearch"
        after2 = monitor.refresh_now()
        assert after2 is not None and after2.ap_hdg_lock is True
        assert 340 <= after2.ap_hdg_bug_deg <= 360 or after2.ap_hdg_bug_deg <= 5
    finally:
        live.close()
        monitor.stop()


SAMPLE_OURAIRPORTS_CSV = """id,ident,type,name,latitude_deg,longitude_deg,elevation_ft,continent,iso_country,iso_region,municipality,scheduled_service,icao_code,iata_code,gps_code,local_code
1,RJTT,large_airport,"Tokyo Haneda International Airport",35.552258,139.779694,35,AS,JP,JP-13,Tokyo,yes,RJTT,HND,RJTT,
2,OMAL,medium_airport,"Al Ain International Airport",24.2617,55.6092,869,AS,AE,AE-AZ,"Al Ain",yes,OMAL,AAN,OMAL,
3,LFLJ,small_airport,"Courchevel Altiport",45.396702,6.63472,6588,EU,FR,FR-ARA,Courchevel,no,LFLJ,CVF,LFLJ,
"""


def test_ourairports_csv_parser_and_local_cache_lookup(tmp_path: Path) -> None:
    by_ident, by_icao = parse_ourairports_csv(SAMPLE_OURAIRPORTS_CSV)
    assert "RJTT" in by_ident and "LFLJ" in by_icao
    assert abs(by_ident["RJTT"].lat_deg - 35.552258) < 0.0001
    assert by_ident["LFLJ"].elevation_ft == 6588.0

    cache_file = tmp_path / "airports.csv"
    cache_file.write_text(SAMPLE_OURAIRPORTS_CSV, encoding="utf-8")
    db = AirportDatabase(cache_path=cache_file, allow_network=False)
    rec = db.lookup("omal")
    assert rec is not None
    assert rec.icao_code == "OMAL"
    assert rec.name == "Al Ain International Airport"
    assert db.lookup_latlon("LFLJ") == (45.396702, 6.63472)


def test_cli_destination_and_airport_coordinates_tools(tmp_path: Path) -> None:
    cache_file = tmp_path / "airports.csv"
    cache_file.write_text(SAMPLE_OURAIRPORTS_CSV, encoding="utf-8")
    db = AirportDatabase(cache_path=cache_file, allow_network=False)

    # 1. parse_destination_args validates optional 4-char ICAO + optional runway
    assert parse_destination_args(None, None) == (None, None)
    assert parse_destination_args("rjtt", None) == ("RJTT", None)
    assert parse_destination_args("rjtt", "25r") == ("RJTT", "25R")
    assert parse_destination_args("LFLJ", "4") == ("LFLJ", "04")
    with pytest.raises(ValueError):
        parse_destination_args(None, "25R")
    with pytest.raises(ValueError):
        parse_destination_args("25R", None)
    with pytest.raises(ValueError):
        parse_destination_args("RJTT", "99Z")

    # 2. CLI parser accepts optional positional destination and runway (with or without flags)
    parser = build_parser()
    a_empty = parser.parse_args([])
    assert a_empty.destination is None and a_empty.runway is None
    a_apt = parser.parse_args(["RJTT"])
    assert a_apt.destination == "RJTT" and a_apt.runway is None
    a_both = parser.parse_args(["RJTT", "25R", "--mock"])
    assert a_both.destination == "RJTT" and a_both.runway == "25R" and a_both.mock is True
    a_flags_first = parser.parse_args(["--mock", "RJTT", "25R"])
    assert a_flags_first.destination == "RJTT" and a_flags_first.runway == "25R" and a_flags_first.mock is True

    # 3. FlightPlanStore with CLI destination ignores Desktop/flight.pln and survives clear()
    stale_pln = tmp_path / "flight.PLN"
    stale_pln.write_text(SAMPLE_MSFS2024_PLN, encoding="utf-8")
    rjtt = db.lookup("RJTT")
    assert rjtt is not None

    disabled_store = FlightPlanStore(desktop_dirs=[tmp_path], enable_pln=False)
    assert disabled_store.get_plan() is None

    store = FlightPlanStore(
        desktop_dirs=[tmp_path],
        destination_icao="RJTT",
        destination_runway="25R",
        destination_name=rjtt.name,
        destination_latlon=(rjtt.lat_deg, rjtt.lon_deg),
        enable_pln=False,
    )
    store.clear()
    dest_plan = store.get_plan()
    assert dest_plan is not None
    assert store.source_kind == "cli"
    assert dest_plan.is_destination_only is True
    assert dest_plan.destination_id == "RJTT"
    assert dest_plan.effective_arrival_runway() == "25R"
    assert dest_plan.destination_latlon is not None
    assert abs(dest_plan.destination_latlon[0] - 35.552258) < 0.0001
    assert "RJTT" in dest_plan.to_prompt_text()
    assert "RWY 25R" in dest_plan.to_prompt_text()

    # 4. reload_flight_plan tool is removed from Live tool declarations
    tool_names = [d["name"] for d in _build_live_tools()[0]["functionDeclarations"]]
    assert "reload_flight_plan" not in tool_names

    monitor = TelemetryMonitor(poll_interval_s=5.0, use_mock=True)
    monitor.start()
    ap = AutopilotController(monitor=monitor, verify_delay_s=0.0)
    live = GeminiLiveBrain(
        api_key="dummy",
        autopilot=ap,
        idle_timeout_s=10.0,
        flight_plan_store=store,
        airport_db=db,
    )
    try:
        snap = _sample_snapshot(lat=35.0, lon=139.0, on_ground=False)
        logs: list[str] = []

        # Context prompt clearly shows startup-specified destination & runway
        ctx = live._build_context_text(snap, dest_plan)
        assert "【目的地（起動時指定）】" in ctx
        assert "RJTT" in ctx and "RWY 25R" in ctx

        # locate_target with empty target defaults to CLI destination airport
        resp_apt, _ = asyncio.run(
            live._handle_tool_call(
                {"id": "a1", "name": "locate_target", "args": {}},
                snap,
                dest_plan,
                logs,
            )
        )
        assert resp_apt["status"] == "ok"
        assert resp_apt["icao_code"] == "RJTT"
        assert resp_apt["source"] == "OurAirports"
        assert abs(resp_apt["latitude_deg"] - 35.55226) < 0.001
        assert resp_apt["elevation_ft"] == 35
        assert "distance_nm" in resp_apt and "bearing_mag_deg" in resp_apt

        # Virtual Direct-To to 4-letter ICAO resolves instantly from OurAirports without Web search
        resp_dto, _ = asyncio.run(
            live._handle_tool_call(
                {"id": "d3", "name": "direct_to_waypoint", "args": {"target": "LFLJ"}},
                snap,
                dest_plan,
                logs,
            )
        )
        assert resp_dto["status"] == "executed_ok"
        assert resp_dto["source"] == "OurAirports"
        assert "LFLJ" in resp_dto["summary"]

        # Context with no destination does not prompt for flight plan loading
        ctx_empty = live._build_context_text(snap, None)
        assert "【目的地】" in ctx_empty and "未指定" in ctx_empty
    finally:
        live.close()
        monitor.stop()


def test_build_destination_plan_direct() -> None:
    plan = build_destination_plan("kjfk", "31L", airport_name="JFK", airport_latlon=(40.6413, -73.7781))
    assert plan.destination_id == "KJFK"
    assert plan.effective_arrival_runway() == "31L"
    assert plan.is_destination_only is True
    assert "KJFK (JFK)" in plan.to_prompt_text()
    assert "RWY 31L" in plan.to_prompt_text()


def test_notepad_persistence_manual_edit_and_clear(tmp_path: Path) -> None:
    memo_file = tmp_path / "jaime_memo.local.txt"
    pad = FlightNotepad(path=memo_file)
    assert memo_file.is_file()
    assert pad.is_empty()
    assert pad.line_count() == 0
    assert "空" in pad.summary_status()

    # Append entries via voice tool API
    pad.add_entry("目的地: OBBI (バーレーン国際空港) / 標高: 6 ft")
    pad.add_entry("RWY 12L ILS: 109.50 / CRS 121")
    assert pad.line_count() == 2
    assert "OBBI" in pad.to_prompt_text() and "109.50" in pad.to_prompt_text()

    # Manual edit in external text editor is reflected immediately
    memo_file.write_text("手動追記: LFLJ 標高 6588 ft\n", encoding="utf-8")
    assert pad.line_count() == 1
    assert "LFLJ" in pad.to_prompt_text()

    # Replace mode overwrites existing content
    pad.add_entry("新ルート: RJTT -> RJFF", replace=True)
    assert pad.line_count() == 1
    assert "LFLJ" not in pad.read_text() and "RJFF" in pad.read_text()

    # Clear removes everything
    removed = pad.clear()
    assert removed == 1
    assert pad.is_empty()
    assert memo_file.read_text(encoding="utf-8") == ""


def test_screen_inspection_parser_and_live_notepad_workflow(tmp_path: Path) -> None:
    ans, note = parse_screen_inspection_result(
        "ANSWER: 目的地はバーレーン国際空港、標高6フィート、RWY 12LのILSは109.50です。\n"
        "NOTE: 目的地: OBBI バーレーン国際 / 標高: 6ft / RWY12L ILS: 109.50 CRS 121",
        expect_note=True,
    )
    assert "バーレーン" in ans
    assert note is not None and "109.50" in note

    ans_none, note_none = parse_screen_inspection_result("ANSWER: 確認できませんでした。\nNOTE: NONE", expect_note=True)
    assert "確認できません" in ans_none and note_none is None

    memo_file = tmp_path / "live_memo.local.txt"
    pad = FlightNotepad(path=memo_file)
    fake_capturer = ScreenCapturer(
        monitor_index=1,
        capture_fn=lambda idx: CapturedScreen(jpeg_bytes=b"\xff\xd8\xff\xd9", width=1920, height=1080, monitor_index=idx),
    )

    monitor = TelemetryMonitor(poll_interval_s=5.0, use_mock=True)
    monitor.start()
    ap = AutopilotController(monitor=monitor, verify_delay_s=0.0)
    live = GeminiLiveBrain(
        api_key="dummy",
        autopilot=ap,
        idle_timeout_s=10.0,
        notepad=pad,
        screen_capturer=fake_capturer,
    )
    try:
        # Stub Vision call so test stays offline
        live._inspect_screen_sync = (  # type: ignore[method-assign]
            lambda q, save_to_note=False, note_focus="", snapshot=None: (
                "目的地はクシュヴェルLFLJ、標高6588フィートです。",
                "目的地: LFLJ Courchevel / 標高: 6588ft / 座標: 45.3967, 6.6347" if save_to_note else None,
                "1920x1080 monitor=1 (1KB)",
            )
        )
        snap = _sample_snapshot()
        logs: list[str] = []

        # 1. Inspect fullscreen (e.g. Shitami / Flight Plan) and save selected items into text notepad
        r1, end1 = asyncio.run(
            live._handle_tool_call(
                {
                    "id": "s1",
                    "name": "inspect_screen",
                    "args": {
                        "question": "フライトプラン画面から目的地空港名・標高・座標を読み取る",
                        "save_to_note": True,
                        "note_focus": "目的地空港名・標高・座標",
                    },
                },
                snap,
                None,
                logs,
            )
        )
        assert r1["status"] == "ok" and end1 is False
        assert "LFLJ" in (r1["saved_note"] or "")
        assert "6588ft" in pad.read_text()

        # 2. Additional verbal note via add_note -> both appear in every turn's context block
        r2, _ = asyncio.run(
            live._handle_tool_call(
                {"id": "n1", "name": "add_note", "args": {"content": "ILS: 109.30 CRS 120"}},
                snap,
                None,
                logs,
            )
        )
        assert r2["status"] == "ok"
        ctx = live._build_context_text(snap, None)
        assert "LFLJ" in ctx and "109.30" in ctx

        # 3. Clear all notes -> file emptied AND Live session reset scheduled to prevent stale memory mixing
        r3, end3 = asyncio.run(
            live._handle_tool_call({"id": "c_clear", "name": "clear_notes", "args": {}}, snap, None, logs)
        )
        assert r3["status"] == "ok" and r3["removed_lines"] == 2 and end3 is False
        assert pad.is_empty()
        assert live._pending_reset is True
        ctx_after = live._build_context_text(snap, None)
        assert "LFLJ" not in ctx_after and "現在メモはありません" in ctx_after
    finally:
        live.close()
        monitor.stop()


SAMPLE_OURAIRPORTS_RUNWAYS_CSV = """id,airport_ref,airport_ident,length_ft,width_ft,surface,lighted,closed,le_ident,le_latitude_deg,le_longitude_deg,le_elevation_ft,le_heading_degT,le_displaced_threshold_ft,he_ident,he_latitude_deg,he_longitude_deg,he_elevation_ft,he_heading_degT,he_displaced_threshold_ft
101,1,NVVV,8530,148,ASP,1,0,11,-17.6927,168.3070,51,117.9,,29,-17.7037,168.3280,70,297.9,
102,2,LFLJ,1762,131,ASP,0,0,04,,,6583,42,,22,45.39922,6.63729,6371,222,
"""


def test_vkb_ptt_default_and_runway_resolution(tmp_path: Path) -> None:
    from jaime.airports import RunwayDatabase
    from jaime.approach import classify_papi_angle, PapiStatus, resolve_runway_target
    from jaime.ptt import DEFAULT_BUTTON, DEFAULT_PID, DEFAULT_VID

    assert DEFAULT_VID == 0x231D
    assert DEFAULT_PID == 0x0200
    assert DEFAULT_BUTTON == 5

    apt_csv = tmp_path / "airports.csv"
    apt_csv.write_text(
        SAMPLE_OURAIRPORTS_CSV
        + '4,NVVV,medium_airport,"Bauerfield International Airport",-17.6993,168.3200,70,OC,VU,VU-SEE,"Port Vila",yes,NVVV,VLI,NVVV,\n',
        encoding="utf-8",
    )
    rwy_csv = tmp_path / "runways.csv"
    rwy_csv.write_text(SAMPLE_OURAIRPORTS_RUNWAYS_CSV, encoding="utf-8")

    apt_db = AirportDatabase(cache_path=apt_csv, allow_network=False)
    rwy_db = RunwayDatabase(cache_path=rwy_csv, allow_network=False)

    # Complete major/medium airport runway (NVVV RWY 11) via airport name search
    target, err = resolve_runway_target("Port Vila", "11", airport_db=apt_db, runway_db=rwy_db)
    assert err is None and target is not None
    assert target.airport_icao == "NVVV"
    assert target.runway_ident == "11"
    assert target.is_complete is True
    assert abs(target.elevation_ft - 51.0) < 0.01
    assert abs(target.threshold_lat_deg - (-17.6927)) < 0.0001
    assert abs(target.heading_true_deg - 117.9) < 0.1

    # Incomplete minor airfield (LFLJ RWY 04 has empty threshold lat/lon -> estimated mode!)
    minor, err_m = resolve_runway_target("LFLJ", "4", airport_db=apt_db, runway_db=rwy_db)
    assert err_m is None and minor is not None
    assert minor.airport_icao == "LFLJ"
    assert minor.runway_ident == "04"
    assert minor.is_complete is False
    assert minor.incomplete_reason is not None

    # 5-level virtual PAPI classification around 3.0 deg
    assert classify_papi_angle(3.70) == PapiStatus.HIGH
    assert classify_papi_angle(3.30) == PapiStatus.SLIGHTLY_HIGH
    assert classify_papi_angle(3.00) == PapiStatus.OK
    assert classify_papi_angle(2.65) == PapiStatus.SLIGHTLY_LOW
    assert classify_papi_angle(2.20) == PapiStatus.LOW
    # Hysteresis keeps OK when hovering just at 3.19 deg
    assert classify_papi_angle(3.19, prev=PapiStatus.OK) == PapiStatus.OK
    assert classify_papi_angle(3.25, prev=PapiStatus.OK) == PapiStatus.SLIGHTLY_HIGH


def test_approach_assistant_papi_height_gear_touchdown_and_live_stop(tmp_path: Path) -> None:
    import math
    import wave

    from jaime.airports import RunwayDatabase
    from jaime.approach import ApproachAssistant, offset_latlon_ft

    apt_csv = tmp_path / "airports.csv"
    apt_csv.write_text(
        SAMPLE_OURAIRPORTS_CSV
        + '4,NVVV,medium_airport,"Bauerfield International Airport",-17.6993,168.3200,70,OC,VU,VU-SEE,"Port Vila",yes,NVVV,VLI,NVVV,\n',
        encoding="utf-8",
    )
    rwy_csv = tmp_path / "runways.csv"
    rwy_csv.write_text(SAMPLE_OURAIRPORTS_RUNWAYS_CSV, encoding="utf-8")

    # Create a tiny valid WAV file to verify preloading & playback dispatch
    voices_dir = tmp_path / "voices"
    voices_dir.mkdir()
    wav_path = voices_dir / "papi_ok.wav"
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"\x00\x00" * 160)

    apt_db = AirportDatabase(cache_path=apt_csv, allow_network=False)
    rwy_db = RunwayDatabase(cache_path=rwy_csv, allow_network=False)
    monitor = TelemetryMonitor(poll_interval_s=5.0, use_mock=True)
    monitor.start()

    played_clips: list[int] = []
    assistant = ApproachAssistant(
        monitor=monitor,
        airport_db=apt_db,
        runway_db=rwy_db,
        voices_dir=voices_dir,
        audio_player=lambda samples, sr: played_clips.append(len(samples)),
    )
    ap = AutopilotController(monitor=monitor, verify_delay_s=0.0)
    live = GeminiLiveBrain(
        api_key="dummy",
        autopilot=ap,
        idle_timeout_s=10.0,
        airport_db=apt_db,
        approach_assistant=assistant,
    )
    try:
        # 1. Start on minor airfield via Live tool -> emits minor_airport warning, then stops via Live tool
        logs: list[str] = []
        r_start, _ = asyncio.run(
            live._handle_tool_call(
                {"id": "a1", "name": "start_approach_assist", "args": {"airport_icao": "LFLJ", "runway": "04"}},
                _sample_snapshot(lat=45.35, lon=6.60, alt=8000.0, on_ground=False),
                None,
                logs,
            )
        )
        assert r_start["status"] == "started"
        assert r_start["is_complete"] is False
        assert assistant.active is True

        r_stop, _ = asyncio.run(
            live._handle_tool_call(
                {"id": "a2", "name": "stop_approach_assist", "args": {}},
                _sample_snapshot(lat=45.35, lon=6.60, alt=8000.0, on_ground=False),
                None,
                logs,
            )
        )
        assert r_stop["status"] == "stopped" and r_stop["was_active"] is True
        assert assistant.active is False

        # 2. Full final approach simulation on NVVV RWY 11 (elevation 51ft, heading 117.9 degT)
        # Place aircraft near NVVV (outside the 8NM PAPI cone first so e0 tests startup PAPI inside cone)
        nvvv_far_approach = _sample_snapshot(lat=-17.55, lon=168.10, alt=2500.0, hdg=118.0, on_ground=False)
        target, err = assistant.start("NVVV", "11", snapshot=nvvv_far_approach)
        assert err is None and target is not None and target.is_complete is True

        def _snap_on_final(
            dist_before_aim_ft: float,
            height_above_rwy_ft: float,
            *,
            wheel_agl_ft: float | None = None,
            gear_pct: float = 0.0,
            on_ground: bool = False,
            ts: float = 1000.0,
        ) -> TelemetrySnapshot:
            lat, lon = offset_latlon_ft(
                target.aiming_lat_deg,
                target.aiming_lon_deg,
                (target.heading_true_deg + 180.0) % 360.0,
                dist_before_aim_ft,
            )
            w_agl = wheel_agl_ft if wheel_agl_ft is not None else max(0.0, height_above_rwy_ft - 6.0)
            return TelemetrySnapshot(
                timestamp=ts,
                connected=True,
                title="Pilatus PC-12 NGX",
                lat_deg=lat,
                lon_deg=lon,
                alt_msl_ft=target.elevation_ft + height_above_rwy_ft,
                alt_agl_ft=w_agl + 6.0,
                alt_agl_minus_cg_ft=w_agl,
                ias_kt=95.0,
                gs_kt=95.0,
                vs_fpm=-500.0,
                hdg_mag_deg=106.0,
                pitch_deg=0.0,
                bank_deg=0.0,
                on_ground=on_ground,
                ap_master=False,
                fd_active=False,
                ap_hdg_lock=False,
                ap_hdg_bug_deg=0.0,
                ap_alt_lock=False,
                ap_alt_bug_ft=0.0,
                ap_vs_lock=False,
                ap_vs_bug_fpm=0.0,
                ap_nav_lock=False,
                flaps_pct=100.0,
                gear_down=gear_pct >= 95.0,
                gear_extended_pct=gear_pct,
            )

        # Startup on 3.0 deg glide path at ~12,000 ft (~2 NM) -> height ~629 ft -> emits papi_ok once
        e0 = assistant.on_snapshot(_snap_on_final(12000.0, 12000.0 * math.tan(math.radians(3.0)), gear_pct=0.0, ts=100.0))
        assert e0 == ["papi_ok"]
        # Give voice worker thread a moment to play the preloaded papi_ok.wav before high-priority calls arrive
        deadline = time.monotonic() + 1.0
        while not played_clips and time.monotonic() < deadline:
            time.sleep(0.02)
        assert len(played_clips) >= 1

        # Same PAPI state -> no duplicate PAPI spam
        e1 = assistant.on_snapshot(_snap_on_final(11500.0, 11500.0 * math.tan(math.radians(3.0)), gear_pct=0.0, ts=101.0))
        assert e1 == []

        # Drift high (3.7 deg) -> emits papi_high immediately
        e2 = assistant.on_snapshot(_snap_on_final(10500.0, 10500.0 * math.tan(math.radians(3.7)), gear_pct=0.0, ts=102.0))
        assert e2 == ["papi_high"]

        # Descend through 500ft with gear UP -> gear_warning!
        e3 = assistant.on_snapshot(_snap_on_final(9200.0, 495.0, gear_pct=0.0, ts=103.0))
        assert "gear_warning" in e3

        # Lower gear and descend cleanly through 400 -> 300 -> 200 -> 100 -> 50 -> 10 -> 5
        e_400 = assistant.on_snapshot(_snap_on_final(7500.0, 404.0, gear_pct=100.0, ts=104.0))
        assert "alt_400" in e_400
        e_300 = assistant.on_snapshot(_snap_on_final(5700.0, 303.0, gear_pct=100.0, ts=105.0))
        assert "alt_300" in e_300
        e_200 = assistant.on_snapshot(_snap_on_final(3800.0, 203.0, gear_pct=100.0, ts=106.0))
        assert "alt_200" in e_200
        e_100 = assistant.on_snapshot(_snap_on_final(1900.0, 104.0, wheel_agl_ft=98.0, gear_pct=100.0, ts=107.0))
        assert e_100 == ["alt_100"]  # Below 100ft: PAPI suppressed
        e_50 = assistant.on_snapshot(_snap_on_final(950.0, 54.0, wheel_agl_ft=48.0, gear_pct=100.0, ts=108.0))
        assert e_50 == ["alt_50"]
        e_10 = assistant.on_snapshot(_snap_on_final(200.0, 15.0, wheel_agl_ft=9.0, gear_pct=100.0, ts=109.0))
        assert e_10 == ["alt_10"]
        e_5 = assistant.on_snapshot(_snap_on_final(100.0, 10.0, wheel_agl_ft=4.5, gear_pct=100.0, ts=110.0))
        assert e_5 == ["alt_5"]

        # Touchdown -> brief bounce (<1.2s) does not stop, sustained >= 1.2s stops automatically
        assistant.on_snapshot(_snap_on_final(0.0, 6.0, wheel_agl_ft=0.0, gear_pct=100.0, on_ground=True, ts=111.0))
        assert assistant.active is True
        assistant.on_snapshot(_snap_on_final(0.0, 6.0, wheel_agl_ft=0.0, gear_pct=100.0, on_ground=True, ts=112.5))
        assert assistant.active is False

        # 3. Stale far-away airport guard (> 100 NM across Date Line: Hawaii -> Vanuatu NVVV rejected!)
        hawaii_snap = _sample_snapshot(lat=19.74, lon=-156.05, alt=1500.0, hdg=176.0, on_ground=False)
        far_target, far_err = assistant.start("NVVV", "11", snapshot=hawaii_snap)
        assert far_target is None and far_err is not None and "離れています" in far_err
    finally:
        assistant.close()
        live.close()
        monitor.stop()


def test_pc12_gear_ratio_saba_heading_and_wide_base_startup_papi(tmp_path: Path) -> None:
    from jaime.airports import RunwayDatabase
    from jaime.approach import ApproachAssistant, _runway_number_deg, resolve_runway_target

    # Regression: 2-digit runway numbers must never match single first digit
    from jaime.approach import VOICE_FILE_SPECS

    assert "retry" in VOICE_FILE_SPECS
    assert _runway_number_deg("30") == 300.0
    assert _runway_number_deg("11") == 110.0
    assert _runway_number_deg("04L") == 40.0

    # Regression: MSFS 2024 PC-12 returns GEAR TOTAL PCT EXTENDED in 0.0..1.0 ratio
    snap_gear_down = TelemetrySnapshot.from_simdata(
        {"TITLE": "PC-12 NGX VIP", "GEAR HANDLE POSITION": 1, "GEAR TOTAL PCT EXTENDED": 1.0}
    )
    snap_gear_up = TelemetrySnapshot.from_simdata(
        {"TITLE": "PC-12 NGX VIP", "GEAR HANDLE POSITION": 0, "GEAR TOTAL PCT EXTENDED": 0.0}
    )
    assert snap_gear_down.gear_down_and_locked is True
    assert snap_gear_up.gear_down_and_locked is False

    # Regression: TNCS (Saba) has both end coords but blank heading_degT -> compute ~292.6 degT
    apt_csv = tmp_path / "airports.csv"
    apt_csv.write_text(
        SAMPLE_OURAIRPORTS_CSV
        + '5,TNCS,small_airport,"Juancho E. Yrausquin Airport",17.64533,-63.220514,60,NA,BQ,BQ-SA,"Zion\'s Hill",yes,TNCS,SAB,TNCS,\n',
        encoding="utf-8",
    )
    rwy_csv = tmp_path / "runways.csv"
    rwy_csv.write_text(
        "id,airport_ref,airport_ident,length_ft,width_ft,surface,lighted,closed,le_ident,le_latitude_deg,le_longitude_deg,le_elevation_ft,le_heading_degT,le_displaced_threshold_ft,he_ident,he_latitude_deg,he_longitude_deg,he_elevation_ft,he_heading_degT,he_displaced_threshold_ft\n"
        "201,5,TNCS,1312,59,CON,0,0,12,17.646076,-63.222306,,,170,30,17.644697,-63.218814,,,150\n",
        encoding="utf-8",
    )
    apt_db = AirportDatabase(cache_path=apt_csv, allow_network=False)
    rwy_db = RunwayDatabase(cache_path=rwy_csv, allow_network=False)
    tncs, err = resolve_runway_target("TNCS", "30", airport_db=apt_db, runway_db=rwy_db)
    assert err is None and tncs is not None
    assert 290.0 <= tncs.heading_true_deg <= 295.0

    # Regression: PAPI starts immediately from wide base leg (e.g. 2.2 NM south-east, high at 1500 ft)
    monitor = TelemetryMonitor(poll_interval_s=5.0, use_mock=True)
    monitor.start()
    assistant = ApproachAssistant(
        monitor=monitor,
        airport_db=apt_db,
        runway_db=rwy_db,
        voices_dir=tmp_path / "no_voices",
    )
    try:
        base_snap = TelemetrySnapshot.from_simdata(
            {
                "TITLE": "PC-12 NGX VIP",
                "PLANE LATITUDE": 17.610,
                "PLANE LONGITUDE": -63.210,
                "PLANE ALTITUDE": 1500.0,
                "PLANE ALT ABOVE GROUND": 1500.0,
                "PLANE ALT ABOVE GROUND MINUS CG": 1495.0,
                "GEAR HANDLE POSITION": 1,
                "GEAR TOTAL PCT EXTENDED": 1.0,
                "SIM ON GROUND": 0,
            }
        )
        t, e = assistant.start("TNCS", "30", snapshot=base_snap)
        assert e is None and t is not None
        assert assistant._last_papi is not None and assistant._last_papi.value == "papi_high"

        # Descending across 500ft with gear down (1.0) must NOT emit gear_warning
        desc_snap = TelemetrySnapshot.from_simdata(
            {
                "TITLE": "PC-12 NGX VIP",
                "PLANE LATITUDE": 17.638,
                "PLANE LONGITUDE": -63.200,
                "PLANE ALTITUDE": 520.0,
                "PLANE ALT ABOVE GROUND": 520.0,
                "PLANE ALT ABOVE GROUND MINUS CG": 515.0,
                "GEAR HANDLE POSITION": 1,
                "GEAR TOTAL PCT EXTENDED": 1.0,
                "SIM ON GROUND": 0,
            }
        )
        ev = assistant.on_snapshot(desc_snap)
        assert "gear_warning" not in ev
    finally:
        assistant.close()
        monitor.stop()


def test_36_sector_clock_direction_and_airport_locator(tmp_path: Path) -> None:
    from jaime.telemetry import format_clock_direction_ja, relative_bearing_to_target_deg

    # Verify exact 36-sector mapping around the full 360-degree clock face
    assert format_clock_direction_ja(0.0) == ("12時", 0)
    assert format_clock_direction_ja(10.0) == ("12時より少し右", 1)
    assert format_clock_direction_ja(20.0) == ("1時より少し左", 2)
    assert format_clock_direction_ja(30.0) == ("1時", 3)
    assert format_clock_direction_ja(80.0) == ("3時より少し左", 8)
    assert format_clock_direction_ja(90.0) == ("3時", 9)
    assert format_clock_direction_ja(100.0) == ("3時より少し右", 10)  # 36分の10方位
    assert format_clock_direction_ja(180.0) == ("6時", 18)
    assert format_clock_direction_ja(270.0) == ("9時", 27)
    assert format_clock_direction_ja(350.0) == ("12時より少し左", 35)
    assert format_clock_direction_ja(356.0) == ("12時", 0)

    # Aircraft flying due East (090 degT), target roughly SSW (190 degT) -> relative 100 deg -> 3時より少し右
    apt_csv = tmp_path / "airports.csv"
    apt_csv.write_text(
        SAMPLE_OURAIRPORTS_CSV
        + '6,SBRJ,medium_airport,"Santos Dumont Airport",-22.9105,-43.1631,11,SA,BR,BR-RJ,"Rio de Janeiro",yes,SBRJ,SDU,SBRJ,\n',
        encoding="utf-8",
    )
    apt_db = AirportDatabase(cache_path=apt_csv, allow_network=False)

    # Position ~5 NM NNE of SBRJ (so SBRJ is at true bearing ~190 deg from aircraft); aircraft heading 090 degT
    snap = TelemetrySnapshot.from_simdata(
        {
            "TITLE": "PC-12 NGX VIP",
            "PLANE LATITUDE": -22.8285,
            "PLANE LONGITUDE": -43.1475,
            "PLANE HEADING DEGREES TRUE": 90.0,
            "PLANE HEADING DEGREES MAGNETIC": 113.0,
            "PLANE ALTITUDE": 3500.0,
            "SIM ON GROUND": 0,
        }
    )
    rel = relative_bearing_to_target_deg(snap, -22.9105, -43.1631)
    clock_ja, sec36 = format_clock_direction_ja(rel)
    assert clock_ja == "3時より少し右" and sec36 == 10

    # Live locate_target (explicit ICAO and auto-nearest when omitted)
    monitor = TelemetryMonitor(poll_interval_s=5.0, use_mock=True)
    monitor.start()
    ap = AutopilotController(monitor=monitor, verify_delay_s=0.0)
    live = GeminiLiveBrain(api_key="dummy", autopilot=ap, idle_timeout_s=10.0, airport_db=apt_db)
    try:
        logs: list[str] = []
        resp_live, _ = asyncio.run(
            live._handle_tool_call(
                {"id": "clk1", "name": "locate_target", "args": {"target": "SBRJ"}},
                snap,
                None,
                logs,
            )
        )
        assert resp_live["status"] == "ok"
        assert resp_live["clock_direction_ja"] == "3時より少し右"
        assert resp_live["clock_sector_36"] == 10
        assert 4.0 <= resp_live["distance_nm"] <= 6.0

        # Empty target auto-locates nearest airport (SBRJ)
        resp_near, _ = asyncio.run(
            live._handle_tool_call(
                {"id": "clk2", "name": "locate_target", "args": {}},
                snap,
                None,
                logs,
            )
        )
        assert resp_near["status"] == "ok"
        assert resp_near["icao_code"] == "SBRJ"
        assert resp_near["clock_direction_ja"] == "3時より少し右"

        # Waypoint support: Live GPS next waypoint + named .PLN waypoint (ALAIN)
        pln_file = tmp_path / "wp.PLN"
        pln_file.write_text(SAMPLE_MSFS2024_PLN, encoding="utf-8")
        plan = parse_pln_file(pln_file)
        wp_snap = TelemetrySnapshot.from_simdata(
            {
                "TITLE": "PC-12 NGX VIP",
                "PLANE LATITUDE": 24.20,
                "PLANE LONGITUDE": 55.6667,
                "PLANE HEADING DEGREES TRUE": 0.0,
                "PLANE HEADING DEGREES MAGNETIC": 2.0,
                "GPS IS ACTIVE FLIGHT PLAN": 1,
                "GPS WP NEXT ID": "ALAIN",
                "GPS WP NEXT LAT": 24.30,
                "GPS WP NEXT LON": 55.6667,
                "GPS WP DISTANCE": 11112.0,
            }
        )
        assert "12時" in wp_snap.to_glass_cockpit_text()
        resp_wp_next, _ = asyncio.run(
            live._handle_tool_call(
                {"id": "clk3", "name": "locate_target", "args": {"target": "next"}},
                wp_snap,
                plan,
                logs,
            )
        )
        assert resp_wp_next["status"] == "ok"
        assert resp_wp_next["icao_code"] == "ALAIN"
        assert resp_wp_next["clock_direction_ja"] == "12時"

        resp_wp_named, _ = asyncio.run(
            live._handle_tool_call(
                {"id": "clk4", "name": "locate_target", "args": {"target": "ALAIN"}},
                wp_snap,
                plan,
                logs,
            )
        )
        assert resp_wp_named["status"] == "ok"
        assert resp_wp_named["icao_code"] == "ALAIN"
        assert resp_wp_named["clock_direction_ja"] == "12時"
    finally:
        live.close()
        monitor.stop()


def test_flight_guard_career_mode_warnings_cooldown_and_toggle(tmp_path: Path) -> None:
    from jaime.approach import ApproachVoicePlayer
    from jaime.flight_guard import FlightGuard

    monitor = TelemetryMonitor(poll_interval_s=5.0, use_mock=True)
    monitor.start()
    voice = ApproachVoicePlayer(voices_dir=tmp_path / "empty")
    guard = FlightGuard(monitor=monitor, voice=voice, enabled=True, cooldown_s=15.0)
    ap = AutopilotController(monitor=monitor, verify_delay_s=0.0)
    live = GeminiLiveBrain(api_key="dummy", autopilot=ap, idle_timeout_s=10.0, flight_guard=guard)

    def _air_snap(
        *,
        alt: float = 8000.0,
        ias: float = 180.0,
        barber: float = 236.0,
        flaps: float = 0.0,
        bank: float = 0.0,
        overspeed: bool = False,
        ldg_light: bool = True,
        on_ground: bool = False,
        ts: float = 100.0,
    ) -> TelemetrySnapshot:
        return TelemetrySnapshot.from_simdata(
            {
                "TITLE": "PC-12 NGX VIP",
                "PLANE ALTITUDE": alt,
                "AIRSPEED INDICATED": ias,
                "AIRSPEED BARBER POLE": barber,
                "FLAPS HANDLE PERCENT": flaps,
                "PLANE BANK DEGREES": bank,
                "OVERSPEED WARNING": 1 if overspeed else 0,
                "LIGHT LANDING": 1 if ldg_light else 0,
                "SIM ON GROUND": 1 if on_ground else 0,
            },
            ts=ts,
        )

    try:
        # 1. On ground -> no airborne warnings
        assert guard.on_snapshot(_air_snap(ias=25.0, on_ground=True, ts=100.0)) == []

        # 2. Below 10,000ft approaching 250kt (242kt on HJet with 270kt barber pole) -> warn_speed_250
        assert guard.on_snapshot(_air_snap(alt=8500.0, ias=242.0, barber=270.0, ts=101.0)) == ["warn_speed_250"]
        # Cooldown prevents immediate repeat
        assert guard.on_snapshot(_air_snap(alt=8500.0, ias=243.0, barber=270.0, ts=105.0)) == []

        # 3. Altitude-dependent Vmo barber pole caution on PC-12 at FL200 (barber pole drops to 215kt)
        assert guard.on_snapshot(_air_snap(alt=20000.0, ias=208.0, barber=215.0, ts=110.0)) == ["warn_vmo"]
        # Hard overspeed at 214kt (within 2kt of barber pole) -> warn_overspeed
        assert guard.on_snapshot(_air_snap(alt=20000.0, ias=214.0, barber=215.0, ts=112.0)) == ["warn_overspeed"]

        # 4. Flaps speed pre-warning (Flaps 15 = 35% at 161kt -> warn_flaps_speed)
        assert guard.on_snapshot(_air_snap(alt=4000.0, ias=161.0, barber=236.0, flaps=35.0, ts=120.0)) == [
            "warn_flaps_speed"
        ]

        # 5. Excessive bank angle (> 35 deg): momentary bump ignored, sustained >= 1.5s warns
        assert guard.on_snapshot(_air_snap(alt=5000.0, ias=150.0, bank=38.0, ts=130.0)) == []
        assert guard.on_snapshot(_air_snap(alt=5000.0, ias=150.0, bank=38.0, ts=132.0)) == ["warn_bank"]

        # 6. Stall warning is intentionally omitted (never emitted even at low IAS)
        assert guard.on_snapshot(_air_snap(alt=5000.0, ias=72.0, ts=140.0)) == []

        # 7. Descending through 10,000ft with landing lights OFF -> warn_landing_lights
        assert guard.on_snapshot(_air_snap(alt=10400.0, ias=200.0, ldg_light=False, ts=150.0)) == []
        assert guard.on_snapshot(_air_snap(alt=9900.0, ias=200.0, ldg_light=False, ts=152.0)) == [
            "warn_landing_lights"
        ]

        # 8. Voice toggle via Live tool pauses monitoring cleanly
        logs: list[str] = []
        resp_off, _ = asyncio.run(
            live._handle_tool_call({"id": "fg1", "name": "set_flight_guard", "args": {"enabled": False}}, None, None, logs)
        )
        assert resp_off["status"] == "ok" and resp_off["enabled"] is False
        assert guard.on_snapshot(_air_snap(alt=20000.0, ias=214.0, barber=215.0, ts=180.0)) == []
    finally:
        guard.stop()
        voice.stop()
        live.close()
        monitor.stop()


def test_moza_rotary_mode_switch_profiles_and_approach_suppression(tmp_path: Path) -> None:
    from jaime.airports import RunwayDatabase
    from jaime.approach import ApproachAssistant, ApproachVoicePlayer
    from jaime.flight_guard import AircraftGuardProfile, FlightGuard, profile_for_mode_button
    from jaime.ptt import DEFAULT_MODE_BUTTONS, select_rotary_button

    assert DEFAULT_MODE_BUTTONS == (17, 18, 19, 20, 21)
    assert profile_for_mode_button(17) == AircraftGuardProfile.OFF
    assert profile_for_mode_button(18) == AircraftGuardProfile.UNKNOWN
    assert profile_for_mode_button(19) == AircraftGuardProfile.PC12
    assert profile_for_mode_button(20) == AircraftGuardProfile.C172_NEOFLY
    assert profile_for_mode_button(21) == AircraftGuardProfile.UNKNOWN
    assert profile_for_mode_button(None) == AircraftGuardProfile.UNKNOWN

    assert select_rotary_button({19, 22, 26}, DEFAULT_MODE_BUTTONS) == 19
    assert select_rotary_button({22, 26}, DEFAULT_MODE_BUTTONS) is None
    assert select_rotary_button({18, 19}, DEFAULT_MODE_BUTTONS) is None

    apt_csv = tmp_path / "airports.csv"
    apt_csv.write_text(SAMPLE_OURAIRPORTS_CSV, encoding="utf-8")
    rwy_csv = tmp_path / "runways.csv"
    rwy_csv.write_text(SAMPLE_OURAIRPORTS_RUNWAYS_CSV, encoding="utf-8")

    monitor = TelemetryMonitor(poll_interval_s=5.0, use_mock=True)
    monitor.start()
    voice = ApproachVoicePlayer(voices_dir=tmp_path / "empty")
    guard = FlightGuard(monitor=monitor, voice=voice, enabled=True, profile=AircraftGuardProfile.UNKNOWN, cooldown_s=5.0)
    assistant = ApproachAssistant(
        monitor=monitor,
        airport_db=AirportDatabase(cache_path=apt_csv, allow_network=False),
        runway_db=RunwayDatabase(cache_path=rwy_csv, allow_network=False),
        voices_dir=tmp_path / "empty",
        is_suppressed=lambda: guard.profile == AircraftGuardProfile.OFF,
    )

    def _air_snap(
        *,
        alt: float = 8000.0,
        ias: float = 180.0,
        barber: float = 236.0,
        flaps: float = 0.0,
        bank: float = 0.0,
        ldg_light: bool = True,
        ts: float = 100.0,
    ) -> TelemetrySnapshot:
        return TelemetrySnapshot.from_simdata(
            {
                "TITLE": "Generic Aircraft",
                "PLANE ALTITUDE": alt,
                "AIRSPEED INDICATED": ias,
                "AIRSPEED BARBER POLE": barber,
                "FLAPS HANDLE PERCENT": flaps,
                "PLANE BANK DEGREES": bank,
                "LIGHT LANDING": 1 if ldg_light else 0,
                "SIM ON GROUND": 0,
            },
            ts=ts,
        )

    try:
        # 1. Button 18 (UNKNOWN): PC-12 flap limit MUST NOT fire, while common alarms + landing lights warning DO fire
        assert guard.on_snapshot(_air_snap(alt=4000.0, ias=165.0, barber=250.0, flaps=35.0, ts=10.0)) == []
        assert guard.on_snapshot(_air_snap(alt=8500.0, ias=242.0, barber=280.0, ts=20.0)) == ["warn_speed_250"]
        assert guard.on_snapshot(_air_snap(alt=20000.0, ias=220.0, barber=225.0, ts=30.0)) == ["warn_vmo"]
        assert guard.on_snapshot(_air_snap(alt=10500.0, ias=200.0, ldg_light=False, ts=40.0)) == []
        assert guard.on_snapshot(_air_snap(alt=9900.0, ias=200.0, ldg_light=False, ts=42.0)) == ["warn_landing_lights"]
        assert guard.on_snapshot(_air_snap(alt=5000.0, ias=150.0, bank=38.0, ts=50.0)) == []
        assert guard.on_snapshot(_air_snap(alt=5000.0, ias=150.0, bank=38.0, ts=52.0)) == ["warn_bank"]

        # 2. Button 19 (PC12): PC-12 flap speed limit fires again
        guard.set_profile(AircraftGuardProfile.PC12, button=19)
        assert guard.on_snapshot(_air_snap(alt=4000.0, ias=165.0, barber=250.0, flaps=35.0, ts=60.0)) == [
            "warn_flaps_speed"
        ]

        # 3. Button 17 (OFF): silences ALL telemetry warnings AND blocks ApproachAssistant.start()
        guard.set_profile(AircraftGuardProfile.OFF, button=17)
        assert guard.on_snapshot(_air_snap(alt=8500.0, ias=260.0, barber=250.0, flaps=100.0, ts=70.0)) == []
        target, err = assistant.start("LFLJ", "04")
        assert target is None and err is not None and "17" in err
    finally:
        assistant.close()
        guard.stop()
        voice.stop()
        monitor.stop()


def test_c172_neofly_online_mode_20_rules_and_context(tmp_path: Path) -> None:
    from jaime.approach import C172_GEAR_HEIGHT_FT, ApproachAssistant, ApproachVoicePlayer, VOICE_FILE_SPECS
    from jaime.airports import RunwayDatabase
    from jaime.flight_guard import (
        AircraftGuardProfile,
        FlightGuard,
        has_retractable_gear_for_profile,
        profile_for_mode_button,
    )

    for key in (
        "warn_taxi_speed",
        "warn_taxi_landing_light",
        "warn_beacon_off",
        "warn_g_force",
        "warn_landing_lights_approach",
        "warn_hard_landing",
    ):
        assert key in VOICE_FILE_SPECS

    assert profile_for_mode_button(20) == AircraftGuardProfile.C172_NEOFLY
    assert has_retractable_gear_for_profile(AircraftGuardProfile.C172_NEOFLY) is False

    monitor = TelemetryMonitor(poll_interval_s=5.0, use_mock=True)
    monitor.start()
    voice = ApproachVoicePlayer(voices_dir=tmp_path / "empty")
    guard = FlightGuard(monitor=monitor, voice=voice, enabled=True, profile=AircraftGuardProfile.C172_NEOFLY, cooldown_s=15.0)
    ap = AutopilotController(monitor=monitor, verify_delay_s=0.0)
    live = GeminiLiveBrain(api_key="dummy", autopilot=ap, idle_timeout_s=10.0, flight_guard=guard)
    apt_csv = tmp_path / "airports.csv"
    apt_csv.write_text(SAMPLE_OURAIRPORTS_CSV, encoding="utf-8")
    rwy_csv = tmp_path / "runways.csv"
    rwy_csv.write_text(SAMPLE_OURAIRPORTS_RUNWAYS_CSV, encoding="utf-8")
    assistant = ApproachAssistant(
        monitor=monitor,
        airport_db=AirportDatabase(cache_path=apt_csv, allow_network=False),
        runway_db=RunwayDatabase(cache_path=rwy_csv, allow_network=False),
        voices_dir=tmp_path / "empty",
        gear_height_ft=C172_GEAR_HEIGHT_FT,
        has_retractable_gear=False,
    )

    def _c172_snap(
        *,
        on_ground: bool = False,
        ias: float = 100.0,
        gs: float = 100.0,
        vs: float = 0.0,
        alt_msl: float = 3000.0,
        alt_agl: float = 2000.0,
        barber: float = 0.0,
        flaps: float = 0.0,
        bank: float = 0.0,
        g_force: float = 1.0,
        eng_comb: bool = True,
        park_brk: bool = False,
        ldg_light: bool = False,
        beacon: bool = True,
        strobe: bool = False,
        gear_pct: float = 0.0,
        ts: float = 100.0,
    ) -> TelemetrySnapshot:
        return TelemetrySnapshot.from_simdata(
            {
                "TITLE": "Cessna Skyhawk G1000",
                "SIM ON GROUND": 1 if on_ground else 0,
                "AIRSPEED INDICATED": ias,
                "GROUND VELOCITY": gs,
                "VERTICAL SPEED": vs,
                "PLANE ALTITUDE": alt_msl,
                "PLANE ALT ABOVE GROUND": alt_agl,
                "AIRSPEED BARBER POLE": barber,
                "FLAPS HANDLE PERCENT": flaps,
                "PLANE BANK DEGREES": bank,
                "G FORCE": g_force,
                "GENERAL ENG COMBUSTION:1": 1 if eng_comb else 0,
                "BRAKE PARKING POSITION": 1 if park_brk else 0,
                "LIGHT LANDING": 1 if ldg_light else 0,
                "LIGHT BEACON": 1 if beacon else 0,
                "LIGHT STROBE": 1 if strobe else 0,
                "GEAR TOTAL PCT EXTENDED": gear_pct,
            },
            ts=ts,
        )

    try:
        # Context mentions C172 G1000 / NeoFly Online and AP tools are allowed (GFC 700 AP)
        ctx = live._build_context_text(_c172_snap(), None)
        assert "C172 G1000 / NeoFly Online" in ctx and "AP搭載" in ctx
        assert assistant.gear_height_ft == C172_GEAR_HEIGHT_FT
        ap_logs: list[str] = []
        ap_resp, _ = asyncio.run(
            live._handle_tool_call(
                {"id": "ap_hdg", "name": "set_autopilot_actions", "args": {"heading_deg": 180, "heading_mode": True}},
                _c172_snap(),
                None,
                ap_logs,
            )
        )
        assert ap_resp["status"] == "executed_ok"

        # Fixed-gear C172 must NOT emit gear_warning even if gear SimVar reports 0
        target, err = assistant.start("LFLJ", "04", snapshot=_c172_snap(alt_msl=7200.0, alt_agl=600.0, gear_pct=0.0))
        assert err is None and target is not None
        assert "gear_warning" not in assistant.on_snapshot(
            _c172_snap(alt_msl=7000.0, alt_agl=400.0, gear_pct=0.0, ts=101.0)
        )
        assistant.stop("test")

        # 1. Engine start without beacon or strobe -> warn_beacon_off
        assert guard.on_snapshot(_c172_snap(on_ground=True, gs=0.0, eng_comb=False, park_brk=True, beacon=False, strobe=False, ts=1.0)) == []
        assert guard.on_snapshot(_c172_snap(on_ground=True, gs=0.0, eng_comb=True, park_brk=True, beacon=False, strobe=False, ts=2.0)) == ["warn_beacon_off"]

        # 2. Daytime small-single landing light warnings are optional in NeoFly Online (no false alarms)
        assert guard.on_snapshot(_c172_snap(on_ground=True, gs=10.0, ldg_light=True, ts=10.0)) == []
        assert guard.on_snapshot(_c172_snap(on_ground=True, gs=10.0, ldg_light=True, ts=14.0)) == []

        # 3. Taxi speed real limit: below 74 km/h (~40 kt) -> warn at 35 kt (26 kt OK, 36 kt warns)
        assert guard.on_snapshot(_c172_snap(on_ground=True, gs=26.0, ldg_light=False, ts=18.0)) == []
        assert guard.on_snapshot(_c172_snap(on_ground=True, gs=36.0, ldg_light=False, ts=20.0)) == ["warn_taxi_speed"]
        # Takeoff roll with landing lights ON >= 35 kt must NOT warn taxi speed
        assert guard.on_snapshot(_c172_snap(on_ground=True, gs=45.0, ldg_light=True, ts=30.0)) == []

        # 4. C172 airborne: flaps 10 (105 kt warn) & flaps 20-30 (80 kt warn); Vne 156 warn / 162 overspeed
        assert guard.on_snapshot(_c172_snap(ias=106.0, flaps=33.0, ts=40.0)) == ["warn_flaps_speed"]
        assert guard.on_snapshot(_c172_snap(ias=82.0, flaps=66.0, ts=60.0)) == ["warn_flaps_speed"]
        assert guard.on_snapshot(_c172_snap(ias=157.0, flaps=0.0, ts=70.0)) == ["warn_vmo"]
        assert guard.on_snapshot(_c172_snap(ias=163.0, flaps=0.0, ts=72.0)) == ["warn_overspeed"]

        # 5. Bank: > 35 deg sustained >= 1.5s warns
        assert guard.on_snapshot(_c172_snap(ias=105.0, bank=30.0, ts=80.0)) == []
        assert guard.on_snapshot(_c172_snap(ias=105.0, bank=37.0, ts=85.0)) == []
        assert guard.on_snapshot(_c172_snap(ias=105.0, bank=37.0, ts=87.0)) == ["warn_bank"]

        # 6. G-force warning
        assert guard.on_snapshot(_c172_snap(ias=105.0, g_force=2.7, ts=90.0)) == ["warn_g_force"]

        # 7. Approach descending through 1,000 ft AGL with landing lights OFF -> no alarm (optional by day)
        assert guard.on_snapshot(_c172_snap(alt_agl=1300.0, vs=-400.0, ldg_light=False, ts=100.0)) == []
        assert guard.on_snapshot(_c172_snap(alt_agl=950.0, vs=-600.0, ldg_light=False, ts=102.0)) == []

        # 8. Hard landing on touchdown transition (previous airborne VS <= -500 fpm)
        assert guard.on_snapshot(_c172_snap(on_ground=True, gs=48.0, vs=0.0, alt_agl=0.0, ldg_light=True, ts=110.0)) == ["warn_hard_landing"]
    finally:
        assistant.close()
        guard.stop()
        voice.stop()
        live.close()
        monitor.stop()


def test_overhead_lights_and_cabin_signs_idempotent_execution() -> None:
    monitor = TelemetryMonitor(poll_interval_s=5.0, use_mock=True)
    monitor.start()
    ap = AutopilotController(monitor=monitor, verify_delay_s=0.0)
    live = GeminiLiveBrain(api_key="dummy", autopilot=ap, idle_timeout_s=10.0)
    try:
        logs: list[str] = []
        # 1. Landing lights ONLY must be rejected as manual-only (never written to MSFS)
        cmd_ldg, err_ldg = validate_overhead_switches({"landing_lights": True})
        assert cmd_ldg is None and err_ldg is not None and "手動" in err_ldg

        # 2. Turn multiple overhead lights + No Smoking + Seatbelts ON via Live tool
        # (even if landing_lights is passed along, it MUST be ignored and untouched)
        snap0 = monitor.refresh_now()
        assert snap0 is not None
        resp1, _ = asyncio.run(
            live._handle_tool_call(
                {
                    "id": "ov1",
                    "name": "set_lights_and_cabin_signs",
                    "args": {
                        "landing_lights": not bool(snap0.landing_lights_on),
                        "taxi_lights": True,
                        "strobe_lights": False,
                        "no_smoking": True,
                        "seatbelts": True,
                    },
                },
                snap0,
                None,
                logs,
            )
        )
        assert resp1["status"] == "executed_ok"
        assert "禁煙サインオン" in resp1["summary"] and "シートベルトサインオン" in resp1["summary"]
        assert "着陸灯" not in resp1["summary"]
        snap1 = monitor.refresh_now()
        assert snap1 is not None
        assert snap1.landing_lights_on == snap0.landing_lights_on
        assert snap1.taxi_lights_on is True
        assert snap1.strobe_lights_on is False
        assert snap1.no_smoking_on is True
        assert snap1.seatbelts_on is True
        assert "禁煙=ON" in snap1.to_glass_cockpit_text()
        assert "シートベルト=ON" in snap1.to_glass_cockpit_text()

        # 3. Calling seatbelts=True & no_smoking=True AGAIN must stay ON (idempotent toggle protection!)
        resp2, _ = asyncio.run(
            live._handle_tool_call(
                {
                    "id": "ov2",
                    "name": "set_lights_and_cabin_signs",
                    "args": {"no_smoking": True, "seatbelts": True},
                },
                snap1,
                None,
                logs,
            )
        )
        assert resp2["status"] == "executed_ok"
        snap2 = monitor.refresh_now()
        assert snap2 is not None and snap2.no_smoking_on is True and snap2.seatbelts_on is True

        # 4. Turn them OFF via Live tool
        resp3, _ = asyncio.run(
            live._handle_tool_call(
                {
                    "id": "ov3",
                    "name": "set_lights_and_cabin_signs",
                    "args": {"taxi_lights": False, "seatbelts": False, "no_smoking": False},
                },
                snap2,
                None,
                logs,
            )
        )
        assert resp3["status"] == "executed_ok"
        assert "セットしました" in resp3["summary"]
        snap3 = monitor.refresh_now()
        assert snap3 is not None
        assert snap3.taxi_lights_on is False
        assert snap3.seatbelts_on is False
        assert snap3.no_smoking_on is False
        # Verify MSFS 2024 Input Events were used for cabin signs & taxi lights (and NOT landing lights 0x1001)
        assert monitor._sc is not None
        ie_hashes = [h for h, _v in monitor._sc.input_event_history]  # type: ignore[attr-defined]
        assert 0x2001 in ie_hashes and 0x2002 in ie_hashes
        assert 0x1001 not in ie_hashes
    finally:
        live.close()
        monitor.stop()


def test_overhead_cabin_signs_legacy_fallback_and_input_event_readback_warning() -> None:
    # 1. Legacy DLL (Input Events disabled) falls back cleanly to idempotent K-events
    monitor_legacy = TelemetryMonitor(poll_interval_s=5.0, use_mock=True)
    monitor_legacy.start()
    try:
        assert monitor_legacy._sc is not None
        monitor_legacy._sc._input_events_enabled = False  # type: ignore[attr-defined]
        ap_legacy = AutopilotController(monitor=monitor_legacy, verify_delay_s=0.0)
        cmd_on, err = validate_overhead_switches({"no_smoking": True, "seatbelts": True})
        assert err is None and cmd_on is not None
        res1 = ap_legacy.execute_overhead_switches(cmd_on)
        assert res1.ok is True
        snap1 = monitor_legacy.refresh_now()
        assert snap1 is not None and snap1.no_smoking_on is True and snap1.seatbelts_on is True
        # Repeating ON must not toggle back OFF
        res2 = ap_legacy.execute_overhead_switches(cmd_on)
        assert res2.ok is True
        snap2 = monitor_legacy.refresh_now()
        assert snap2 is not None and snap2.no_smoking_on is True and snap2.seatbelts_on is True
    finally:
        monitor_legacy.stop()

    # 2. Input Event read-back mismatch must report warning (never false 'セットしました')
    monitor_ie = TelemetryMonitor(poll_interval_s=5.0, use_mock=True)
    monitor_ie.start()
    try:
        assert monitor_ie._sc is not None
        # Simulate a stuck cockpit switch where set_input_event does not move the B-var
        monitor_ie._sc.set_input_event = lambda _h, _v: None  # type: ignore[method-assign]
        ap_ie = AutopilotController(monitor=monitor_ie, verify_delay_s=0.0)
        cmd_on, err = validate_overhead_switches({"no_smoking": True, "seatbelts": True})
        assert err is None and cmd_on is not None
        res = ap_ie.execute_overhead_switches(cmd_on)
        assert res.ok is False
        assert "禁煙サイン=OFF" in res.summary_ja
        assert "シートベルトサイン=OFF" in res.summary_ja
    finally:
        monitor_ie.stop()


def test_neofly_log_parser_translation_dedupe_and_tail(tmp_path: Path) -> None:
    from jaime.flight_guard import AircraftGuardProfile, watch_neofly_log_for_profile
    from jaime.neofly_log import NeoFlyLogMonitor, parse_neofly_log_line, translate_neofly_message

    assert watch_neofly_log_for_profile(AircraftGuardProfile.C172_NEOFLY) is True
    assert watch_neofly_log_for_profile(AircraftGuardProfile.PC12) is False
    assert watch_neofly_log_for_profile(AircraftGuardProfile.OFF) is False

    # Parsing real NeoFly Tracker log format
    p = parse_neofly_log_line("2026-12-30 07:00:14 ALERT    Loading in progress: hold the aircraft still (loading paused)")
    assert p == ("2026-12-30 07:00:14", "ALERT", "Loading in progress: hold the aircraft still (loading paused)")
    assert parse_neofly_log_line("    {}") is None

    # Noise skipped
    assert translate_neofly_message("SENT", "Mission status") is None
    assert translate_neofly_message("RECEIVED", "Mission status: OK") is None
    assert translate_neofly_message("LOCAL", "MSFS paused.") is None
    assert translate_neofly_message("ALERT", "Tracker 1.2.7 available · Settings → Check for updates to install it.") is None

    # Key real-world NeoFly Online messages passed through cleanly in English (no garbled short translations)
    assert (
        translate_neofly_message("ALERT", "MSFS payload 85 kg for 207 kg required (freight + pilot + crew): load.")
        == "MSFS payload 85 kg for 207 kg required (freight + pilot + crew): load."
    )
    assert (
        translate_neofly_message("ALERT", "Loading in progress: hold the aircraft still")
        == "Loading in progress: hold the aircraft still"
    )
    assert (
        translate_neofly_message("ALERT", "Took off before loading was complete: −20% on the loads")
        == "Took off before loading was complete: −20% on the loads"
    )
    assert (
        translate_neofly_message("ALERT", "Sim rate back to x1: required below 457\u00a0m.")
        == "Sim rate back to x1: required below 457 m."
    )
    assert translate_neofly_message("LOCAL", "Landing: 5.2\u00a0m/s, 2.41 g") == "Landing: 5.2 m/s, 2.41 g"
    assert (
        translate_neofly_message("ALERT", "Crash: ground contact at 5.2\u00a0m/s.")
        == "Crash: ground contact at 5.2 m/s."
    )
    assert (
        translate_neofly_message("ALERT", "Mission failed · Crash in flight")
        == "Mission failed, Crash in flight"
    )
    assert (
        translate_neofly_message("ERROR", "Freight failed: Cargo · 130 kg (crash landing)")
        == "Freight failed: Cargo, 130 kg (crash landing)"
    )
    assert (
        translate_neofly_message("ALERT", "Engines on · Nav lights on. Small single by day.")
        == "Engines on, Nav lights on. Small single by day."
    )
    assert (
        translate_neofly_message("ALERT", "Taxi · Nav lights on, below 74\u00a0km/h.")
        == "Taxi, Nav lights on, below 74 km/h."
    )
    # Unknown noisy LOCAL lines are ignored; unknown ALERT/ERROR lines pass through in English
    assert translate_neofly_message("LOCAL", "Some internal debug line") is None
    assert translate_neofly_message("ALERT", "Custom event happened.") == "Custom event happened."

    # Optional explicit translator callback still works if supplied
    assert (
        translate_neofly_message(
            "ALERT",
            "Custom event happened.",
            fallback_translator=lambda _t: "カスタム通知です。",
        )
        == "カスタム通知です。"
    )

    # Tail behavior: ignore pre-existing backlog, speak newly appended lines, dedupe consecutive duplicates
    log_file = tmp_path / "tracker-2026-12-30.log"
    log_file.write_text(
        "2026-12-30 06:00:00 ALERT    Loading in progress: hold the aircraft still\n",
        encoding="utf-8",
    )
    spoken: list[str] = []
    now_clock = [100.0]
    mon = NeoFlyLogMonitor(
        logs_dir=tmp_path,
        enabled=True,
        dedupe_window_s=8.0,
        speaker=spoken.append,
        clock_fn=lambda: now_clock[0],
        today_fn=lambda: "2026-12-30",
    )
    mon._seek_to_end()
    assert mon.poll_once() == []

    # Append duplicate Sim rate alert + server unreachable + ignored SENT line
    with log_file.open("a", encoding="utf-8") as fh:
        fh.write("2026-12-30 07:09:56 SENT     Mission status\n")
        fh.write("    {}\n")
        fh.write("2026-12-30 07:09:56 ALERT    Sim rate back to x1: required below 457\u00a0m.\n")
        fh.write("2026-12-30 07:09:56 ALERT    Sim rate back to x1: required below 457\u00a0m.\n")
        fh.write("2026-12-30 07:30:09 ERROR    NeoFly server unreachable. Retrying automatically.\n")

    batch = mon.poll_once()
    assert len(batch) == 2
    assert "Sim rate back to x1" in batch[0]
    assert "NeoFly server unreachable" in batch[1]
    assert spoken == batch

    # Disabled (e.g. switched away from mode 20) ignores new lines
    mon.set_enabled(False)
    with log_file.open("a", encoding="utf-8") as fh:
        fh.write("2026-12-30 07:31:07 LOCAL    Connection to the server restored\n")
    assert mon.poll_once() == []


def test_afk_guard_toggle_27_28_triggers_and_sim_pause(tmp_path: Path) -> None:
    from jaime.afk_guard import AfkGuard, compute_destination_heading_diff_deg
    from jaime.ptt import AFK_OFF_BUTTON, AFK_ON_BUTTON, DEFAULT_AFK_BUTTONS, select_rotary_button

    assert DEFAULT_AFK_BUTTONS == (27, 28)
    assert select_rotary_button({19, 27}, DEFAULT_AFK_BUTTONS) == AFK_ON_BUTTON
    assert select_rotary_button({20, 28}, DEFAULT_AFK_BUTTONS) == AFK_OFF_BUTTON
    assert select_rotary_button({19, 22}, DEFAULT_AFK_BUTTONS) is None

    # Test plan with destination RJTT (35.552258, 139.779694)
    apt_csv = tmp_path / "airports.csv"
    apt_csv.write_text(SAMPLE_OURAIRPORTS_CSV, encoding="utf-8")
    apt_db = AirportDatabase(cache_path=apt_csv, allow_network=False)
    pln_file = tmp_path / "rjtt.PLN"
    pln_file.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
<SimBase.Document>
    <FlightPlan.FlightPlan>
        <DepartureID>OMAL</DepartureID>
        <DestinationID>RJTT</DestinationID>
        <Title>OMAL - RJTT</Title>
        <FPType>IFR</FPType>
    </FlightPlan.FlightPlan>
</SimBase.Document>
""",
        encoding="utf-8",
    )
    store = FlightPlanStore(pln_path=pln_file, airport_latlon_lookup=apt_db.lookup_latlon)

    monitor = TelemetryMonitor(poll_interval_s=5.0, use_mock=True)
    monitor.start()
    spoken: list[str] = []
    guard = AfkGuard(
        monitor=monitor,
        flight_plan_store=store,
        airport_db=apt_db,
        speaker=spoken.append,
        armed=False,
        repeat_alert_interval_s=10.0,
    )

    def _pause_count() -> int:
        assert monitor._sc is not None
        return sum(1 for evt, _val in monitor._sc.event_history if evt == "PAUSE_TOGGLE")  # type: ignore[attr-defined]

    def _snap(
        *,
        lat: float = 35.0,
        lon: float = 139.7797,
        hdg_true: float = 0.0,
        alt: float = 5000.0,
        alt_bug: float = 5000.0,
        alt_lock: bool = True,
        ap_master: bool = True,
        nav_lock: bool = True,
        gps_active: bool = True,
        on_ground: bool = False,
        ts: float = 100.0,
    ) -> TelemetrySnapshot:
        data: dict[str, object] = {
            "TITLE": "Cessna Skyhawk G1000",
            "PLANE LATITUDE": lat,
            "PLANE LONGITUDE": lon,
            "PLANE HEADING DEGREES MAGNETIC": hdg_true,
            "PLANE HEADING DEGREES TRUE": hdg_true,
            "PLANE ALTITUDE": alt,
            "AUTOPILOT MASTER": 1 if ap_master else 0,
            "AUTOPILOT ALTITUDE LOCK": 1 if alt_lock else 0,
            "AUTOPILOT ALTITUDE LOCK VAR": alt_bug,
            "AUTOPILOT NAV1 LOCK": 1 if nav_lock else 0,
            "GPS IS ACTIVE FLIGHT PLAN": 1 if gps_active else 0,
            "SIM ON GROUND": 1 if on_ground else 0,
        }
        return TelemetrySnapshot.from_simdata(data, ts=ts)

    try:
        # 1. Button 28 (unarmed) -> never triggers even with huge deviation
        assert guard.on_snapshot(_snap(alt=3000.0, hdg_true=120.0)) is None
        assert _pause_count() == 0

        # 2. Armed (Button 27) but AP Master OFF -> never triggers
        guard.set_armed(True, button=AFK_ON_BUTTON)
        assert guard.on_snapshot(_snap(ap_master=False, alt=3000.0, hdg_true=120.0)) is None
        assert _pause_count() == 0

        # 3. Destination 20 NM proximity crossing (~33 NM -> ~18 NM) -> triggers PAUSE_TOGGLE once + call
        assert guard.on_snapshot(_snap(lat=35.00, hdg_true=0.0, ts=100.0)) is None
        msg_dist = guard.on_snapshot(_snap(lat=35.25, hdg_true=0.0, ts=101.0))
        assert msg_dist is not None and "RJTT" in msg_dist and "20マイル" in msg_dist
        assert _pause_count() == 1
        # Within repeat window: silent and NO second PAUSE_TOGGLE
        assert guard.on_snapshot(_snap(alt=3000.0, ts=105.0)) is None
        assert _pause_count() == 1
        # After 10s while still in Button 27: repeats voice callout ONLY (never sends PAUSE_TOGGLE again!)
        msg_repeat = guard.on_snapshot(_snap(alt=3000.0, ts=112.0))
        assert msg_repeat == "大変です機長！"
        assert _pause_count() == 1

        # 4. Reset via Button 28 -> re-arm at Button 27; altitude drop >= 500 ft triggers
        guard.set_armed(False, button=AFK_OFF_BUTTON)
        guard.set_armed(True, button=AFK_ON_BUTTON)
        assert guard.on_snapshot(_snap(lat=35.48, hdg_true=120.0)) is None  # Inside 20 NM -> no 20NM/heading alarm
        assert guard.on_snapshot(_snap(lat=35.48, hdg_true=120.0, alt=5000.0, alt_bug=5000.0)) is None  # Capture ALT
        msg_drop = guard.on_snapshot(_snap(lat=35.48, hdg_true=120.0, alt=4480.0, alt_bug=5000.0))
        assert msg_drop is not None and "下に" in msg_drop
        assert _pause_count() == 2

        # 5. Altitude target change (climb/descent transition) does NOT false-trigger; climb >= 1000 ft DOES trigger
        guard.set_armed(False, button=AFK_OFF_BUTTON)
        guard.set_armed(True, button=AFK_ON_BUTTON)
        assert guard.on_snapshot(_snap(hdg_true=335.0, alt=5000.0, alt_bug=5000.0)) is None  # Within +-30° (north wrap)
        assert guard.on_snapshot(_snap(hdg_true=25.0, alt=5000.0, alt_bug=8000.0)) is None  # Within +-30°, new target
        assert guard.on_snapshot(_snap(hdg_true=0.0, alt=8050.0, alt_bug=8000.0)) is None  # Captured at 8000
        msg_climb = guard.on_snapshot(_snap(hdg_true=0.0, alt=9050.0, alt_bug=8000.0))
        assert msg_climb is not None and "上に" in msg_climb
        assert _pause_count() == 3

        # 6. Heading deviation > 30° from destination triggers immediately (even in HDG mode / NAV OFF)
        guard.set_armed(False, button=AFK_OFF_BUTTON)
        guard.set_armed(True, button=AFK_ON_BUTTON)
        assert guard.on_snapshot(_snap(nav_lock=False, hdg_true=330.5)) is None  # ~29.5° left (OK)
        assert compute_destination_heading_diff_deg(_snap(hdg_true=325.0), (rjtt_lat := 35.552258, 139.779694)) > 30.0
        assert rjtt_lat > 35.0
        msg_hdg = guard.on_snapshot(_snap(nav_lock=False, hdg_true=325.0))
        assert msg_hdg is not None and "RJTT" in msg_hdg and "方位" in msg_hdg
        assert _pause_count() == 4
        assert len(spoken) == 5  # 4 initial triggers + 1 repeat callout
        assert all(text == "大変です機長！" for text in spoken)

        # 7. Exact north-wrap right-side check (> 30° right) also triggers
        guard.set_armed(False, button=AFK_OFF_BUTTON)
        guard.set_armed(True, button=AFK_ON_BUTTON)
        assert guard.on_snapshot(_snap(nav_lock=False, hdg_true=29.0)) is None  # ~29° right (OK)
        msg_hdg_r = guard.on_snapshot(_snap(nav_lock=False, hdg_true=35.0))  # ~35° right (NG)
        assert msg_hdg_r is not None and "方位" in msg_hdg_r
        assert _pause_count() == 5
    finally:
        monitor.stop()






