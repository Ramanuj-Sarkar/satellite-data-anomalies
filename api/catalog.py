"""CelesTrak OMM catalog with SGP4 propagation.

Fetches the satellite catalog from CelesTrak's OMM JSON endpoint,
builds SGP4 satellite objects, and propagates positions on demand.
The catalog is cached for two hours.
"""

from __future__ import annotations

import asyncio
import math
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

import httpx
from sgp4 import omm as sgp4_omm
from sgp4.api import Satrec, jday

CELESTRAK_GROUPS = ["stations", "visual", "weather", "science"]
CELESTRAK_BASE = "https://celestrak.org/NORAD/elements/gp.php"
CATALOG_TTL = 7200  # 2 hours
RETRY_BASE_DELAY = 30.0
RETRY_MAX_DELAY = 900.0

EARTH_RADIUS_KM = 6371.0


@dataclass
class SatelliteEntry:
    norad_id: int
    name: str
    satrec: Satrec
    object_type: str = ""
    intl_designator: str = ""


@dataclass
class CatalogState:
    entries: dict[int, SatelliteEntry] = field(default_factory=dict)
    last_fetched: float = 0.0
    fetch_error: str | None = None
    fetching: bool = False
    consecutive_failures: int = 0
    next_retry: float = 0.0  # don't hit CelesTrak again before this time


catalog = CatalogState()


async def _fetch_group(client: httpx.AsyncClient, group: str) -> list[dict]:
    resp = await client.get(f"{CELESTRAK_BASE}?GROUP={group}&FORMAT=json")
    resp.raise_for_status()
    return resp.json()


def _build_entries(omm_list: list[dict]) -> dict[int, SatelliteEntry]:
    entries: dict[int, SatelliteEntry] = {}
    for omm_data in omm_list:
        norad_id = omm_data.get("NORAD_CAT_ID", 0)
        if norad_id == 0:
            continue
        try:
            sat = Satrec()
            sgp4_omm.initialize(sat, omm_data)
        except Exception:
            continue
        entries[norad_id] = SatelliteEntry(
            norad_id=norad_id,
            name=omm_data.get("OBJECT_NAME", f"SAT-{norad_id}"),
            satrec=sat,
            object_type=omm_data.get("OBJECT_TYPE", ""),
            intl_designator=omm_data.get("OBJECT_ID", ""),
        )
    return entries


def _record_failure(message: str) -> None:
    catalog.fetch_error = message
    catalog.consecutive_failures += 1
    delay = min(RETRY_MAX_DELAY, RETRY_BASE_DELAY * 2 ** (catalog.consecutive_failures - 1))
    catalog.next_retry = time.time() + delay


async def fetch_catalog() -> None:
    """Fetch all groups in parallel.

    On failure the last good catalog keeps being served, and retries back off
    exponentially so callers cannot hammer CelesTrak.
    """
    if catalog.fetching:
        return
    catalog.fetching = True
    try:
        headers = {"User-Agent": "Mozilla/5.0 (compatible; OrbitalMonitor/1.0)"}
        async with httpx.AsyncClient(timeout=30, headers=headers, follow_redirects=True) as client:
            results = await asyncio.gather(
                *(_fetch_group(client, g) for g in CELESTRAK_GROUPS), return_exceptions=True
            )

        errors = [f"{g}: {r}" for g, r in zip(CELESTRAK_GROUPS, results) if isinstance(r, BaseException)]
        omm_list = [item for r in results if not isinstance(r, BaseException) for item in r]

        if errors and catalog.entries:
            # Never replace a complete catalog with a partial one.
            _record_failure("; ".join(errors))
            return
        if not omm_list:
            _record_failure("; ".join(errors) or "empty catalog response")
            return

        entries = await asyncio.to_thread(_build_entries, omm_list)
        if not entries:
            _record_failure("no valid satellites in catalog response")
            return

        catalog.entries = entries
        if errors:
            # Partial first load: serve it, but retry the missing groups soon.
            _record_failure("partial catalog: " + "; ".join(errors))
        else:
            catalog.last_fetched = time.time()
            catalog.fetch_error = None
            catalog.consecutive_failures = 0
            catalog.next_retry = 0.0
    except Exception as exc:
        _record_failure(str(exc))
    finally:
        catalog.fetching = False


def should_refresh() -> bool:
    """True when the catalog is missing or stale and the back-off has elapsed."""
    if time.time() < catalog.next_retry:
        return False
    return not catalog.entries or is_catalog_stale()


def is_catalog_stale() -> bool:
    return (time.time() - catalog.last_fetched) > CATALOG_TTL


def _gmst(jd: float, fr: float) -> float:
    """Greenwich Mean Sidereal Time in radians."""
    t = ((jd - 2451545.0) + fr) / 36525.0
    gmst_sec = 67310.54841 + (876600.0 * 3600 + 8640184.812866) * t + 0.093104 * t * t - 6.2e-6 * t * t * t
    return math.fmod(math.radians(gmst_sec / 240.0), 2 * math.pi)


def propagate_satellite(sat: SatelliteEntry, ts: float | None = None) -> dict | None:
    """Propagate a single satellite to the given unix timestamp (default: now)."""
    if ts is None:
        ts = time.time()

    dt = datetime.fromtimestamp(ts, tz=timezone.utc)
    jd, fr = jday(dt.year, dt.month, dt.day, dt.hour, dt.minute, dt.second + dt.microsecond / 1e6)

    e, r, v = sat.satrec.sgp4(jd, fr)
    if e != 0:
        return None

    x, y, z = r
    vx, vy, vz = v

    gmst = _gmst(jd, fr)
    x_ecef = x * math.cos(gmst) + y * math.sin(gmst)
    y_ecef = -x * math.sin(gmst) + y * math.cos(gmst)
    z_ecef = z

    lon = math.degrees(math.atan2(y_ecef, x_ecef))
    hyp = math.sqrt(x_ecef ** 2 + y_ecef ** 2)
    lat = math.degrees(math.atan2(z_ecef, hyp))
    alt = math.sqrt(x ** 2 + y ** 2 + z ** 2) - EARTH_RADIUS_KM
    speed = math.sqrt(vx ** 2 + vy ** 2 + vz ** 2)

    return {
        "norad_id": sat.norad_id,
        "name": sat.name,
        "latitude": round(lat, 4),
        "longitude": round(lon, 4),
        "altitude_km": round(alt, 2),
        "velocity_km_s": round(speed, 3),
        "timestamp": int(ts),
    }


def propagate_all(ts: float | None = None, limit: int = 0) -> list[dict]:
    results = []
    for sat in catalog.entries.values():
        pos = propagate_satellite(sat, ts)
        if pos is not None:
            results.append(pos)
            if limit and len(results) >= limit:
                break
    return results


def search_catalog(query: str, limit: int = 50) -> list[dict]:
    query_upper = query.upper().strip()
    results = []

    try:
        norad_id = int(query_upper)
        if norad_id in catalog.entries:
            sat = catalog.entries[norad_id]
            results.append({"norad_id": sat.norad_id, "name": sat.name, "object_type": sat.object_type})
            return results
    except ValueError:
        pass

    for sat in catalog.entries.values():
        if query_upper in sat.name.upper():
            results.append({"norad_id": sat.norad_id, "name": sat.name, "object_type": sat.object_type})
            if len(results) >= limit:
                break
    return results


# ---------------------------------------------------------------------------
# Conjunction screening
# ---------------------------------------------------------------------------

SCREENING_DISTANCE_KM = 25.0


def screen_conjunctions(ts: float | None = None, threshold_km: float = SCREENING_DISTANCE_KM) -> list[dict]:
    """Find pairs of satellites within threshold_km of each other."""
    if ts is None:
        ts = time.time()

    dt = datetime.fromtimestamp(ts, tz=timezone.utc)
    jd, fr = jday(dt.year, dt.month, dt.day, dt.hour, dt.minute, dt.second + dt.microsecond / 1e6)

    positions = []
    for sat in catalog.entries.values():
        e, r, _v = sat.satrec.sgp4(jd, fr)
        if e != 0:
            continue
        positions.append((sat.norad_id, sat.name, r[0], r[1], r[2]))

    if len(positions) < 2:
        return []

    cell_size = threshold_km
    grid: dict[tuple[int, int, int], list[int]] = {}
    for idx, (_, _, x, y, z) in enumerate(positions):
        cx, cy, cz = int(x // cell_size), int(y // cell_size), int(z // cell_size)
        grid.setdefault((cx, cy, cz), []).append(idx)

    conjunctions = []
    seen: set[tuple[int, int]] = set()
    threshold_sq = threshold_km ** 2

    for (cx, cy, cz), indices in grid.items():
        neighbors: list[int] = []
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for dz in (-1, 0, 1):
                    neighbors.extend(grid.get((cx + dx, cy + dy, cz + dz), []))

        for i in indices:
            for j in neighbors:
                if i >= j:
                    continue
                pair = (positions[i][0], positions[j][0])
                if pair in seen:
                    continue
                seen.add(pair)

                dx2 = positions[i][2] - positions[j][2]
                dy2 = positions[i][3] - positions[j][3]
                dz2 = positions[i][4] - positions[j][4]
                dist_sq = dx2 * dx2 + dy2 * dy2 + dz2 * dz2

                if dist_sq < threshold_sq:
                    dist = math.sqrt(dist_sq)
                    conjunctions.append({
                        "sat1_norad_id": positions[i][0],
                        "sat1_name": positions[i][1],
                        "sat2_norad_id": positions[j][0],
                        "sat2_name": positions[j][1],
                        "distance_km": round(dist, 2),
                        "timestamp": int(ts),
                    })

    conjunctions.sort(key=lambda c: c["distance_km"])
    return conjunctions[:100]
