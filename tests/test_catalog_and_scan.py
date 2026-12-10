import asyncio
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "api"))

import catalog as C  # noqa: E402
import main  # noqa: E402

ISS_OMM = {
    "OBJECT_NAME": "ISS", "OBJECT_ID": "1998-067A", "EPOCH": "2024-01-01T12:00:00.000000",
    "MEAN_MOTION": 15.4956, "ECCENTRICITY": 0.0006317, "INCLINATION": 51.64,
    "RA_OF_ASC_NODE": 208.9163, "ARG_OF_PERICENTER": 69.9862, "MEAN_ANOMALY": 25.2906,
    "EPHEMERIS_TYPE": 0, "CLASSIFICATION_TYPE": "U", "NORAD_CAT_ID": 25544,
    "ELEMENT_SET_NO": 999, "REV_AT_EPOCH": 1, "BSTAR": 0.0001,
    "MEAN_MOTION_DOT": 0.0001, "MEAN_MOTION_DDOT": 0,
}


def omm(norad, anomaly=0.0):
    return {**ISS_OMM, "NORAD_CAT_ID": norad, "OBJECT_NAME": f"S{norad}",
            "MEAN_ANOMALY": (25.0 + anomaly) % 360}


def reset_catalog():
    C.catalog.entries = {}
    C.catalog.last_fetched = 0.0
    C.catalog.fetch_error = None
    C.catalog.fetching = False
    C.catalog.consecutive_failures = 0
    C.catalog.next_retry = 0.0


def fake_groups(monkeypatch, per_group):
    """per_group: {group: list | Exception}"""
    async def fake(_client, group):
        r = per_group[group]
        if isinstance(r, Exception):
            raise r
        return r
    monkeypatch.setattr(C, "_fetch_group", fake)


def test_fetch_loads_all_groups_in_parallel(monkeypatch):
    reset_catalog()
    started = []

    async def fake(_client, group):
        started.append(group)
        await asyncio.sleep(0.05)
        return [omm(100 + C.CELESTRAK_GROUPS.index(group))]

    monkeypatch.setattr(C, "_fetch_group", fake)
    t = time.monotonic()
    asyncio.run(C.fetch_catalog())
    assert time.monotonic() - t < 0.15  # 4 x 0.05s sequentially would be 0.2s
    assert len(C.catalog.entries) == 4 and C.catalog.fetch_error is None


def test_failed_refresh_keeps_last_good_catalog_and_backs_off(monkeypatch):
    reset_catalog()
    fake_groups(monkeypatch, {g: [omm(200 + i)] for i, g in enumerate(C.CELESTRAK_GROUPS)})
    asyncio.run(C.fetch_catalog())
    good = dict(C.catalog.entries)
    assert len(good) == 4

    C.catalog.last_fetched = 0  # make it stale
    groups = list(C.CELESTRAK_GROUPS)
    fake_groups(monkeypatch, {**{g: [omm(300)] for g in groups}, groups[0]: RuntimeError("boom")})
    asyncio.run(C.fetch_catalog())
    assert C.catalog.entries == good                      # not replaced by a partial one
    assert "boom" in C.catalog.fetch_error
    assert C.catalog.consecutive_failures == 1
    assert not C.should_refresh()                         # backing off
    C.catalog.next_retry = time.time() - 1
    assert C.should_refresh()


def test_backoff_grows_and_is_capped():
    reset_catalog()
    delays = []
    for _ in range(8):
        C._record_failure("x")
        delays.append(C.catalog.next_retry - time.time())
    assert delays[0] < 31 and delays[1] > 55
    assert max(delays) <= C.RETRY_MAX_DELAY + 1


def test_cached_in_thread_shares_and_expires():
    main._cache.clear()
    calls = []

    def work(x):
        calls.append(x)
        return x * 2

    async def run():
        r = await asyncio.gather(*(main.cached_in_thread(("k",), 60, work, 21) for _ in range(5)))
        return r

    assert asyncio.run(run()) == [42] * 5
    assert calls == [21]
    main._cache[("k",)] = (time.monotonic() - 100, 0)     # expired
    assert asyncio.run(main.cached_in_thread(("k",), 60, work, 21)) == 42
    assert len(calls) == 2


def test_scan_scores_every_satellite_and_broadcasts_one_batch(monkeypatch):
    reset_catalog()
    main.reset_state()
    main.position_history.clear()
    fake_groups(monkeypatch, {g: [] for g in C.CELESTRAK_GROUPS})
    C.catalog.entries = C._build_entries([omm(25544)] + [omm(1000 + i, i * 7) for i in range(30)])
    main.catalog = C.catalog
    sent = []

    async def capture(msg):
        sent.append(msg)

    monkeypatch.setattr(main.manager, "broadcast", capture)
    now = time.time()
    clock = [now]
    monkeypatch.setattr(C.time, "time", lambda: clock[0])
    for _ in range(3):
        asyncio.run(main.process_catalog_scan())
        clock[0] += 30

    assert len(sent) == 3 and all(m["type"] == "position_batch" for m in sent)
    assert len(sent[0]["readings"]) == 31
    assert main.stats["total_readings"] == 93
    assert main.stats["total_anomalies"] == 0
    assert all(p["norad_id"] == 25544 for p in main.position_history)  # only ISS kept in history


def test_alert_cooldown_suppresses_repeats():
    main.reset_state()
    bad = {"id": "x", "timestamp": 1000, "latitude": 0.0, "longitude": 0.0, "altitude_km": 5.0,
           "velocity_km_s": 7.6, "norad_id": 7, "name": "DECAYING", "source": "celestrak"}
    assert len(main._score(bad)) == 1
    assert main._score({**bad, "timestamp": 1030}) == []          # inside cooldown
    assert len(main._score({**bad, "timestamp": 1000 + main.ALERT_COOLDOWN_S + 1})) == 1
