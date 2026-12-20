"""Unit tests for Jaime: flight plan mission isolation, telemetry, immediate AP/ILS execution, and facility parsing."""

from __future__ import annotations

import asyncio
from pathlib import Path
import struct
import time

from simconnect import RECV_ID_VOR_LIST_HAS_GLIDE_SLOPE, RECV_ID_VOR_LIST_HAS_LOCALIZER

from jaime.airports import AirportDatabase, parse_ourairports_csv
from jaime.autopilot import (
    AutopilotController,
    normalize_runway_code,
    parse_ils_search_result,
    parse_latlon_search_result,
    resolve_direct_to_target,
    validate_proposal,
)
from jaime.brain import JaimeBrain
from jaime.flight_plan import FlightPlanStore, parse_msfs_lla, parse_pln_file
from jaime.live_brain import GeminiLiveBrain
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

    store = FlightPlanStore(pln_path=pln_file, auto_desktop=False)
    assert store.get_plan() == plan


def test_stale_flight_plan_rejected_and_cleared_between_missions(tmp_path: Path) -> None:
    pln_file = tmp_path / "CUSTOMFLIGHT.PLN"
    pln_file.write_text(SAMPLE_MSFS2024_PLN, encoding="utf-8")

    store = FlightPlanStore(pln_path=None, auto_desktop=False)

    # 1. Matching aircraft location at OMAK -> accepted
    matching_snap = _sample_snapshot(lat=24.2617, lon=55.6092, on_ground=True)
    loaded = store.get_plan(simconnect_pln_path=pln_file, snapshot=matching_snap)
    assert loaded is not None and loaded.destination_id == "OMAL"
    assert store.source_kind == "simconnect"

    # 2. New career mission starts in Japan (RJTT) while stale CUSTOMFLIGHT.PLN remains on disk -> rejected!
    tokyo_snap = _sample_snapshot(lat=35.5494, lon=139.7798, on_ground=True)
    stale = store.get_plan(simconnect_pln_path=pln_file, snapshot=tokyo_snap)
    assert stale is None
    assert store.source_kind == "rejected_stale"
    assert store.last_rejection_reason is not None

    # 3. Same region but GPS approach airport points to a different mission airport (OMDB != OMAL) -> rejected!
    diff_apt_snap = _sample_snapshot(lat=24.2617, lon=55.6092, on_ground=False, gps_app_apt="OMDB", gps_app_id="ILS 30L")
    stale_apt = store.get_plan(simconnect_pln_path=pln_file, snapshot=diff_apt_snap)
    assert stale_apt is None
    assert "OMDB" in (store.last_rejection_reason or "")

    # 4. When SimConnect reports no active flight plan (None), cached plan MUST be forgotten (not retained)
    assert store.get_plan(simconnect_pln_path=pln_file, snapshot=matching_snap) is not None
    assert store.get_plan(simconnect_pln_path=None, snapshot=matching_snap) is None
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


def test_immediate_rest_ap_and_ils_execution() -> None:
    monitor = TelemetryMonitor(poll_interval_s=5.0, use_mock=True)
    monitor.start()
    try:
        ap = AutopilotController(monitor=monitor, verify_delay_s=0.0)
        brain = JaimeBrain(api_key="dummy", autopilot=ap)
        snap = _sample_snapshot(hdg=335.0, on_ground=False)

        responses = [
            {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "functionCall": {
                                        "name": "set_autopilot_actions",
                                        "args": {
                                            "sync_heading_to_current": True,
                                            "heading_mode": True,
                                        },
                                    }
                                }
                            ]
                        }
                    }
                ]
            },
            {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "functionCall": {
                                        "name": "set_autopilot_actions",
                                        "args": {
                                            "nav1_freq_mhz": 109.30,
                                            "nav1_course_deg": 120,
                                            "approach_mode": True,
                                        },
                                    }
                                }
                            ]
                        }
                    }
                ]
            },
        ]
        brain._post_gemini = lambda _model, _payload: responses.pop(0)  # type: ignore[method-assign]

        # Single-turn immediate execution (no readback / confirmation step)
        t1 = brain.handle_user_parts([{"text": "現在方位をヘディングにしてオン"}], snap, None)
        assert t1.action_log is not None and "[EXEC OK]" in t1.action_log
        assert "335" in t1.reply_text and "セットしました" in t1.reply_text
        after1 = monitor.refresh_now()
        assert after1 is not None and round(after1.ap_hdg_bug_deg) == 335 and after1.ap_hdg_lock is True

        # Direct ILS frequency + course + APR execution
        t2 = brain.handle_user_parts([{"text": "ILS 109.30 コース120 アプローチオン"}], snap, None)
        assert t2.action_log is not None and "[EXEC OK]" in t2.action_log
        assert "109.30" in t2.reply_text and "セットしました" in t2.reply_text
        after2 = monitor.refresh_now()
        assert after2 is not None
        assert abs(after2.nav1_active_mhz - 109.30) < 0.01
        assert round(after2.nav1_obs_deg) == 120
        assert after2.ap_apr_lock is True

        # Reset clears prior mission history
        assert len(brain.history) > 0
        brain.reset_session("new mission")
        assert len(brain.history) == 0
    finally:
        monitor.stop()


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


def test_reload_flight_plan_and_airport_coordinates_tools(tmp_path: Path) -> None:
    cache_file = tmp_path / "airports.csv"
    cache_file.write_text(SAMPLE_OURAIRPORTS_CSV, encoding="utf-8")
    db = AirportDatabase(cache_path=cache_file, allow_network=False)

    # .PLN without coordinates -> enriched automatically from OurAirports!
    no_lla_pln = tmp_path / "CUSTOMFLIGHT.PLN"
    no_lla_pln.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
<SimBase.Document>
    <FlightPlan.FlightPlan>
        <DepartureID>OMAL</DepartureID>
        <DestinationID>RJTT</DestinationID>
        <Title>OMAL - RJTT</Title>
        <FPType>IFR</FPType>
        <CruisingAlt>28000.000</CruisingAlt>
    </FlightPlan.FlightPlan>
</SimBase.Document>
""",
        encoding="utf-8",
    )

    store = FlightPlanStore(
        pln_path=no_lla_pln,
        auto_desktop=False,
        allow_msfs_default_pln=False,
        airport_latlon_lookup=db.lookup_latlon,
    )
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

        # 1. reload_flight_plan tool reloads and enriches departure/destination lat/lon
        resp_reload, ended = asyncio.run(
            live._handle_tool_call({"id": "r1", "name": "reload_flight_plan", "args": {}}, snap, None, logs)
        )
        assert resp_reload["status"] == "ok"
        assert ended is False
        assert "OMAL" in resp_reload["flight_plan"] and "RJTT" in resp_reload["flight_plan"]
        enriched = store.get_plan()
        assert enriched is not None and enriched.destination_latlon is not None
        assert abs(enriched.destination_latlon[0] - 35.552258) < 0.0001

        # 2. lookup_airport_coordinates tool returns coordinates + bearing & distance
        resp_apt, _ = asyncio.run(
            live._handle_tool_call(
                {"id": "a1", "name": "lookup_airport_coordinates", "args": {"icao_code": "RJTT"}},
                snap,
                enriched,
                logs,
            )
        )
        assert resp_apt["status"] == "ok"
        assert resp_apt["source"] == "OurAirports"
        assert abs(resp_apt["latitude_deg"] - 35.55226) < 0.001
        assert resp_apt["elevation_ft"] == 35
        assert "distance_nm" in resp_apt and "bearing_mag_deg" in resp_apt

        # 3. Virtual Direct-To to 4-letter ICAO resolves instantly from OurAirports without Web search
        resp_dto, _ = asyncio.run(
            live._handle_tool_call(
                {"id": "d3", "name": "direct_to_waypoint", "args": {"target": "LFLJ"}},
                snap,
                None,
                logs,
            )
        )
        assert resp_dto["status"] == "executed_ok"
        assert resp_dto["source"] == "OurAirports"
        assert "LFLJ" in resp_dto["summary"]
    finally:
        live.close()
        monitor.stop()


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


def test_rest_brain_screen_and_notepad_workflow(tmp_path: Path) -> None:
    memo_file = tmp_path / "rest_memo.local.txt"
    pad = FlightNotepad(path=memo_file)
    fake_capturer = ScreenCapturer(
        monitor_index=1,
        capture_fn=lambda idx: CapturedScreen(jpeg_bytes=b"\xff\xd8\xff\xd9", width=1920, height=1080, monitor_index=idx),
    )

    monitor = TelemetryMonitor(poll_interval_s=5.0, use_mock=True)
    monitor.start()
    try:
        ap = AutopilotController(monitor=monitor, verify_delay_s=0.0)
        brain = JaimeBrain(api_key="dummy", autopilot=ap, notepad=pad, screen_capturer=fake_capturer)
        snap = _sample_snapshot()

        brain._inspect_screen = (  # type: ignore[method-assign]
            lambda q, save_to_note=False, note_focus="", snapshot=None: (
                "目的地は羽田空港RJTT、標高35フィート、RWY 34LのILSは111.70です。",
                "目的地: RJTT 羽田空港 / 標高: 35ft / RWY34L ILS: 111.70" if save_to_note else None,
                "1920x1080 monitor=1 (1KB)",
            )
        )
        responses = [
            {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "functionCall": {
                                        "name": "inspect_screen",
                                        "args": {
                                            "question": "フライトプランを見て目的地・高度・ILSをメモして",
                                            "save_to_note": True,
                                            "note_focus": "目的地・標高・ILS",
                                        },
                                    }
                                }
                            ]
                        }
                    }
                ]
            },
            {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "functionCall": {
                                        "name": "clear_notes",
                                        "args": {},
                                    }
                                }
                            ]
                        }
                    }
                ]
            },
        ]
        brain._post_gemini = lambda _model, _payload: responses.pop(0)  # type: ignore[method-assign]

        t1 = brain.handle_user_parts([{"text": "フライトプランを見てメモして"}], snap, None)
        assert t1.action_log is not None and "[SCREEN+MEMO]" in t1.action_log
        assert "111.70" in pad.read_text()
        assert "111.70" in brain._build_context_block(snap, None)
        assert len(brain.history) > 0

        t2 = brain.handle_user_parts([{"text": "メモをすべて消去して"}], snap, None)
        assert t2.action_log is not None and "[MEMO CLEAR]" in t2.action_log
        assert "消去しました" in t2.reply_text
        assert pad.is_empty()
        assert len(brain.history) == 0
    finally:
        monitor.stop()



