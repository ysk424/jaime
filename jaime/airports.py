"""Worldwide airport and runway coordinate databases backed by OurAirports public-domain CSVs."""

from __future__ import annotations

import csv
from dataclasses import dataclass
import io
import math
import os
from pathlib import Path
import re
import threading
import time
import urllib.request

OURAIRPORTS_CSV_URL = "https://davidmegginson.github.io/ourairports-data/airports.csv"
OURAIRPORTS_RUNWAYS_CSV_URL = "https://davidmegginson.github.io/ourairports-data/runways.csv"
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
    airport_type: str = ""


@dataclass(frozen=True)
class RunwayEndRecord:
    """Single landing end of a runway resolved from OurAirports runways.csv."""

    airport_ident: str
    runway_ident: str
    lat_deg: float | None
    lon_deg: float | None
    elevation_ft: float | None
    heading_true_deg: float | None
    length_ft: float | None = None
    width_ft: float | None = None
    displaced_threshold_ft: float = 0.0
    closed: bool = False
    surface: str = ""


def normalize_runway_ident(raw: str | None) -> str | None:
    """Normalize runway identifier like '4', 'RWY 4L', '11', '30' -> '04', '04L', '11', '30'."""
    if not raw:
        return None
    text = raw.strip().upper()
    m = re.search(r"(?:RWY|RUNWAY|ILS|RNAV|VOR|LOC)?\s*0*(3[0-6]|[12]\d|[1-9])\s*([LRC])?\b", text)
    if not m:
        return None
    num = int(m.group(1))
    suffix = m.group(2) or ""
    return f"{num:02d}{suffix}"


def _bearing_deg_true(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    x = math.sin(dl) * math.cos(p2)
    y = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return math.degrees(math.atan2(x, y)) % 360.0


def default_airports_cache_path() -> Path:
    """Return a per-user local cache path outside the repository."""
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        return Path(local_app_data) / "jaime" / "ourairports_airports.csv"
    return Path.home() / ".cache" / "jaime" / "ourairports_airports.csv"


def default_runways_cache_path() -> Path:
    """Return a per-user local cache path for OurAirports runways.csv outside the repository."""
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        return Path(local_app_data) / "jaime" / "ourairports_runways.csv"
    return Path.home() / ".cache" / "jaime" / "ourairports_runways.csv"


def _parse_optional_float(raw: str | None) -> float | None:
    if raw is None:
        return None
    s = raw.strip()
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def parse_ourairports_runways_csv(csv_text: str) -> dict[str, list[RunwayEndRecord]]:
    """Parse OurAirports runways.csv into {AIRPORT_IDENT: [RunwayEndRecord, ...]} for both LE and HE ends."""
    reader = csv.DictReader(io.StringIO(csv_text))
    if not reader.fieldnames:
        raise ValueError("OurAirports runways CSV header is empty.")
    required = {"airport_ident", "le_ident", "he_ident"}
    missing = required - set(reader.fieldnames)
    if missing:
        raise ValueError(f"OurAirports runways CSV missing columns: {', '.join(sorted(missing))}")

    by_airport: dict[str, list[RunwayEndRecord]] = {}
    for row in reader:
        apt = (row.get("airport_ident") or "").strip().upper()
        if not apt:
            continue
        length_ft = _parse_optional_float(row.get("length_ft"))
        width_ft = _parse_optional_float(row.get("width_ft"))
        closed = (row.get("closed") or "").strip() in ("1", "true", "TRUE", "yes")
        surface = (row.get("surface") or "").strip()

        # Parse both ends first so missing heading_true_deg can be computed from opposite end coordinates
        raw_ends: dict[str, dict[str, object]] = {}
        for prefix in ("le", "he"):
            ident = normalize_runway_ident(row.get(f"{prefix}_ident"))
            if not ident:
                continue
            lat = _parse_optional_float(row.get(f"{prefix}_latitude_deg"))
            lon = _parse_optional_float(row.get(f"{prefix}_longitude_deg"))
            if lat is not None and not (-90.0 <= lat <= 90.0):
                lat = None
            if lon is not None and not (-180.0 <= lon <= 180.0):
                lon = None
            if lat is None or lon is None:
                lat, lon = None, None
            elev = _parse_optional_float(row.get(f"{prefix}_elevation_ft"))
            hdg = _parse_optional_float(row.get(f"{prefix}_heading_degT"))
            if hdg is not None:
                hdg = hdg % 360.0
            disp = _parse_optional_float(row.get(f"{prefix}_displaced_threshold_ft")) or 0.0
            if disp < 0.0:
                disp = 0.0
            raw_ends[prefix] = {
                "ident": ident,
                "lat": lat,
                "lon": lon,
                "elev": elev,
                "hdg": hdg,
                "disp": disp,
            }

        le = raw_ends.get("le")
        he = raw_ends.get("he")
        if (
            le is not None
            and he is not None
            and le["lat"] is not None
            and le["lon"] is not None
            and he["lat"] is not None
            and he["lon"] is not None
        ):
            if le["hdg"] is None:
                le["hdg"] = _bearing_deg_true(float(le["lat"]), float(le["lon"]), float(he["lat"]), float(he["lon"]))
            if he["hdg"] is None:
                he["hdg"] = _bearing_deg_true(float(he["lat"]), float(he["lon"]), float(le["lat"]), float(le["lon"]))

        ends: list[RunwayEndRecord] = []
        for prefix in ("le", "he"):
            item = raw_ends.get(prefix)
            if item is None:
                continue
            ends.append(
                RunwayEndRecord(
                    airport_ident=apt,
                    runway_ident=str(item["ident"]),
                    lat_deg=item["lat"],  # type: ignore[arg-type]
                    lon_deg=item["lon"],  # type: ignore[arg-type]
                    elevation_ft=item["elev"],  # type: ignore[arg-type]
                    heading_true_deg=item["hdg"],  # type: ignore[arg-type]
                    length_ft=length_ft,
                    width_ft=width_ft,
                    displaced_threshold_ft=float(item["disp"]),
                    closed=closed,
                    surface=surface,
                )
            )
        if ends:
            by_airport.setdefault(apt, []).extend(ends)
    return by_airport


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
            airport_type=(row.get("type") or "").strip(),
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

    def search_by_name(self, query: str | None, limit: int = 5) -> list[AirportRecord]:
        """Search airports by ICAO/ident exact match or case-insensitive name/municipality substring."""
        if not query:
            return []
        q = query.strip()
        if not q:
            return []
        exact = self.lookup(q)
        if exact is not None:
            return [exact]
        if not self.ensure_loaded():
            return []
        assert self._by_ident is not None
        q_low = q.casefold()
        scored: list[tuple[int, AirportRecord]] = []
        for rec in self._by_ident.values():
            name_low = rec.name.casefold()
            muni_low = rec.municipality.casefold()
            if q_low == name_low or q_low == muni_low:
                scored.append((0, rec))
            elif q_low in name_low:
                scored.append((1, rec))
            elif muni_low and q_low in muni_low:
                scored.append((2, rec))
        scored.sort(key=lambda item: (item[0], len(item[1].name), item[1].ident))
        return [rec for _, rec in scored[: max(1, limit)]]

    def find_nearest(
        self,
        lat_deg: float,
        lon_deg: float,
        *,
        max_distance_nm: float = 50.0,
        include_heliports: bool = False,
    ) -> tuple[AirportRecord, float] | None:
        """Find the nearest open airport within max_distance_nm of (lat_deg, lon_deg)."""
        if not self.ensure_loaded():
            return None
        assert self._by_ident is not None
        lat_margin = max_distance_nm / 60.0 + 0.1
        cos_lat = max(0.05, math.cos(math.radians(lat_deg)))
        lon_margin = lat_margin / cos_lat

        best_rec: AirportRecord | None = None
        best_nm = max_distance_nm + 1.0
        p1 = math.radians(lat_deg)

        for rec in self._by_ident.values():
            if rec.airport_type == "closed":
                continue
            if not include_heliports and rec.airport_type in ("heliport", "balloonport"):
                continue
            if abs(rec.lat_deg - lat_deg) > lat_margin:
                continue
            dlon_deg = ((rec.lon_deg - lon_deg + 180.0) % 360.0) - 180.0
            if abs(dlon_deg) > lon_margin:
                continue
            p2 = math.radians(rec.lat_deg)
            dp = p2 - p1
            dl = math.radians(dlon_deg)
            a = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
            dist_nm = 2.0 * 3440.065 * math.asin(min(1.0, math.sqrt(max(0.0, a))))
            if dist_nm < best_nm:
                best_nm = dist_nm
                best_rec = rec

        if best_rec is None or best_nm > max_distance_nm:
            return None
        return (best_rec, best_nm)


class RunwayDatabase:
    """Thread-safe lazy loader and local disk cache for OurAirports runways.csv."""

    def __init__(
        self,
        cache_path: Path | None = None,
        csv_url: str = OURAIRPORTS_RUNWAYS_CSV_URL,
        cache_ttl_s: float = DEFAULT_CACHE_TTL_SECONDS,
        allow_network: bool = True,
    ):
        self.cache_path = cache_path or default_runways_cache_path()
        self.csv_url = csv_url
        self.cache_ttl_s = max(60.0, cache_ttl_s)
        self.allow_network = allow_network

        self._lock = threading.Lock()
        self._by_airport: dict[str, list[RunwayEndRecord]] | None = None
        self._last_error: str | None = None

    @property
    def is_loaded(self) -> bool:
        return self._by_airport is not None

    @property
    def last_error(self) -> str | None:
        return self._last_error

    def prewarm_async(self) -> None:
        """Warm the local runway index in a background daemon thread without blocking startup."""
        if self.is_loaded:
            return
        t = threading.Thread(target=self._prewarm_worker, name="jaime-runways", daemon=True)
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
        with urllib.request.urlopen(req, timeout=25) as resp:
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
        if self._by_airport is not None:
            return True
        with self._lock:
            if self._by_airport is not None:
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
                    if cache_exists:
                        try:
                            csv_text = self.cache_path.read_text(encoding="utf-8")
                        except OSError:
                            csv_text = None

            if not csv_text:
                return False

            try:
                by_airport = parse_ourairports_runways_csv(csv_text)
            except Exception as exc:
                self._last_error = str(exc)
                return False

            self._by_airport = by_airport
            self._last_error = None
            return True

    def lookup_runways(self, airport_ident: str | None) -> list[RunwayEndRecord]:
        if not airport_ident:
            return []
        key = airport_ident.strip().upper()
        if not key or not self.ensure_loaded():
            return []
        assert self._by_airport is not None
        return list(self._by_airport.get(key, ()))

    def lookup_runway(self, airport_ident: str | None, runway_ident: str | None) -> RunwayEndRecord | None:
        norm_rwy = normalize_runway_ident(runway_ident)
        if not norm_rwy:
            return None
        candidates = self.lookup_runways(airport_ident)
        if not candidates:
            return None
        # Exact match first (prefer open runways)
        exact = [r for r in candidates if r.runway_ident == norm_rwy]
        if exact:
            exact.sort(key=lambda r: (r.closed, r.lat_deg is None, r.elevation_ft is None))
            return exact[0]
        # Fallback: numeric match when user omitted L/R/C and only one runway matches
        num_only = re.sub(r"[LRC]$", "", norm_rwy)
        numeric = [r for r in candidates if re.sub(r"[LRC]$", "", r.runway_ident) == num_only]
        if len(numeric) == 1:
            return numeric[0]
        return None
