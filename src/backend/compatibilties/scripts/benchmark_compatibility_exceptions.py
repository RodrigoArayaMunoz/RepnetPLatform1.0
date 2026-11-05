"""Offline, stateful comparison for reporting compatibility exceptions.

Uses the real job and HTTP client with MockTransport. No external API or
Supabase traffic is allowed. Local elapsed times are not production estimates.
Use --baseline-ref COMMIT to load the previous service and HTTP client.
Use --rate-scale 5 for real Redis limiter logic with an accelerated clock and
a transactional Redis double; the simulated API enforces 100 writes/60 sec.
"""
import argparse
import asyncio
import gc
import json
import logging
import re
import statistics
import subprocess
import sys
import tempfile
import time
import tracemalloc
from collections import Counter, deque
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import AsyncMock, patch

BACKEND = Path(__file__).resolve().parents[1]
WORKSPACE = BACKEND.parents[2]
sys.path.insert(0, str(BACKEND))

import httpx
from openpyxl import Workbook


def fixtures():
    unique = [f"MLC{i}" for i in range(1, 121)]
    return {"unique": unique, "duplicates": unique * 5,
            "invalid": unique[:40] + ["invalid"] * 40 + [None] * 20,
            "existing": unique, "lost_response": unique,
            "shared_workers": unique * 2}


def write_excel(path, ids):
    book = Workbook()
    book.active.title = "Excepciones"
    book.active.append(["MLC", "unused"])
    for item in ids:
        book.active.append([item, "preserve empty rows"])
    book.save(path)
    book.close()


async def run_scenario(name, ids, args):
    from config import settings
    from services import compatibility_exception_service as service
    from services.ml_client import ml_client
    from services.redis_rate_limiter import CombinedRateLimiter, RedisWindowRateLimiter
    from tests.test_compatibility_rate_limits import MemoryRedis

    real_sleep = asyncio.sleep
    real_perf = time.perf_counter
    clock_start, epoch = real_perf(), time.time()
    rate_scale = args.rate_scale
    def now():
        return epoch + (real_perf() - clock_start) * (rate_scale or 1)
    async def controlled_sleep(seconds):
        await real_sleep(seconds / rate_scale if rate_scale else 0)

    store = MemoryRedis()
    def gate(namespace, rate, limit=None):
        limiter = RedisWindowRateLimiter("redis://localhost:6379/0", namespace, rate,
                                        max_requests_per_window=limit, window_seconds=60 if limit else None)
        limiter.client = store
        return limiter
    write_gate = CombinedRateLimiter(gate("ml:compatibility", 100 / 60, 100), gate("ml:write:global", 4, 240))
    read_gate = CombinedRateLimiter(gate("ml:compatibility", 100 / 60, 100), gate("ml:read", 0.8))
    if not rate_scale:
        write_gate.acquire = AsyncMock()
        read_gate.acquire = AsyncMock()
    initial = set(ids) if name == "existing" else set()
    applied = set(initial)
    calls, statuses, unapproved_http = Counter(), Counter(), []
    window = deque()
    max_window = 0
    committed_lost = set()
    posts_per_item = Counter()

    async def respond(request):
        nonlocal max_window
        assert request.url.host == "api.mercadolibre.com"
        assert request.url.path.endswith("/compatibilities/exception")
        item = request.url.path.split("/")[2]
        calls[request.method] += 1
        if args.latency_ms:
            await real_sleep(args.latency_ms / 1000)
        if rate_scale:
            stamp = now()
            while window and window[0] <= stamp - 60:
                window.popleft()
            window.append(stamp)
            max_window = max(max_window, len(window))
            if len(window) > 100:
                statuses[429] += 1
                return httpx.Response(429, json={}, headers={"Retry-After": "60"})
        if request.method == "GET":
            statuses[200] += 1
            return httpx.Response(200, json={"has_exception": item in applied})
        assert request.method == "POST"
        posts_per_item[item] += 1
        body = json.loads(request.content)
        assert 1 <= len(body["comment"]) <= 255
        if not re.fullmatch(r"MLC\d+", item):
            statuses[404] += 1
            return httpx.Response(404, json={"message": "Invalid listing"})
        if item in applied:
            statuses[400] += 1
            return httpx.Response(400, json={"message": "item has existing compatibilities exception"})
        applied.add(item)
        if name == "lost_response" and int(item[3:]) % 10 == 0 and item not in committed_lost:
            committed_lost.add(item)
            raise httpx.ReadTimeout("Injected response lost after commit")
        statuses[200] += 1
        return httpx.Response(200)

    transport_client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    original_send = httpx.AsyncClient.send
    async def protected_send(client, request, *send_args, **send_kwargs):
        if client is not transport_client:
            unapproved_http.append("external")
            raise AssertionError("Unexpected external HTTP")
        return await original_send(client, request, *send_args, **send_kwargs)
    def protected_sync(*unused, **kwargs):
        unapproved_http.append("external")
        raise AssertionError("Unexpected synchronous HTTP")

    try:
        with tempfile.TemporaryDirectory() as folder, ExitStack() as stack:
            # The old pandas fallback can leave workbook cycles awaiting GC.
            # Release them before Windows removes the temporary fixture.
            stack.callback(gc.collect)
            path = Path(folder, "input.xlsx")
            write_excel(path, ids)
            for key, value in {"upload_dir": folder, "compatibility_chunk_size": 50,
                               "compatibility_exception_chunk_pause_seconds": 0,
                               "compatibility_max_concurrency": 4, "ml_retry_attempts": 3}.items():
                stack.enter_context(patch.object(settings, key, value))
            stack.enter_context(patch.object(ml_client, "client", transport_client))
            stack.enter_context(patch.object(ml_client, "get_valid_token", new=AsyncMock(return_value="simulation")))
            progress = stack.enter_context(patch.object(service.JobStore, "update"))
            stack.enter_context(patch.object(service, "COMPATIBILITY_EXCEPTION_WRITE_RATE_LIMITER", write_gate))
            if hasattr(service, "READ_RATE_LIMITER"):
                stack.enter_context(patch.object(service, "READ_RATE_LIMITER", read_gate))
            if hasattr(service, "EXCEPTION_VERIFICATION_RATE_LIMITER"):
                stack.enter_context(patch.object(service, "EXCEPTION_VERIFICATION_RATE_LIMITER", read_gate))
            stack.enter_context(patch.object(httpx.AsyncClient, "send", new=protected_send))
            stack.enter_context(patch.object(httpx.Client, "send", new=protected_sync))
            stack.enter_context(patch("asyncio.sleep", side_effect=controlled_sleep))
            if rate_scale:
                stack.enter_context(patch("services.redis_rate_limiter.time.time", side_effect=now))
            started = real_perf()
            if name == "shared_workers":
                outcomes = await asyncio.gather(
                    service.process_compatibility_exceptions_job("job1", "123", str(path)),
                    service.process_compatibility_exceptions_job("job2", "123", str(path)),
                )
            else:
                outcomes = [await service.process_compatibility_exceptions_job("job", "123", str(path))]
            elapsed = real_perf() - started
            assert not unapproved_http
            expected = {item for item in ids if item and re.fullmatch(r"MLC\d+", item)}
            assert applied == expected | initial, "Wrong final exceptions"
            successes = errors = retries = 0
            for outcome in outcomes:
                assert len(outcome["results"]) == len(ids)
                for index, (item, result) in enumerate(zip(ids, outcome["results"])):
                    assert result["original_row_index"] == index
                    if item in expected:
                        assert result["item_id"] == item
                        if not args.baseline_ref:
                            assert result["ok"], result
                    else:
                        assert not result["ok"]
                    assert result["results"][0]["original_row_index"] == index
                successes += outcome["summary"]["success_count"]
                errors += outcome["summary"]["error_count"]
                retries += outcome["summary"]["metrics"]["ml_retries"]
            if not args.baseline_ref and name != "shared_workers":
                assert max(posts_per_item.values(), default=0) <= 1
            assert statuses[429] == 0, "Shared quota exceeded in simulation"
            return {"scenario": name, "rows_per_job": len(ids), "jobs": len(outcomes),
                    "unique_valid_items": len(expected), "success_rows": successes, "error_rows": errors,
                    "requests": sum(calls.values()), "post_requests": calls["POST"], "get_requests": calls["GET"],
                    "http_400": statuses[400], "http_404": statuses[404], "http_429": statuses[429],
                    "retries": retries, "verified_exceptions": len(applied),
                    "local_elapsed_seconds": round(elapsed, 6),
                    "simulated_elapsed_seconds": round(elapsed * rate_scale, 3) if rate_scale else None,
                    "maximum_requests_in_60_seconds": max_window if rate_scale else None,
                    "supabase_http_requests_in_job": 0, "job_progress_updates": progress.call_count}
    finally:
        await transport_client.aclose()


def reader_benchmark(count=10000):
    from services.compatibility_exception_service import load_compatibility_exception_rows
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder, "reader.xlsx")
        write_excel(path, [f"MLC{i}" for i in range(count)])
        tracemalloc.start()
        started = time.perf_counter()
        loaded = load_compatibility_exception_rows(str(path))
        elapsed = time.perf_counter() - started
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        assert len(loaded) == count
        gc.collect()
        return {"rows": count, "elapsed_seconds": round(elapsed, 3), "peak_python_bytes": peak}


async def benchmark(args):
    selected = args.scenario or ["unique", "duplicates", "invalid", "existing", "lost_response"]
    reports = []
    for name in selected:
        runs = [await run_scenario(name, fixtures()[name], args) for _ in range(args.repeat)]
        result = dict(runs[-1])
        result["local_elapsed_samples"] = [r["local_elapsed_seconds"] for r in runs]
        result["local_elapsed_seconds"] = statistics.median(result["local_elapsed_samples"])
        reports.append(result)
    return {"baseline_ref": args.baseline_ref, "mode": "offline simulated API and Redis",
            "rate_clock_scale": args.rate_scale, "synthetic_latency_ms": args.latency_ms,
            "repeat": args.repeat, "scenarios": reports,
            "reader": reader_benchmark() if args.reader else None,
            "limitations": ["No live Mercado Libre or Supabase measurements.",
                "Without rate-scale, admission is mocked and only local execution is timed.",
                "Existing exceptions and ambiguous writes require verification; this can add reads.",
                "Supabase count excludes initial token acquisition, upload and queue/final database state."]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline-ref")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--latency-ms", type=float, default=2)
    parser.add_argument("--rate-scale", type=float, default=0)
    parser.add_argument("--reader", action="store_true")
    parser.add_argument("--scenario", action="append", choices=list(fixtures()))
    args = parser.parse_args()
    if args.repeat < 1 or args.latency_ms < 0 or args.rate_scale < 0:
        parser.error("repeat must be positive; latency and scale cannot be negative")
    logging.disable(logging.CRITICAL)
    with tempfile.TemporaryDirectory() as temporary:
        if args.baseline_ref:
            import services
            snapshot = Path(temporary)
            for module in ("compatibility_exception_service", "ml_client"):
                data = subprocess.check_output(["git", "show", f"{args.baseline_ref}:src/backend/compatibilties/services/{module}.py"], cwd=WORKSPACE)
                (snapshot / f"{module}.py").write_bytes(data)
            services.__path__ = [str(snapshot), *services.__path__]
        report = asyncio.run(benchmark(args))
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
