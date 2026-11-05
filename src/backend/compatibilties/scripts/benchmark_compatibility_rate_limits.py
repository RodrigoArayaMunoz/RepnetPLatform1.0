"""Local HTTP/Redis simulation; never calls Mercado Libre or Supabase.

Compares a Git revision's limiter to the working-tree implementation. The
simulated API rejects traffic over 100 requests in any 60-second window.
Workers share the app budget and global budget; time acceleration is configurable.
"""

import argparse
import asyncio
import json
import logging
import subprocess
import sys
import time
import types
from collections import deque
from pathlib import Path
from unittest.mock import patch

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

import httpx
from fastapi import HTTPException

from config import settings
from services import redis_rate_limiter as current
from services.compatibility_service import JobMetrics
from services.ml_client import MercadoLibreClient
from tests.test_compatibility_rate_limits import MemoryRedis


async def measure(module, *, requests=140, workers=2, scale=30):
    store = MemoryRedis()
    real_sleep = asyncio.sleep
    clock_start = time.perf_counter()
    wall_start = time.time()

    def virtual_time():
        return wall_start + (time.perf_counter() - clock_start) * scale

    async def accelerated_sleep(seconds):
        await real_sleep(seconds / scale)

    def gate(namespace, rate, maximum):
        limiter = module.RedisWindowRateLimiter("redis://localhost:6379/0", namespace, rate,
                                                max_requests_per_window=maximum, window_seconds=60)
        limiter.client = store
        return limiter

    peers = [module.CombinedRateLimiter(gate("compatibility", 100 / 60, 100),
                                       gate("global", 240 / 60, 240)) for _ in range(workers)]
    # Existing app traffic keeps the global limiter busy while workers queue.
    store.values[peers[0].limiters[1]._next_allowed_key] = str(wall_start + 10)
    window = deque()
    arrivals = []
    statuses = {200: 0, 429: 0}
    maximum_window = 0

    def respond(request):
        nonlocal maximum_window
        now = virtual_time()
        arrivals.append(now)
        while window and window[0] <= now - 60:
            window.popleft()
        window.append(now)
        maximum_window = max(maximum_window, len(window))
        code = 429 if len(window) > 100 else 200
        statuses[code] += 1
        return httpx.Response(code, json={"created_compatibilities_count": 1} if code == 200 else {"message": "simulated app quota"},
                              headers={"Retry-After": "60"} if code == 429 else {})

    client = MercadoLibreClient()
    client.client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    metrics = JobMetrics()

    async def worker(index, limiter):
        for number in range(index, requests, workers):
            try:
                await client.request("POST", "/user-products/SIMULATED/compatibilities", access_token="simulation",
                                     json_body={"products": []}, rate_limiter=limiter, metrics=metrics)
            except HTTPException as exc:
                if exc.status_code != 429:
                    raise

    try:
        with (patch("services.redis_rate_limiter.time.time", side_effect=virtual_time),
              patch("asyncio.sleep", side_effect=accelerated_sleep),
              patch.object(settings, "ml_retry_attempts", 1)):
            await asyncio.gather(*(worker(index, limiter) for index, limiter in enumerate(peers)))
    finally:
        await client.client.aclose()
    elapsed = time.perf_counter() - clock_start
    return {"requests": len(arrivals), "workers": workers, "successes": statuses[200],
            "http_429": statuses[429], "retries": metrics.ml_retries,
            "maximum_requests_in_60_seconds": maximum_window,
            "minimum_request_spacing_seconds": round(min(b - a for a, b in zip(arrivals, arrivals[1:])), 4),
            "simulated_elapsed_seconds": round(elapsed * scale, 3),
            "wall_elapsed_seconds": round(elapsed, 3)}


async def main(output, workers, scale, baseline_ref):
    logging.getLogger("services.ml_client").setLevel(logging.ERROR)
    previous = types.ModuleType("previous_redis_rate_limiter")
    baseline_commit = subprocess.check_output(["git", "rev-parse", baseline_ref], cwd=BACKEND, text=True).strip()
    source = subprocess.check_output(["git", "show", f"{baseline_commit}:src/backend/compatibilties/services/redis_rate_limiter.py"], cwd=BACKEND, text=True)
    exec(compile(source, "previous_redis_rate_limiter.py", "exec"), previous.__dict__)
    result = {"kind": "local simulation, not live Mercado Libre", "clock_acceleration": scale,
              "baseline_ref": baseline_commit,
              "api_window_seconds": 60, "api_maximum": 100,
              "baseline": await measure(previous, workers=workers, scale=scale),
              "optimized": await measure(current, workers=workers, scale=scale)}
    if output:
        Path(output).parent.mkdir(parents=True, exist_ok=True)
        Path(output).write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, indent=2))
    if result["optimized"]["http_429"] or result["optimized"]["maximum_requests_in_60_seconds"] > 100:
        raise SystemExit("The optimized limiter exceeded the simulated quota")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output")
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--scale", type=float, default=30)
    parser.add_argument("--baseline-ref", default="HEAD")
    args = parser.parse_args()
    if args.workers < 1 or args.scale <= 0:
        parser.error("workers and scale must be positive")
    asyncio.run(main(args.output, args.workers, args.scale, args.baseline_ref))
