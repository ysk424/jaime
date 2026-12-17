"""Category 3 (Actions): v0.1 Autopilot-only controller with safety validation and readback verification."""

from __future__ import annotations

from dataclasses import dataclass, field
import time
from typing import Any

from .telemetry import TelemetryMonitor, TelemetrySnapshot

MIN_ALTITUDE_FT = 0
MAX_ALTITUDE_FT = 50000
MAX_ABS_VS_FPM = 6000


@dataclass(frozen=True)
class AutopilotProposal:
    """A pending AP action bundle awaiting Captain confirmation ('チェック' / 'OK' / 'コレクト')."""

    heading_deg: int | None = None
    heading_mode: bool | None = None
    altitude_ft: int | None = None
    altitude_mode: bool | None = None
    vertical_speed_fpm: int | None = None
    vertical_speed_mode: bool | None = None
    nav_mode: bool | None = None
    ap_master: bool | None = None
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
                self.ap_master,
            )
        )

    def summary_ja(self) -> str:
        parts: list[str] = []
        if self.heading_deg is not None:
            parts.append(f"ヘディング {self.heading_deg:03d}度")
        if self.heading_mode is not None:
            parts.append(f"HDGモード {'ON' if self.heading_mode else 'OFF'}")
        if self.altitude_ft is not None:
            parts.append(f"目標高度 {self.altitude_ft:,}フィート")
        if self.altitude_mode is not None:
            parts.append(f"ALTモード {'ON' if self.altitude_mode else 'OFF'}")
        if self.vertical_speed_fpm is not None:
            parts.append(f"目標VS {self.vertical_speed_fpm:+d}fpm")
        if self.vertical_speed_mode is not None:
            parts.append(f"VSモード {'ON' if self.vertical_speed_mode else 'OFF'}")
        if self.nav_mode is not None:
            parts.append(f"NAVモード {'ON' if self.nav_mode else 'OFF'}")
        if self.ap_master is not None:
            parts.append(f"APマスター {'ON' if self.ap_master else 'OFF'}")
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
    """Validate proposed AP arguments against safe flight envelopes.

    Returns (proposal, None) if valid, or (None, warning_reason_ja) if unsafe or invalid.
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
        ap_master=ap_master,
        readback_ja=str(raw_args.get("readback_ja") or "").strip(),
    )
    if proposal.is_empty():
        return None, "実行するオートパイロット設定項目が指定されていません。"
    return proposal, None


def _ang_diff(a: float, b: float) -> float:
    return abs((a - b + 180.0) % 360.0 - 180.0)


class AutopilotController:
    """Executes confirmed AutopilotProposal actions via TelemetryMonitor's SimConnect handle."""

    def __init__(self, monitor: TelemetryMonitor, verify_delay_s: float = 0.55):
        self.monitor = monitor
        self.verify_delay_s = verify_delay_s

    def execute(self, proposal: AutopilotProposal) -> ExecutionResult:
        if proposal.is_empty():
            return ExecutionResult(ok=False, summary_ja="実行項目がありません。")

        # 1. Set target bug values first before engaging hold modes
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

        # Fallback for aircraft whose HDG mode responds to AP_HDG_HOLD_ON/OFF instead of AP_PANEL_HEADING_*
        if proposal.heading_mode is not None and after.ap_hdg_lock != proposal.heading_mode:
            self.monitor.send_event("AP_HDG_HOLD_ON" if proposal.heading_mode else "AP_HDG_HOLD_OFF", 0)
            if self.verify_delay_s > 0:
                time.sleep(0.35)
            after = self.monitor.refresh_now(timeout_s=2.0) or after

        warnings: list[str] = []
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
        if proposal.ap_master is not None and after.ap_master != proposal.ap_master:
            warnings.append(f"APマスター={'ON' if after.ap_master else 'OFF'}")

        if not warnings:
            return ExecutionResult(
                ok=True,
                summary_ja=f"{proposal.summary_ja()}をセットし、反映を確認しました。",
                after=after,
            )
        return ExecutionResult(
            ok=False,
            summary_ja=f"コマンドを送信しましたが一部未反映です（{', '.join(warnings)}）。",
            warnings=tuple(warnings),
            after=after,
        )
