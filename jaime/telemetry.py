"""Category 2 (Co-pilot Glass Cockpit): Continuous SimConnect telemetry monitor."""

from __future__ import annotations

from dataclasses import dataclass
import threading
import time
from typing import Any

from simconnect import MockSimConnect, SimConnect

GLASS_COCKPIT_SIMVARS: list[dict[str, str]] = [
    {"name": "TITLE"},
    {"name": "PLANE LATITUDE", "units": "degrees"},
    {"name": "PLANE LONGITUDE", "units": "degrees"},
    {"name": "PLANE ALTITUDE", "units": "feet"},
    {"name": "PLANE ALT ABOVE GROUND", "units": "feet"},
    {"name": "AIRSPEED INDICATED", "units": "knots"},
    {"name": "GROUND VELOCITY", "units": "knots"},
    {"name": "VERTICAL SPEED", "units": "feet per minute"},
    {"name": "PLANE HEADING DEGREES MAGNETIC", "units": "degrees"},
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
    {"name": "FLAPS HANDLE PERCENT", "units": "percent"},
    {"name": "GEAR HANDLE POSITION", "units": "bool"},
]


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

    @classmethod
    def from_simdata(cls, data: dict[str, Any], ts: float | None = None) -> TelemetrySnapshot:
        return cls(
            timestamp=ts if ts is not None else time.time(),
            connected=True,
            title=str(data.get("TITLE") or "Unknown Aircraft"),
            lat_deg=float(data.get("PLANE LATITUDE") or 0.0),
            lon_deg=float(data.get("PLANE LONGITUDE") or 0.0),
            alt_msl_ft=float(data.get("PLANE ALTITUDE") or 0.0),
            alt_agl_ft=float(data.get("PLANE ALT ABOVE GROUND") or 0.0),
            ias_kt=float(data.get("AIRSPEED INDICATED") or 0.0),
            gs_kt=float(data.get("GROUND VELOCITY") or 0.0),
            vs_fpm=float(data.get("VERTICAL SPEED") or 0.0),
            hdg_mag_deg=float(data.get("PLANE HEADING DEGREES MAGNETIC") or 0.0) % 360.0,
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
            flaps_pct=float(data.get("FLAPS HANDLE PERCENT") or 0.0),
            gear_down=bool(data.get("GEAR HANDLE POSITION")),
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
        if self.ap_alt_lock:
            ap_modes.append("ALT")
        if self.ap_vs_lock:
            ap_modes.append("VS")
        modes_str = "+".join(ap_modes) if ap_modes else "なし"

        return "\n".join(
            [
                f"機体: {self.title} ({'地上' if self.on_ground else '飛行中'})",
                f"位置: 北緯/南緯 {self.lat_deg:.5f}, 東経/西経 {self.lon_deg:.5f}",
                f"高度: 海抜 {self.alt_msl_ft:.0f} ft (対地 AGL {self.alt_agl_ft:.0f} ft)",
                f"速度: IAS {self.ias_kt:.0f} kt / 対地速度 GS {self.gs_kt:.0f} kt / 昇降率 VS {self.vs_fpm:+.0f} fpm",
                f"方位・姿勢: 磁方位 {self.hdg_mag_deg:05.1f}° ({nose_dir} {abs(self.pitch_deg):.1f}°, {bank_dir} {abs(self.bank_deg):.1f}°)",
                f"オートパイロット: Master={'ON' if self.ap_master else 'OFF'} / FD={'ON' if self.fd_active else 'OFF'} / 稼働モード={modes_str}",
                f"AP目標値: HDGバグ={self.ap_hdg_bug_deg:03.0f}° / 目標高度={self.ap_alt_bug_ft:.0f} ft / 目標VS={self.ap_vs_bug_fpm:+.0f} fpm",
                f"機体構成: フラップ {self.flaps_pct:.0f}% / ギア={'ダウン' if self.gear_down else 'アップ'}",
            ]
        )


class TelemetryMonitor:
    """Owns the SimConnect connection and polls glass-cockpit telemetry in a lightweight daemon thread."""

    def __init__(
        self,
        poll_interval_s: float = 1.0,
        dll_path: str | None = None,
        use_mock: bool = False,
    ):
        self.poll_interval_s = max(0.25, poll_interval_s)
        self.dll_path = dll_path
        self.use_mock = use_mock

        self._sc_lock = threading.RLock()
        self._sc: SimConnect | MockSimConnect | None = None
        self._snapshot_lock = threading.Lock()
        self._snapshot: TelemetrySnapshot | None = None
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_error: str | None = None

    @property
    def connected(self) -> bool:
        with self._sc_lock:
            return self._sc is not None

    @property
    def last_error(self) -> str | None:
        return self._last_error

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        # Attempt initial connect synchronously so caller knows right away
        self._ensure_connected()
        if self.connected:
            self.refresh_now()
        self._thread = threading.Thread(target=self._loop, name="jaime-telemetry", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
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

    def _ensure_connected(self) -> bool:
        with self._sc_lock:
            if self._sc is not None:
                return True
            try:
                if self.use_mock:
                    self._sc = MockSimConnect(name="JaimeCoPilot")
                else:
                    self._sc = SimConnect(name="JaimeCoPilot", dll_path=self.dll_path, verbose=False)
                self._last_error = None
                return True
            except Exception as exc:
                self._last_error = str(exc)
                self._sc = None
                return False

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
                return None

        if not data:
            return self.get_snapshot()

        snap = TelemetrySnapshot.from_simdata(data)
        with self._snapshot_lock:
            self._snapshot = snap
        return snap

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

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            if self._ensure_connected():
                self.refresh_now(timeout_s=1.0)
                self._stop_event.wait(self.poll_interval_s)
            else:
                self._stop_event.wait(3.0)
