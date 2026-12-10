"""Satellite anomaly detection API.

Supports three data modes:
  - celestrak: real orbital elements from CelesTrak, propagated with SGP4
  - live: Open Notify ISS position API (legacy single-satellite)
  - synthetic: reads from the local SQLite generator

Also provides a satellite catalog search and conjunction screening.
"""

from __future__ import annotations

import asyncio
import math
import os
import sqlite3
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import sys

import httpx
from fastapi import FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from starlette.concurrency import run_in_threadpool

sys.path.insert(0, str(Path(__file__).resolve().parent))

from catalog import (
    catalog,
    fetch_catalog,
    is_catalog_stale,
    should_refresh,
    propagate_all,
    propagate_satellite,
    screen_conjunctions,
    search_catalog,
)

DB_PATH = os.environ.get(
    "SATELLITE_DB_PATH",
    str(Path(__file__).resolve().parent.parent / "data" / "satellite.db"),
)

# ---------------------------------------------------------------------------
# ISS orbital constants for anomaly detection
# ---------------------------------------------------------------------------

ISS_ORBITAL_PERIOD = 92.68 * 60
ISS_INCLINATION = 51.6
ISS_SPEED_KM_S = 7.66
ISS_ALTITUDE_KM = 408.0
EARTH_RADIUS_KM = 6371.0

# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------

position_history: list[dict] = []
anomaly_log: list[dict] = []
stats: dict[str, Any] = {
    "total_readings": 0,
    "total_anomalies": 0,
    "anomalies_by_type": {"orbital_deviation": 0, "connectivity_loss": 0, "impossible_coords": 0},
    "source": "celestrak",
    "uptime_start": 0,
    "catalog_size": 0,
}
data_source: dict[str, str] = {"mode": "celestrak"}
# Suppress repeats of the same alert for the same satellite (catalog-wide scans).
ALERT_COOLDOWN_S = 600
last_alert: dict[tuple[Any, str], int] = {}
# Last reading per satellite, so detection never compares different objects.
last_reading_by_sat: dict[Any, dict] = {}
# Ground truth vs detector output (only meaningful for the synthetic source,
# which labels the anomalies it injects).
detection_metrics: dict[str, int] = {"true_positive": 0, "false_positive": 0, "false_negative": 0, "true_negative": 0}

MAX_HISTORY = 500
MAX_ANOMALY_LOG = 200
POLL_INTERVAL = 5.0
CELESTRAK_POLL_INTERVAL = 30.0

import random

def synthetic_catalog_positions(limit: int = 300) -> list[dict]:
    """Generate synthetic noisy positions for every catalog satellite.

    Uses the real SGP4-propagated position as a base and adds noise + occasional
    anomalies, so the satellite list matches CelesTrak exactly.
    """
    results = []
    ts = time.time()
    for sat in catalog.entries.values():
        base = propagate_satellite(sat, ts)
        if base is None:
            continue
        if random.random() < 0.10:
            kind = random.choice(["drift", "spike", "stale"])
            if kind == "drift":
                base["latitude"] += random.uniform(-8, 8)
                base["longitude"] += random.uniform(-8, 8)
                base["altitude_km"] += random.uniform(-30, 60)
                base["velocity_km_s"] += random.uniform(-0.5, 0.5)
                base["anomaly"] = "orbital_deviation"
            elif kind == "spike":
                base["latitude"] = random.uniform(-180, 180)
                base["longitude"] = random.uniform(-360, 360)
                base["altitude_km"] = random.uniform(-100, 2000)
                base["velocity_km_s"] = random.uniform(0, 30)
                base["anomaly"] = "impossible_coords"
            else:
                stale = last_reading_by_sat.get(sat.norad_id)
                if stale is not None:
                    for f in ("latitude", "longitude", "altitude_km", "velocity_km_s"):
                        base[f] = stale[f]
                    base["anomaly"] = "connectivity_loss"
                else:
                    base["anomaly"] = None  # nothing to repeat yet
        else:
            base["latitude"] += random.gauss(0, 0.15)
            base["longitude"] += random.gauss(0, 0.15)
            base["altitude_km"] += random.gauss(0, 1.0)
            base["velocity_km_s"] += random.gauss(0, 0.03)
            base["anomaly"] = None
        base["source"] = "synthetic"
        base["latitude"] = round(base["latitude"], 4)
        base["longitude"] = round(base["longitude"], 4)
        base["altitude_km"] = round(base["altitude_km"], 2)
        base["velocity_km_s"] = round(base["velocity_km_s"], 3)
        results.append(base)
        if limit and len(results) >= limit:
            break
    return results

# ---------------------------------------------------------------------------
# Database helpers
# ---------------------------------------------------------------------------

last_seen_db_ts: dict[str, int] = {"ts": 0}


def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def init_db() -> None:
    conn = get_db()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS iss_positions (
            id              TEXT PRIMARY KEY,
            timestamp       INTEGER NOT NULL,
            latitude        REAL NOT NULL,
            longitude       REAL NOT NULL,
            altitude_km     REAL NOT NULL,
            velocity_km_s   REAL NOT NULL,
            source          TEXT NOT NULL DEFAULT 'live',
            anomaly         TEXT,
            created_at      TEXT NOT NULL DEFAULT (datetime('now'))
        );
        CREATE INDEX IF NOT EXISTS idx_iss_ts ON iss_positions(timestamp DESC);
    """)
    conn.commit()
    conn.close()


# ---------------------------------------------------------------------------
# Anomaly detection
# ---------------------------------------------------------------------------

ANOMALY_DESCRIPTIONS = {
    "orbital_deviation": (
        "Orbital trajectory deviation detected. The ISS position has drifted "
        "significantly from its predicted orbital path. This may indicate an "
        "unscheduled reboost maneuver, gravitational perturbation, or — in an "
        "adversarial scenario — spoofed GPS/telemetry data."
    ),
    "connectivity_loss": (
        "Telemetry connectivity loss detected. Position data is stale — the same "
        "coordinates are being repeated, indicating a communication blackout. "
        "The ISS experiences periodic comm gaps when not in line-of-sight with "
        "TDRS relay satellites. Prolonged gaps may indicate jamming or interference."
    ),
    "impossible_coords": (
        "Impossible coordinates detected — values outside physically valid ranges "
        "or a sudden teleportation event. Latitude must be within +/-90 degrees, "
        "longitude within +/-180 degrees, and altitude consistent with LEO orbit. "
        "This pattern is consistent with adversarial data injection — a threat actor "
        "feeding bogus telemetry to corrupt downstream systems, mislead ground "
        "controllers, or mask the satellite's true position."
    ),
}


# Detection thresholds. Residuals are measured against the SGP4 prediction for
# the same satellite, so they are independent of orbit type (LEO/MEO/GEO).
RESIDUAL_WARN_KM = 150.0      # ground-distance error that raises a warning
RESIDUAL_CRIT_KM = 500.0      # ... and a critical alert
ALTITUDE_RESIDUAL_KM = 20.0   # altitude error vs prediction
MIN_ALTITUDE_KM = 100.0       # below this nothing stays in orbit
MAX_ALTITUDE_KM = 50000.0     # above GEO (~35,786 km) with margin
MIN_SPEED_KM_S = 1.0          # GEO is ~3.07 km/s
MAX_SPEED_KM_S = 11.0         # LEO is ~7.8 km/s; above this is unphysical
KM_PER_DEG = EARTH_RADIUS_KM * math.pi / 180


def ground_distance_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance between two surface points (haversine)."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = p2 - p1
    dlmb = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlmb / 2) ** 2
    return 2 * EARTH_RADIUS_KM * math.asin(min(1.0, math.sqrt(a)))


def _make_anomaly(kind: str, severity: str, reading: dict, details: str) -> dict:
    return {
        "id": str(uuid.uuid4()),
        "type": kind,
        "severity": severity,
        "timestamp": reading["timestamp"],
        "description": ANOMALY_DESCRIPTIONS[kind],
        "details": details,
        "reading_id": reading.get("id", ""),
        "latitude": reading["latitude"],
        "longitude": reading["longitude"],
        "norad_id": reading.get("norad_id"),
        "name": reading.get("name"),
    }


def detect_anomalies(
    reading: dict,
    prev: dict | None = None,
    expected: dict | None = None,
) -> list[dict]:
    """Detect anomalies in one reading.

    prev is the previous reading of the *same* satellite (never another one).
    expected is the SGP4-predicted position of that satellite at the reading's
    timestamp, if the satellite is in the catalog.
    """
    anomalies: list[dict] = []
    lat = reading["latitude"]
    lon = reading["longitude"]
    alt = reading["altitude_km"]
    vel = reading["velocity_km_s"]
    ts = reading["timestamp"]

    # 1. Physically impossible values (valid for any orbit regime).
    reasons = []
    if abs(lat) > 90:
        reasons.append(f"latitude {lat}° outside +/-90° range")
    if abs(lon) > 180:
        reasons.append(f"longitude {lon}° outside +/-180° range")
    if alt < MIN_ALTITUDE_KM or alt > MAX_ALTITUDE_KM:
        reasons.append(f"altitude {alt} km outside {MIN_ALTITUDE_KM:.0f}-{MAX_ALTITUDE_KM:.0f} km")
    if vel < MIN_SPEED_KM_S or vel > MAX_SPEED_KM_S:
        reasons.append(f"velocity {vel} km/s outside {MIN_SPEED_KM_S}-{MAX_SPEED_KM_S} km/s")
    if reasons:
        anomalies.append(_make_anomaly("impossible_coords", "critical", reading, "; ".join(reasons)))
        # Position is garbage; residual checks below would only add noise.
        return anomalies

    # 2. Stale telemetry: same coordinates as this satellite's previous reading.
    if prev is not None and ts > prev["timestamp"] and prev["latitude"] == lat and prev["longitude"] == lon:
        anomalies.append(_make_anomaly(
            "connectivity_loss", "warning", reading,
            f"Position identical to previous reading at {prev['timestamp']}",
        ))

    # 3. Deviation from the predicted orbit.
    if expected is not None:
        dist = ground_distance_km(lat, lon, expected["latitude"], expected["longitude"])
        dalt = abs(alt - expected["altitude_km"])
        if dist > RESIDUAL_WARN_KM or dalt > ALTITUDE_RESIDUAL_KM:
            severity = "critical" if dist > RESIDUAL_CRIT_KM else "warning"
            anomalies.append(_make_anomaly(
                "orbital_deviation", severity, reading,
                f"{dist:.0f} km ground error and {dalt:.1f} km altitude error vs SGP4 prediction",
            ))
    elif prev is not None and ts > prev["timestamp"]:
        # No orbit model for this object: fall back to a speed-based jump check.
        dt = ts - prev["timestamp"]
        moved = ground_distance_km(lat, lon, prev["latitude"], prev["longitude"])
        max_expected = MAX_SPEED_KM_S * dt * 1.5
        if moved > max_expected:
            anomalies.append(_make_anomaly(
                "orbital_deviation", "critical", reading,
                f"Position jumped {moved:.0f} km in {dt}s (max plausible: {max_expected:.0f} km)",
            ))

    return anomalies


# ---------------------------------------------------------------------------
# WebSocket manager
# ---------------------------------------------------------------------------

class ConnectionManager:
    def __init__(self) -> None:
        self.connections: list[WebSocket] = []

    async def connect(self, ws: WebSocket) -> None:
        await ws.accept()
        self.connections.append(ws)

    def disconnect(self, ws: WebSocket) -> None:
        if ws in self.connections:
            self.connections.remove(ws)

    async def broadcast(self, message: dict) -> None:
        dead = []
        for ws in self.connections:
            try:
                await ws.send_json(message)
            except Exception:
                dead.append(ws)
        for ws in dead:
            if ws in self.connections:
                self.connections.remove(ws)


manager = ConnectionManager()


# ---------------------------------------------------------------------------
# Data polling
# ---------------------------------------------------------------------------

async def fetch_live_position() -> dict | None:
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get("http://api.open-notify.org/iss-now.json")
            resp.raise_for_status()
            data = resp.json()

            if data.get("message") != "success":
                return None

            return {
                "id": str(uuid.uuid4()),
                "timestamp": data["timestamp"],
                "latitude": float(data["iss_position"]["latitude"]),
                "longitude": float(data["iss_position"]["longitude"]),
                "altitude_km": ISS_ALTITUDE_KM + (hash(data["timestamp"]) % 100 - 50) * 0.1,
                "velocity_km_s": ISS_SPEED_KM_S + (hash(data["timestamp"] + 1) % 100 - 50) * 0.004,
                "source": "live",
                "anomaly": None,
            }
    except Exception:
        return None


def fetch_synthetic_positions() -> list[dict]:
    try:
        conn = get_db()
        ts = last_seen_db_ts["ts"]
        rows = conn.execute(
            "SELECT * FROM iss_positions WHERE timestamp > ? ORDER BY timestamp ASC LIMIT 50",
            (ts,),
        ).fetchall()
        conn.close()

        results = []
        for row in rows:
            results.append({
                "id": row["id"],
                "timestamp": row["timestamp"],
                "latitude": row["latitude"],
                "longitude": row["longitude"],
                "altitude_km": row["altitude_km"],
                "velocity_km_s": row["velocity_km_s"],
                "source": row["source"],
                "anomaly": row["anomaly"],
            })
            last_seen_db_ts["ts"] = row["timestamp"]

        return results
    except Exception:
        return []


def _sat_key(reading: dict) -> Any:
    return reading.get("norad_id", "iss")


def _record_detection(injected: bool, detected: bool) -> None:
    if injected and detected:
        detection_metrics["true_positive"] += 1
    elif injected:
        detection_metrics["false_negative"] += 1
    elif detected:
        detection_metrics["false_positive"] += 1
    else:
        detection_metrics["true_negative"] += 1


def reset_state() -> None:
    position_history.clear()
    anomaly_log.clear()
    last_reading_by_sat.clear()
    last_alert.clear()
    last_seen_db_ts["ts"] = 0
    for k in detection_metrics:
        detection_metrics[k] = 0
    stats["total_readings"] = 0
    stats["total_anomalies"] = 0
    stats["anomalies_by_type"] = {"orbital_deviation": 0, "connectivity_loss": 0, "impossible_coords": 0}


def _cooldown_ok(key: Any, atype: str, ts: int) -> bool:
    prev = last_alert.get((key, atype))
    if prev is not None and ts - prev < ALERT_COOLDOWN_S:
        return False
    last_alert[(key, atype)] = ts
    return True


def _score(reading: dict) -> list[dict]:
    """Run detection on one reading and update counters/logs (no I/O)."""
    key = _sat_key(reading)
    prev = last_reading_by_sat.get(key)
    expected = None
    if reading.get("source") != "celestrak":
        # A celestrak reading *is* the SGP4 prediction, so comparing is vacuous.
        sat = catalog.entries.get(reading.get("norad_id"))
        if sat is not None:
            expected = propagate_satellite(sat, reading["timestamp"])
    anomalies = detect_anomalies(reading, prev, expected)
    last_reading_by_sat[key] = reading

    if reading.get("source") == "celestrak":
        anomalies = [a for a in anomalies if _cooldown_ok(key, a["type"], reading["timestamp"])]
    if reading.get("source") == "synthetic":
        _record_detection(bool(reading.get("anomaly")), bool(anomalies))

    stats["total_readings"] += 1
    for a in anomalies:
        anomaly_log.append(a)
        stats["total_anomalies"] += 1
        if a["type"] in stats["anomalies_by_type"]:
            stats["anomalies_by_type"][a["type"]] += 1
    if len(anomaly_log) > MAX_ANOMALY_LOG:
        del anomaly_log[:len(anomaly_log) - MAX_ANOMALY_LOG]
    return anomalies


def _push_history(reading: dict) -> None:
    position_history.append(reading)
    if len(position_history) > MAX_HISTORY:
        del position_history[:len(position_history) - MAX_HISTORY]


def _stats_snapshot() -> dict:
    return {**stats, "source": data_source["mode"], "catalog_size": len(catalog.entries)}


async def process_reading(reading: dict) -> None:
    _push_history(reading)
    anomalies = _score(reading)
    await manager.broadcast({
        "type": "position_update",
        "reading": reading,
        "anomalies": anomalies,
        "stats": _stats_snapshot(),
    })


TRACKED_NORAD_ID = 25544  # ISS: kept in position_history / REST history


def _catalog_readings() -> list[dict]:
    """SGP4-propagate the whole catalog (CPU-bound; run in a worker thread)."""
    readings = propagate_all()
    for r in readings:
        r["id"] = str(uuid.uuid4())
        r["source"] = "celestrak"
        r["anomaly"] = None
    return readings


async def process_catalog_scan() -> None:
    """Score every catalog satellite once and broadcast a single batch."""
    readings = await run_in_threadpool(_catalog_readings)
    if not readings:
        return
    anomalies: list[dict] = []
    for r in readings:
        anomalies.extend(_score(r))
        if r["norad_id"] == TRACKED_NORAD_ID:
            _push_history(r)
    await manager.broadcast({
        "type": "position_batch",
        "readings": readings,
        "anomalies": anomalies,
        "stats": _stats_snapshot(),
    })


async def _poll_loop() -> None:
    while True:
        mode = data_source["mode"]
        stats["source"] = mode

        if mode == "celestrak":
            if should_refresh():
                await fetch_catalog()
                stats["catalog_size"] = len(catalog.entries)

            await process_catalog_scan()

            await asyncio.sleep(CELESTRAK_POLL_INTERVAL)

        elif mode == "live":
            reading = await fetch_live_position()
            if reading:
                await process_reading(reading)
            await asyncio.sleep(POLL_INTERVAL)

        else:
            if catalog.entries:
                sat = random.choice(list(catalog.entries.values()))
                base = propagate_satellite(sat)
                if base:
                    base["id"] = str(uuid.uuid4())
                    base["source"] = "synthetic"
                    base["latitude"] += random.gauss(0, 0.15)
                    base["longitude"] += random.gauss(0, 0.15)
                    base["altitude_km"] += random.gauss(0, 1.0)
                    base["velocity_km_s"] += random.gauss(0, 0.03)
                    if random.random() < 0.12:
                        kind = random.choice(["orbital_deviation", "impossible_coords", "connectivity_loss"])
                        base["anomaly"] = kind
                        if kind == "impossible_coords":
                            base["latitude"] = random.uniform(-180, 180)
                            base["longitude"] = random.uniform(-360, 360)
                        elif kind == "orbital_deviation":
                            base["latitude"] += random.choice([-1, 1]) * random.uniform(3, 10)
                            base["longitude"] += random.choice([-1, 1]) * random.uniform(3, 10)
                        else:
                            stale = last_reading_by_sat.get(sat.norad_id)
                            if stale is not None:
                                for f in ("latitude", "longitude", "altitude_km", "velocity_km_s"):
                                    base[f] = stale[f]
                            else:
                                base["anomaly"] = None  # nothing to repeat yet
                    else:
                        base["anomaly"] = None
                    await process_reading(base)
            else:
                readings = fetch_synthetic_positions()
                for r in readings:
                    await process_reading(r)
            await asyncio.sleep(POLL_INTERVAL)


# ---------------------------------------------------------------------------
# Lifespan
# ---------------------------------------------------------------------------

@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    stats["uptime_start"] = int(time.time())
    await fetch_catalog()
    stats["catalog_size"] = len(catalog.entries)
    task = asyncio.create_task(_poll_loop())
    yield
    task.cancel()


app = FastAPI(title="Satellite Anomaly Detection API", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---------------------------------------------------------------------------
# REST endpoints
# ---------------------------------------------------------------------------

def detection_metrics_summary() -> dict:
    m = detection_metrics
    tp, fp, fn = m["true_positive"], m["false_positive"], m["false_negative"]
    return {
        **m,
        "precision": round(tp / (tp + fp), 3) if tp + fp else None,
        "recall": round(tp / (tp + fn), 3) if tp + fn else None,
    }


@app.get("/api/status")
async def get_status() -> dict:
    return {
        **stats,
        "source": data_source["mode"],
        "history_length": len(position_history),
        "anomaly_log_length": len(anomaly_log),
        "catalog_size": len(catalog.entries),
        "catalog_stale": is_catalog_stale(),
        "detection_metrics": detection_metrics_summary(),
    }


@app.get("/api/positions")
async def get_positions(limit: int = 100) -> list[dict]:
    return position_history[-limit:]


@app.get("/api/anomalies")
async def get_anomalies(limit: int = 50) -> list[dict]:
    return anomaly_log[-limit:]


@app.post("/api/source/{mode}")
async def set_source(mode: str) -> dict:
    if mode not in ("celestrak", "live", "synthetic"):
        raise HTTPException(status_code=400, detail="mode must be 'celestrak', 'live', or 'synthetic'")
    data_source["mode"] = mode
    reset_state()
    stats["source"] = mode
    await manager.broadcast({"type": "source_changed", "source": mode})
    return {"source": mode}


@app.get("/api/source")
async def get_source() -> dict:
    return {"source": data_source["mode"]}


# ---------------------------------------------------------------------------
# Catalog endpoints
# ---------------------------------------------------------------------------

_cache: dict[tuple, tuple[float, Any]] = {}
_cache_locks: dict[tuple, asyncio.Lock] = {}
_CACHE_MAX_KEYS = 64


async def cached_in_thread(key: tuple, ttl: float, fn, *args) -> Any:
    """Run a CPU-bound fn in a worker thread and cache its result for ttl seconds.

    Concurrent callers for the same key share one computation.
    """
    hit = _cache.get(key)
    if hit and time.monotonic() - hit[0] < ttl:
        return hit[1]
    lock = _cache_locks.setdefault(key, asyncio.Lock())
    async with lock:
        hit = _cache.get(key)
        if hit and time.monotonic() - hit[0] < ttl:
            return hit[1]
        value = await run_in_threadpool(fn, *args)
        if len(_cache) >= _CACHE_MAX_KEYS:
            _cache.clear()
            _cache_locks.clear()
        _cache[key] = (time.monotonic(), value)
        return value


POSITIONS_TTL_S = 5.0
SCREENING_TTL_S = 15.0


@app.get("/api/catalog/search")
async def catalog_search(q: str = Query(..., min_length=1), limit: int = 50) -> list[dict]:
    if should_refresh():
        await fetch_catalog()
    return search_catalog(q, limit)


@app.get("/api/catalog/stats")
async def catalog_stats() -> dict:
    return {
        "total_objects": len(catalog.entries),
        "last_fetched": catalog.last_fetched,
        "stale": is_catalog_stale(),
        "error": catalog.fetch_error,
    }


@app.get("/api/catalog/propagate")
async def catalog_propagate(
    norad_id: int = Query(...),
) -> dict:
    sat = catalog.entries.get(norad_id)
    if not sat:
        return {"error": f"NORAD ID {norad_id} not found"}
    pos = propagate_satellite(sat)
    if pos is None:
        return {"error": "SGP4 propagation failed"}
    return pos


@app.get("/api/catalog/positions")
async def catalog_positions(limit: int = Query(200, ge=1, le=1000)) -> list[dict]:
    """Propagate all catalog satellites to current time.

    In synthetic mode, returns noisy positions with injected anomalies
    while keeping the same satellite list as CelesTrak.
    """
    if should_refresh():
        await fetch_catalog()
    if data_source["mode"] == "synthetic":
        # Random per call, so never cached.
        return await run_in_threadpool(synthetic_catalog_positions, limit)
    return await cached_in_thread(
        ("positions", catalog.last_fetched, limit), POSITIONS_TTL_S, propagate_all, None, limit
    )


@app.get("/api/screening")
async def get_screening(threshold_km: float = Query(25.0, gt=0, le=200)) -> list[dict]:
    """Find candidate close approaches."""
    if should_refresh():
        await fetch_catalog()
    return await cached_in_thread(
        ("screening", catalog.last_fetched, threshold_km),
        SCREENING_TTL_S,
        screen_conjunctions,
        None,
        threshold_km,
    )


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket) -> None:
    await manager.connect(ws)
    try:
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        manager.disconnect(ws)
