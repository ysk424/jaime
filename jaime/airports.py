"""Worldwide airport ICAO coordinate database backed by OurAirports public-domain CSV (same source as shitami)."""

from __future__ import annotations

import csv
from dataclasses import dataclass
import io
import os
from pathlib import Path
import threading
import time
import urllib.request

OURAIRPORTS_CSV_URL = "https://davidmegginson.github.io/ourairports-data/airports.csv"
DEFAULT_CACHE_TTL_SECONDS = 7 * 24 * 3600


@dataclass(frozen=True)
class AirportRecord:
    """Airport reference point and metadata resolved from OurAirports CSV."""

    ident: str
    icao_code: str
    name: str
    lat_deg: float
    lon_deg: float
    elevation_ft: float
    country: str = ""
    municipality: str = ""


def default_airports_cache_path() -> Path:
    """Return a per-user local cache path outside the repository."""
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        return Path(local_app_data) / "jaime" / "ourairports_airports.csv"
    return Path.home() / ".cache" / "jaime" / "ourairports_airports.csv"


def parse_ourairports_csv(csv_text: str) -> tuple[dict[str, AirportRecord], dict[str, AirportRecord]]:
    """Parse OurAirports airports.csv into (by_ident, by_icao) lookup maps."""
    reader = csv.DictReader(io.StringIO(csv_text))
    if not reader.fieldnames:
        raise ValueError("OurAirports CSV header is empty.")
    required = {"ident", "name", "latitude_deg", "longitude_deg", "elevation_ft"}
    missing = required - set(reader.fieldnames)
    if missing:
        raise ValueError(f"OurAirports CSV missing columns: {', '.join(sorted(missing))}")

    by_ident: dict[str, AirportRecord] = {}
    by_icao: dict[str, AirportRecord] = {}

    for row in reader:
        ident = (row.get("ident") or "").strip().upper()
        if not ident:
            continue
        try:
            lat_deg = float(row.get("latitude_deg") or "")
            lon_deg = float(row.get("longitude_deg") or "")
        except ValueError:
            continue
        if not (-90.0 <= lat_deg <= 90.0 and -180.0 <= lon_deg <= 180.0):
            continue
        try:
            elev_ft = float(row.get("elevation_ft") or 0.0)
        except ValueError:
            elev_ft = 0.0

        icao_code = (row.get("icao_code") or "").strip().upper()
        rec = AirportRecord(
            ident=ident,
            icao_code=icao_code or ident,
            name=(row.get("name") or ident).strip(),
            lat_deg=lat_deg,
            lon_deg=lon_deg,
            elevation_ft=elev_ft,
            country=(row.get("iso_country") or "").strip(),
            municipality=(row.get("municipality") or "").strip(),
        )
        by_ident[ident] = rec
        if icao_code and icao_code not in by_icao:
            by_icao[icao_code] = rec

    return by_ident, by_icao


class AirportDatabase:
    """Thread-safe lazy loader and local disk cache for OurAirports ICAO coordinate lookup."""

    def __init__(
        self,
        cache_path: Path | None = None,
        csv_url: str = OURAIRPORTS_CSV_URL,
        cache_ttl_s: float = DEFAULT_CACHE_TTL_SECONDS,
        allow_network: bool = True,
    ):
        self.cache_path = cache_path or default_airports_cache_path()
        self.csv_url = csv_url
        self.cache_ttl_s = max(60.0, cache_ttl_s)
        self.allow_network = allow_network

        self._lock = threading.Lock()
        self._by_ident: dict[str, AirportRecord] | None = None
        self._by_icao: dict[str, AirportRecord] | None = None
        self._last_error: str | None = None

    @property
    def is_loaded(self) -> bool:
        return self._by_ident is not None

    @property
    def last_error(self) -> str | None:
        return self._last_error

    def prewarm_async(self) -> None:
        """Warm the local airport index in a background daemon thread without blocking startup."""
        if self.is_loaded:
            return
        t = threading.Thread(target=self._prewarm_worker, name="jaime-airports", daemon=True)
        t.start()

    def _prewarm_worker(self) -> None:
        try:
            self.ensure_loaded()
        except Exception:
            pass

    def _download_csv(self) -> str:
        req = urllib.request.Request(
            self.csv_url,
            headers={"User-Agent": "JaimeCoPilot/0.2 (+https://ourairports.com/data/)"},
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read()
        text = raw.decode("utf-8", errors="replace")
        try:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self.cache_path.with_suffix(".csv.tmp")
            tmp_path.write_text(text, encoding="utf-8")
            tmp_path.replace(self.cache_path)
        except OSError:
            pass
        return text

    def ensure_loaded(self) -> bool:
        """Load OurAirports index from local cache or download on first use."""
        if self._by_ident is not None:
            return True
        with self._lock:
            if self._by_ident is not None:
                return True

            csv_text: str | None = None
            cache_exists = self.cache_path.is_file()
            cache_fresh = False
            if cache_exists:
                try:
                    age_s = time.time() - self.cache_path.stat().st_mtime
                    cache_fresh = age_s <= self.cache_ttl_s
                except OSError:
                    cache_fresh = False

            if cache_exists and (cache_fresh or not self.allow_network):
                try:
                    csv_text = self.cache_path.read_text(encoding="utf-8")
                except OSError as exc:
                    self._last_error = str(exc)

            if csv_text is None and self.allow_network:
                try:
                    csv_text = self._download_csv()
                except Exception as exc:
                    self._last_error = str(exc)
                    # Offline fallback to stale cache if present
                    if cache_exists:
                        try:
                            csv_text = self.cache_path.read_text(encoding="utf-8")
                        except OSError:
                            csv_text = None

            if not csv_text:
                return False

            try:
                by_ident, by_icao = parse_ourairports_csv(csv_text)
            except Exception as exc:
                self._last_error = str(exc)
                return False

            self._by_ident = by_ident
            self._by_icao = by_icao
            self._last_error = None
            return True

    def lookup(self, code: str | None) -> AirportRecord | None:
        """Look up an airport by 4-letter ICAO or OurAirports ident (case-insensitive)."""
        if not code:
            return None
        key = code.strip().upper()
        if not key:
            return None
        if not self.ensure_loaded():
            return None
        assert self._by_ident is not None and self._by_icao is not None
        return self._by_ident.get(key) or self._by_icao.get(key)

    def lookup_latlon(self, code: str | None) -> tuple[float, float] | None:
        rec = self.lookup(code)
        if rec is None:
            return None
        return (rec.lat_deg, rec.lon_deg)
