import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "api"))

import main  # noqa: E402
from main import detect_anomalies, ground_distance_km  # noqa: E402


def reading(ts=1000, lat=10.0, lon=20.0, alt=408.0, vel=7.66, **kw):
    return {"id": "r", "timestamp": ts, "latitude": lat, "longitude": lon,
            "altitude_km": alt, "velocity_km_s": vel, "norad_id": 1, "name": "T", **kw}


def types(anoms):
    return {a["type"] for a in anoms}


def test_normal_reading_is_clean():
    exp = reading()
    assert detect_anomalies(reading(lat=10.1), reading(ts=970), exp) == []


def test_impossible_values_flagged():
    assert types(detect_anomalies(reading(lat=120))) == {"impossible_coords"}
    assert types(detect_anomalies(reading(lon=-200))) == {"impossible_coords"}
    assert types(detect_anomalies(reading(alt=-5))) == {"impossible_coords"}
    assert types(detect_anomalies(reading(vel=25))) == {"impossible_coords"}


def test_geo_satellite_is_not_flagged():
    # GEO: ~35,786 km altitude at ~3.07 km/s was a false positive with ISS-only limits.
    assert detect_anomalies(reading(alt=35786, vel=3.07), None, reading(alt=35786, vel=3.07)) == []


def test_stale_position_is_connectivity_loss():
    prev = reading(ts=970)
    out = detect_anomalies(reading(ts=1000), prev, reading(ts=1000))
    assert types(out) == {"connectivity_loss"}


def test_same_timestamp_is_not_connectivity_loss():
    prev = reading(ts=1000)
    assert detect_anomalies(reading(ts=1000), prev, reading(ts=1000)) == []


def test_residual_vs_sgp4_flags_deviation_with_severity():
    exp = reading()
    warn = detect_anomalies(reading(lat=12.0), None, exp)       # ~222 km
    crit = detect_anomalies(reading(lat=18.0), None, exp)       # ~890 km
    assert types(warn) == {"orbital_deviation"} and warn[0]["severity"] == "warning"
    assert crit[0]["severity"] == "critical"


def test_altitude_residual_flagged():
    out = detect_anomalies(reading(alt=470.0), None, reading())
    assert types(out) == {"orbital_deviation"}


def test_fallback_jump_check_without_model():
    prev = reading(ts=1000)
    assert detect_anomalies(reading(ts=1030, lat=10.5), prev, None) == []
    assert types(detect_anomalies(reading(ts=1030, lat=60.0), prev, None)) == {"orbital_deviation"}


def test_ground_distance():
    assert ground_distance_km(0, 0, 0, 0) == 0
    assert abs(ground_distance_km(0, 0, 0, 90) - 10007.5) < 5


def test_history_is_tracked_per_satellite():
    import asyncio
    main.reset_state()

    async def run():
        # Two different satellites far apart; alternating must not raise alerts.
        for ts in (1000, 1030, 1060):
            await main.process_reading(reading(ts=ts, norad_id=1, lat=10.0 + ts / 1000, lon=0.0, source="x"))
            await main.process_reading(reading(ts=ts, norad_id=2, lat=-60.0, lon=100.0 + ts / 1000, source="x"))

    asyncio.run(run())
    assert main.stats["total_anomalies"] == 0
