"""Unit tests for Jaime v0.1: flight plan parser, telemetry, AP safety guard, and two-phase CRM confirm."""

from __future__ import annotations

from pathlib import Path
import time

from jaime.autopilot import AutopilotController, validate_proposal
from jaime.brain import JaimeBrain
from jaime.flight_plan import FlightPlanStore, parse_pln_file
from jaime.telemetry import TelemetryMonitor, TelemetrySnapshot

SAMPLE_MSFS2024_PLN = """<?xml version="1.0" encoding="UTF-8"?>
<SimBase.Document>
    <FlightPlan.FlightPlan>
        <DepartureID>OMAK</DepartureID>
        <DestinationID>OMAL</DestinationID>
        <Title>OMAK - OMAL</Title>
        <Descr>Flight from OMAK to OMAL</Descr>
        <FPType>VFR</FPType>
        <CruisingAlt>-1.000</CruisingAlt>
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
        </ATCWaypoint>
        <ATCWaypoint id="ALAIN">
            <ATCWaypointType>Intersection</ATCWaypointType>
        </ATCWaypoint>
        <ATCWaypoint id="OMAL">
            <ATCWaypointType>Airport</ATCWaypointType>
        </ATCWaypoint>
    </FlightPlan.FlightPlan>
</SimBase.Document>
"""


def _sample_snapshot(hdg: float = 335.2, alt: float = 3500.0, on_ground: bool = False) -> TelemetrySnapshot:
    return TelemetrySnapshot(
        timestamp=time.time(),
        connected=True,
        title="Microsoft Vision Jet Executive Seating",
        lat_deg=24.2521,
        lon_deg=55.6078,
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
    )


def test_parse_msfs2024_pln_and_store_reload(tmp_path: Path) -> None:
    pln_file = tmp_path / "flight.PLN"
    pln_file.write_text(SAMPLE_MSFS2024_PLN, encoding="utf-8")

    plan = parse_pln_file(pln_file)
    assert plan.departure_id == "OMAK"
    assert plan.destination_id == "OMAL"
    assert plan.fp_type == "VFR"
    assert plan.cruising_alt_ft is None  # -1.000 treated as unset
    assert plan.departure_runway == "33"
    assert "Long Final" in (plan.approach_pattern or "")
    assert [w.ident for w in plan.waypoints] == ["OMAK", "ALAIN", "OMAL"]

    prompt_txt = plan.to_prompt_text()
    assert "OMAK" in prompt_txt and "OMAL" in prompt_txt and "RWY 33" in prompt_txt

    store = FlightPlanStore(pln_path=pln_file, auto_desktop=False)
    assert store.get_plan() == plan


def test_validate_proposal_sync_and_safety_guards() -> None:
    air_snap = _sample_snapshot(hdg=335.4, alt=4520.0, on_ground=False)
    prop, err = validate_proposal(
        {"sync_heading_to_current": True, "heading_mode": True, "readback_ja": "復唱"},
        air_snap,
    )
    assert err is None and prop is not None
    assert prop.heading_deg == 335
    assert prop.heading_mode is True

    # Out-of-envelope altitude rejected
    prop_bad_alt, err_alt = validate_proposal({"altitude_ft": 85000, "readback_ja": "x"}, air_snap)
    assert prop_bad_alt is None and err_alt is not None

    # Out-of-envelope VS rejected
    prop_bad_vs, err_vs = validate_proposal({"vertical_speed_fpm": -9000, "readback_ja": "x"}, air_snap)
    assert prop_bad_vs is None and err_vs is not None

    # AP master ON blocked while on ground
    gnd_snap = _sample_snapshot(on_ground=True)
    prop_gnd, err_gnd = validate_proposal({"ap_master": True, "readback_ja": "x"}, gnd_snap)
    assert prop_gnd is None and err_gnd is not None


def test_two_phase_crm_propose_then_approve_and_cancel() -> None:
    monitor = TelemetryMonitor(poll_interval_s=5.0, use_mock=True)
    monitor.start()
    try:
        ap = AutopilotController(monitor=monitor, verify_delay_s=0.0)
        brain = JaimeBrain(api_key="dummy", autopilot=ap, proposal_ttl_s=30.0)
        snap = _sample_snapshot(hdg=335.0, on_ground=False)

        # Stub _post_gemini to simulate Gemini Function Calling turns
        responses = [
            {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "functionCall": {
                                        "name": "propose_autopilot_actions",
                                        "args": {
                                            "sync_heading_to_current": True,
                                            "heading_mode": True,
                                            "readback_ja": "ヘディングを現在方位の335度にセットし、HDGモードをオンにします。よろしいですか、機長？",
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
                                        "name": "confirm_pending_autopilot",
                                        "args": {"decision": "approve"},
                                    }
                                }
                            ]
                        }
                    }
                ]
            },
        ]
        brain._post_gemini = lambda _model, _payload: responses.pop(0)  # type: ignore[method-assign]

        # Turn 1: Propose -> NOT executed yet!
        t1 = brain.handle_user_parts([{"text": "現在方位をヘディングにしてオン"}], snap, None)
        assert brain.pending_proposal is not None
        assert brain.pending_proposal.heading_deg == 335
        assert "335" in t1.reply_text
        mid = monitor.refresh_now()
        assert mid is not None and mid.ap_hdg_lock is False

        # Turn 2: Captain says "チェック" -> Approved and executed!
        t2 = brain.handle_user_parts([{"text": "チェック"}], snap, None)
        assert brain.pending_proposal is None
        assert t2.action_log is not None and "[EXEC OK]" in t2.action_log
        assert "bound method" not in t2.reply_text
        assert "335" in t2.reply_text
        after = monitor.refresh_now()
        assert after is not None
        assert round(after.ap_hdg_bug_deg) == 335
        assert after.ap_hdg_lock is True

        # Cancel flow: Propose altitude 8000 then cancel -> MockSimConnect unchanged
        cancel_responses = [
            {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "functionCall": {
                                        "name": "propose_autopilot_actions",
                                        "args": {
                                            "altitude_ft": 8000,
                                            "readback_ja": "目標高度を8000フィートにセットします。よろしいですか、機長？",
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
                                        "name": "confirm_pending_autopilot",
                                        "args": {"decision": "cancel"},
                                    }
                                }
                            ]
                        }
                    }
                ]
            },
        ]
        brain._post_gemini = lambda _model, _payload: cancel_responses.pop(0)  # type: ignore[method-assign]
        brain.handle_user_parts([{"text": "高度8000"}], snap, None)
        assert brain.pending_proposal is not None
        t_cancel = brain.handle_user_parts([{"text": "キャンセル"}], snap, None)
        assert brain.pending_proposal is None
        assert t_cancel.action_log is not None and "[CANCEL]" in t_cancel.action_log
        after_cancel = monitor.refresh_now()
        assert after_cancel is not None and after_cancel.ap_alt_bug_ft != 8000.0
    finally:
        monitor.stop()


def test_live_brain_tool_handlers_and_session_end() -> None:
    import asyncio
    from jaime.live_brain import GeminiLiveBrain

    monitor = TelemetryMonitor(poll_interval_s=5.0, use_mock=True)
    monitor.start()
    ap = AutopilotController(monitor=monitor, verify_delay_s=0.0)
    live = GeminiLiveBrain(api_key="dummy", autopilot=ap, idle_timeout_s=10.0)
    try:
        snap = _sample_snapshot(hdg=270.0, on_ground=False)
        logs: list[str] = []

        # 1. Propose AP action -> pending_confirmation, NOT executed yet
        resp1, end1 = asyncio.run(
            live._handle_tool_call(
                {
                    "id": "c1",
                    "name": "propose_autopilot_actions",
                    "args": {
                        "sync_heading_to_current": True,
                        "heading_mode": True,
                        "readback_ja": "ヘディング270、HDGオン。チェック？",
                    },
                },
                snap,
                logs,
            )
        )
        assert resp1["status"] == "pending_confirmation"
        assert end1 is False
        assert live.pending_proposal is not None and live.pending_proposal.heading_deg == 270

        # 2. Approve -> executed & verified on MockSimConnect
        resp2, end2 = asyncio.run(
            live._handle_tool_call(
                {"id": "c2", "name": "confirm_pending_autopilot", "args": {"decision": "approve"}},
                snap,
                logs,
            )
        )
        assert resp2["status"] == "executed_ok"
        assert end2 is False
        assert live.pending_proposal is None
        after = monitor.refresh_now()
        assert after is not None and round(after.ap_hdg_bug_deg) == 270 and after.ap_hdg_lock is True

        # 3. Explicit end_session
        resp3, end3 = asyncio.run(
            live._handle_tool_call({"id": "c3", "name": "end_session", "args": {}}, snap, logs)
        )
        assert resp3["status"] == "ending"
        assert end3 is True
    finally:
        live.close()
        monitor.stop()


def test_parse_ifr_mission_pln_and_simconnect_priority(tmp_path: Path) -> None:
    ifr_xml = """<?xml version="1.0" encoding="UTF-8"?>
<SimBase.Document>
    <FlightPlan.FlightPlan>
        <DepartureID>OMAL</DepartureID>
        <DestinationID>OBBI</DestinationID>
        <Title>OMAL - OBBI</Title>
        <Descr>Flight from OMAL to OBBI</Descr>
        <FPType>IFR</FPType>
        <CruisingAlt>14000.000</CruisingAlt>
        <DepartureDetails>
            <RunwayNumberFP>19</RunwayNumberFP>
            <DepartureFP>ROVO1J</DepartureFP>
        </DepartureDetails>
        <ATCWaypoint id="SIXIV"><ATCWaypointType>Intersection</ATCWaypointType></ATCWaypoint>
        <ATCWaypoint id="KINID"><ATCWaypointType>Intersection</ATCWaypointType></ATCWaypoint>
        <ArrivalDetails>
            <RunwayNumberFP>12</RunwayNumberFP>
            <RunwayDesignatorFP>LEFT</RunwayDesignatorFP>
        </ArrivalDetails>
        <ApproachDetails>
            <ApproachTypeFP>ILS</ApproachTypeFP>
            <RunwayNumberFP>12</RunwayNumberFP>
            <RunwayDesignatorFP>LEFT</RunwayDesignatorFP>
            <TransitionFP>BHR</TransitionFP>
        </ApproachDetails>
    </FlightPlan.FlightPlan>
</SimBase.Document>
"""
    sc_pln = tmp_path / "CUSTOMFLIGHT.PLN"
    sc_pln.write_text(ifr_xml, encoding="utf-8")
    desktop_pln = tmp_path / "desktop.PLN"
    desktop_pln.write_text(SAMPLE_MSFS2024_PLN, encoding="utf-8")

    plan = parse_pln_file(sc_pln)
    assert plan.departure_id == "OMAL"
    assert plan.destination_id == "OBBI"
    assert plan.fp_type == "IFR"
    assert plan.cruising_alt_ft == 14000.0
    assert plan.departure_runway == "19"
    assert plan.departure_proc == "ROVO1J"
    assert plan.arrival_runway == "12L"
    assert plan.approach_type == "ILS"
    assert plan.approach_runway == "12L"
    assert plan.approach_transition == "BHR"

    prompt = plan.to_prompt_text()
    assert "SID ROVO1J" in prompt
    assert "ILS RWY 12L" in prompt
    assert "Transition BHR" in prompt

    # Priority: SimConnect path beats desktop fallback, explicit beats SimConnect
    store = FlightPlanStore(pln_path=None, auto_desktop=False)
    loaded = store.get_plan(simconnect_pln_path=sc_pln)
    assert loaded is not None and loaded.destination_id == "OBBI"
    assert store.source_kind == "simconnect"

    explicit_store = FlightPlanStore(pln_path=desktop_pln, auto_desktop=False)
    loaded_exp = explicit_store.get_plan(simconnect_pln_path=sc_pln)
    assert loaded_exp is not None and loaded_exp.destination_id == "OMAL"
    assert explicit_store.source_kind == "explicit"


def test_gps_glass_cockpit_formatting() -> None:
    snap = TelemetrySnapshot.from_simdata(
        {
            "TITLE": "Microsoft Vision Jet Executive Seating",
            "PLANE ALTITUDE": 14000.0,
            "GPS IS ACTIVE FLIGHT PLAN": 1,
            "GPS FLIGHT PLAN WP COUNT": 15.0,
            "GPS FLIGHT PLAN WP INDEX": 4.0,
            "GPS WP PREV ID": "SUVDU",
            "GPS WP NEXT ID": "GIDOB",
            "GPS WP DISTANCE": 18520.0,
            "GPS WP DESIRED TRACK": 312.0,
            "GPS WP ETE": 185.0,
            "GPS ETE": 2400.0,
        }
    )
    txt = snap.to_glass_cockpit_text()
    assert "SUVDU -> GIDOB" in txt
    assert "4/15" in txt
    assert "10.0 NM" in txt
    assert "312°" in txt

