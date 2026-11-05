"""Exercise real limiter logic against a transactional in-memory Redis double."""

import asyncio
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import redis.asyncio as redis
from fastapi import HTTPException
from pydantic import ValidationError

from config import Settings, settings
from services.ml_client import MercadoLibreClient
from services.redis_rate_limiter import CombinedRateLimiter, RedisWindowRateLimiter


class MemoryRedis:
    def __init__(self):
        self.values = {}
        self.sorted_sets = {}
        self.versions = {}
        self.expiry = {}

    def pipeline(self, transaction=True):
        return MemoryPipeline(self)


class MemoryPipeline:
    def __init__(self, store):
        self.store = store
        self.watched = {}
        self.commands = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def watch(self, *keys):
        self.watched = {key: self.store.versions.get(key, 0) for key in keys}
        await asyncio.sleep(0)

    async def get(self, key):
        await asyncio.sleep(0)
        return self.store.values.get(key)

    async def zcount(self, key, low, high):
        await asyncio.sleep(0)
        return sum(float(low) <= score <= float(high) for score in self.store.sorted_sets.get(key, {}).values())

    async def zrangebyscore(self, key, low, high, start, num, withscores):
        return sorted((entry for entry in self.store.sorted_sets.get(key, {}).items()
                       if float(low) <= entry[1] <= float(high)), key=lambda entry: entry[1])[start:start + num]

    async def reset(self):
        self.watched = {}

    def multi(self):
        pass

    def set(self, key, value, ex):
        self.commands.append(("set", key, value, ex))

    def zadd(self, key, values):
        self.commands.append(("zadd", key, values))

    def zremrangebyscore(self, key, low, high):
        self.commands.append(("zrem", key, low, high))

    def expire(self, key, seconds):
        self.commands.append(("expire", key, seconds))

    async def execute(self):
        await asyncio.sleep(0)
        if any(self.store.versions.get(key, 0) != version for key, version in self.watched.items()):
            raise redis.WatchError()
        for command, key, *args in self.commands:
            if command == "set":
                self.store.values[key] = args[0]
                self.store.expiry[key] = time.time() + args[1]
            elif command == "zadd":
                self.store.sorted_sets.setdefault(key, {}).update(args[0])
            elif command == "zrem":
                self.store.sorted_sets[key] = {
                    member: score for member, score in self.store.sorted_sets.get(key, {}).items()
                    if not float(args[0]) <= score <= float(args[1])
                }
            elif command == "expire":
                self.store.expiry[key] = time.time() + args[0]
            self.store.versions[key] = self.store.versions.get(key, 0) + 1


def limiter(store, namespace, rate, *, maximum=100):
    result = RedisWindowRateLimiter("redis://localhost:6379/0", namespace, rate,
                                    max_requests_per_window=maximum, window_seconds=1)
    result.client = store
    return result


class AtomicBudgetTests(unittest.IsolatedAsyncioTestCase):
    async def test_waiting_on_global_budget_does_not_release_endpoint_burst(self):
        store = MemoryRedis()
        endpoint = limiter(store, "endpoint", 5)
        shared = limiter(store, "global", 20)
        # Several endpoint permits used to accumulate during this global pause.
        store.values[shared._next_allowed_key] = str(time.time() + 0.7)
        peers = [CombinedRateLimiter(limiter(store, "endpoint", 5), shared) for _ in range(8)]
        departures = []

        async def send(peer):
            await peer.acquire()
            departures.append(time.time())

        await asyncio.wait_for(asyncio.gather(*(send(peer) for peer in peers)), timeout=10)
        self.assertEqual(len(departures), 8)
        self.assertTrue(all(b - a >= 0.19 for a, b in zip(departures, departures[1:])), departures)
        self.assertAlmostEqual(float(store.values[endpoint._next_allowed_key]) - departures[-1], 0.2, delta=0.03)

    async def test_concurrent_workers_respect_sliding_window(self):
        store = MemoryRedis()
        peers = [CombinedRateLimiter(limiter(store, "endpoint", 100, maximum=3),
                                     limiter(store, "global", 100)) for _ in range(8)]
        departures = []

        async def send(peer):
            await peer.acquire()
            departures.append(time.time())

        await asyncio.wait_for(asyncio.gather(*(send(peer) for peer in peers)), timeout=10)
        for start in departures:
            self.assertLessEqual(sum(start <= stamp < start + 0.99 for stamp in departures), 3)

    async def test_cancelled_wait_never_spends_the_other_budget(self):
        store = MemoryRedis()
        endpoint = limiter(store, "endpoint", 5)
        shared = limiter(store, "global", 20)
        store.values[shared._next_allowed_key] = str(time.time() + 100)
        pending = asyncio.create_task(CombinedRateLimiter(endpoint, shared).acquire())
        await asyncio.sleep(0.02)
        pending.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await pending
        self.assertNotIn(endpoint._next_allowed_key, store.values)
        self.assertNotIn(endpoint._window_key, store.sorted_sets)

    async def test_shorter_penalty_preserves_longer_retry_after_expiry(self):
        store = MemoryRedis()
        shared = limiter(store, "global", 20)
        now = time.time()
        store.values[shared._next_allowed_key] = str(now + 120)
        await shared.penalize(10)
        self.assertGreaterEqual(store.expiry[shared._next_allowed_key], now + 120)
        self.assertAlmostEqual(float(store.values[shared._next_allowed_key]), now + 120, places=5)

    async def test_redis_failure_does_not_admit_unlimited_requests(self):
        store = MemoryRedis()
        shared = limiter(store, "global", 20)
        with patch.object(MemoryPipeline, "watch", new=AsyncMock(side_effect=redis.ConnectionError("offline"))):
            with self.assertRaises(redis.ConnectionError):
                await shared.acquire()
        self.assertFalse(store.values)


class ClientResponseTests(unittest.IsolatedAsyncioTestCase):
    async def test_503_retry_after_is_not_capped_at_local_backoff_maximum(self):
        responses = [httpx.Response(503, headers={"Retry-After": "120"}), httpx.Response(200, json={"ok": True})]
        client = MercadoLibreClient()
        client.client = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: responses.pop(0)))
        metrics = SimpleNamespace(ml_requests=0, ml_retries=0, ml_http_errors=0,
                                  ml_limiter_wait_seconds=0.0, ml_http_seconds=0.0)
        gate = SimpleNamespace(acquire=AsyncMock())
        try:
            with (patch("services.ml_client.asyncio.sleep", new=AsyncMock()) as sleep,
                  patch("services.ml_client.random.uniform", return_value=0),
                  patch("services.ml_client.time.monotonic", side_effect=range(8)),
                  patch.object(settings, "ml_retry_attempts", 2)):
                response = await client.request("GET", "/items/test", access_token="test", rate_limiter=gate, metrics=metrics)
            self.assertTrue(response["ok"])
            sleep.assert_awaited_once_with(120)
            self.assertEqual(gate.acquire.await_count, 2)
            self.assertEqual(metrics.ml_retries, 1)
            self.assertEqual(metrics.ml_limiter_wait_seconds, 2)
            self.assertEqual(metrics.ml_http_seconds, 2)
        finally:
            await client.client.aclose()

    async def test_invalid_count_is_technical_failure_never_a_negative_cache_entry(self):
        client = MercadoLibreClient()
        for payload in ({}, {"count": None}, {"count": True}, {"count": -1}, {"count": 1.5},
                        {"count": "invalid"}, {"count": "-1"}, [], None):
            with self.subTest(payload=payload):
                client.request = AsyncMock(return_value=payload)
                with self.assertRaises(HTTPException) as failure:
                    await client.count_vehicle_family_products()
                self.assertEqual(failure.exception.status_code, 502)
        for value in (0, 201, "0", " 200 "):
            client.request = AsyncMock(return_value={"count": value})
            self.assertEqual(await client.count_vehicle_family_products(), int(value))


class OfficialBudgetConfigurationTests(unittest.TestCase):
    def test_overrides_cannot_exceed_100_requests_per_minute(self):
        for name, value in (("ml_compatibility_write_requests_per_second", 2),
                            ("ml_compatibility_max_requests_per_window", 101),
                            ("ml_compatibility_window_seconds", 59)):
            with self.subTest(name=name), self.assertRaises(ValidationError):
                Settings(_env_file=None, **{name: value})
        config = Settings(_env_file=None, ml_compatibility_write_requests_per_second=1,
                          ml_compatibility_max_requests_per_window=90,
                          ml_compatibility_window_seconds=120)
        self.assertEqual(config.ml_compatibility_max_requests_per_window, 90)


if __name__ == "__main__":
    unittest.main()
