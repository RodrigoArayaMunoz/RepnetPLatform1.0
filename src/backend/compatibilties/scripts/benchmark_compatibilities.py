"""Offline benchmark of the production compatibility pipeline.

The API double is stateful, validates batch limits and preserves notes/positions.
No credentials, external requests, Redis server or Supabase instance are used.
Wall time measures local code with configurable synthetic API latency, NOT ML
latency. Quota budgets are mathematical lower bounds, NOT completion estimates.

Run from any directory with the project's Python environment::

    python src/backend/compatibilties/scripts/benchmark_compatibilities.py --output report.json
    python src/backend/compatibilties/scripts/benchmark_compatibilities.py --baseline-ref COMMIT --output baseline.json

Baseline mode loads the five changed pipeline modules from a Git revision;
unchanged dependencies and configuration come from the current checkout.
"""
from __future__ import annotations

import argparse
import asyncio
import copy
import hashlib
import json
import logging
import statistics
import subprocess
import sys
import tempfile
import time
from collections import Counter, defaultdict
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

BACKEND = Path(__file__).resolve().parents[1]
WORKSPACE = BACKEND.parents[2]
sys.path.insert(0, str(BACKEND))

BASELINE_MODULES = (
    "compatibility_service", "compatibility_family_cache", "compatibility_batch_service",
    "compatibility_copy_service", "compatibility_orchestrator_service",
)
ATTRIBUTE_COLUMNS = {
    "BRAND": "MARCA", "CAR_AND_VAN_MODEL": "MODELO", "YEAR": "AÑO",
    "CAR_AND_VAN_SUBMODEL": "VERSION", "CAR_AND_VAN_ENGINE": "CILINDRADA",
    "TRANSMISSION_CONTROL_TYPE": "TRANSMISION",
}
NOTE = "DEBES CONSULTAR OBLIGATORIAMENTE CON CHASIS Y CARACTERISTICAS DEL VEHICULO PARA CORROBORAR APLICACION"


def excel_row(item: str, version: str, *, side: str = "IZQUIERDA/DERECHA") -> dict:
    return {
        "ASOCIACION ML": item, "MARCA": "Kia", "MODELO": "Cerato", "AÑO": 2013,
        "VERSION": version, "CILINDRADA": "1.6L L4 Gasolina", "TRANSMISION": "Manual",
        "FAMILIA": "MLC-VEHICLE_SHOCK_ABSORBERS",
        "DELANTERA/TRASERA/CONDUCTOR/ACOMPAÑANTE": "DELANTERA", "IZQUIERDA/DERECHA": side,
    }


def fixtures(scale: int = 1) -> dict[str, list[dict]]:
    # Interleaving ensures the actual orchestrator must retain every item/row mapping.
    return {
        "copy_small": [excel_row(f"MLC{item}", f"EX{family}")
                       for family in range(3) for item in range(1, 40 * scale + 1)],
        "copy_large": [excel_row(f"MLC{item}", f"EX{family}")
                       for family in range(100) for item in range(1, 20 * scale + 1)],
        "repeated_missing": [excel_row(f"MLC{item}", "Missing")
                             for item in range(1, 300 * scale + 1)],
        "mixed": [excel_row(f"MLC{item}", version)
                  for version in [*(f"EX{family}" for family in range(8)), "Missing", "Broad"]
                  for item in range(1, 100 * scale + 1)],
        "batch_product_limit": [excel_row(f"MLC{item}", f"Many{family}")
                                for family in range(11) for item in range(1, 20 * scale + 1)],
        "resume": [excel_row(f"MLC{item}", f"EX{family}")
                   for family in range(3) for item in range(1, 40 * scale + 1)],
    }


def positions(restrictions: list) -> set[tuple[str, ...]]:
    return {tuple(sorted(value["value_id"] for value in combination["values"]))
            for restriction in restrictions for combination in restriction["attribute_values"]}


class StatefulAPI:
    """Catalog and seller compatibilities double; unknown routes fail closed."""

    def __init__(self, rows: list[dict], latency_seconds: float = 0):
        self.calls: list[dict] = []
        self.listings: dict[str, dict] = {}
        self.catalog = {attribute: sorted({str(row[column]) for row in rows})
                        for attribute, column in ATTRIBUTE_COLUMNS.items()}
        self.latency_seconds = latency_seconds
        self.request_bytes = 0
        self.response_bytes = 0

    @staticmethod
    def values(attributes: list[dict]) -> dict[str, str]:
        return {attribute["id"]: str(attribute.get("value_name") or attribute.get("value_id", "")).removeprefix("id:")
                for attribute in attributes}

    @classmethod
    def count(cls, attributes: list[dict]) -> int:
        version = cls.values(attributes).get("CAR_AND_VAN_SUBMODEL", "")
        return 0 if version == "Missing" else 201 if version == "Broad" else 30 if version.startswith("Many") else 1

    @classmethod
    def product_ids(cls, attributes: list[dict]) -> list[str]:
        key = hashlib.sha256(json.dumps(cls.values(attributes), sort_keys=True).encode()).hexdigest()[:16]
        return [f"{key}:{index}" for index in range(cls.count(attributes))]

    @staticmethod
    def item(item_id: str) -> dict:
        return {"id": item_id, "category_id": "MLC22579", "user_product_id": "MLCU" + item_id[3:], "seller_id": 123}

    async def request(self, method: str, path: str, **kwargs):
        body = kwargs.get("json_body") or {}
        params = kwargs.get("params") or {}
        self.calls.append({"method": method, "path": path, "body": copy.deepcopy(body), "params": params})
        self.request_bytes += len(json.dumps({"method": method, "path": path, "body": body, "params": params}).encode())
        metrics = kwargs.get("metrics")
        if metrics is not None:
            metrics.ml_requests += 1
        await asyncio.sleep(self.latency_seconds)
        result = self.respond(method, path, body, params)
        self.response_bytes += len(json.dumps(result).encode())
        return result

    def respond(self, method: str, path: str, body: dict, params: dict):
        if method == "GET" and path in {"/items", "/items/bulk"}:
            ids = str(params["ids"]).split(",")
            assert len(ids) <= 20, "Multiget exceeds 20 IDs"
            status_field = "status_code" if path == "/items/bulk" else "code"
            return [{status_field: 200, "body": self.item(item_id)} for item_id in ids]
        if method == "GET" and path.startswith("/items/"):
            return self.item(path.rsplit("/", 1)[-1])
        if path.endswith("/top_values"):
            attribute = path.split("/")[-2]
            return [{"id": "id:" + name, "name": name} for name in self.catalog[attribute]]
        if path.endswith("/count_family_products"):
            return {"count": self.count(body["attributes"])}
        assert path.startswith("/user-products/"), f"Unexpected API route: {method} {path}"
        up = path.split("/")[2]
        products = self.listings.setdefault(up, {})
        if method == "GET":
            return {"products": copy.deepcopy(list(products.values()))}
        if path.endswith("/copy-paste"):
            assert body.get("extended_information") is True, "Copy must preserve metadata"
            source = self.listings[body["user_product_id"]]
            created = 0
            for product_id, product in source.items():
                created += product_id not in products
                products[product_id] = {**copy.deepcopy(product), "user_product_id": up}
            return {"created_compatibilities_count": created}
        families = body["products_families"] if method == "POST" else body["update"]["products_families"]
        assert 1 <= len(families) <= 10, "Request exceeds 10 families"
        assert sum(self.count(family["attributes"]) for family in families) <= 200, "Request exceeds 200 products"
        created = 0
        for family in families:
            for product_id in self.product_ids(family["attributes"]):
                if method == "POST" and product_id in products:
                    continue
                if method == "PUT" and product_id not in products:
                    continue
                created += product_id not in products
                products[product_id] = {"catalog_product_id": product_id, "source": "SELLER",
                                        "note": family.get("note", ""),
                                        "restrictions": copy.deepcopy(family.get("restrictions", [])),
                                        "user_product_id": up}
        return {"created_compatibilities_count": created} if method == "POST" else {"update": {}}

    def reset_counters(self):
        self.calls.clear()
        self.request_bytes = self.response_bytes = 0


def verify(rows: list[dict], outcome: dict, api: StatefulAPI) -> dict:
    assert len(rows) == len(outcome["results"])
    expected_products: dict[str, set[str]] = defaultdict(set)
    success = missing = broad = 0
    for index, (row, result) in enumerate(zip(rows, outcome["results"])):
        assert result["original_row_index"] == index, f"Result order changed at {index}"
        assert result["item_id"] == row["ASOCIACION ML"], f"Wrong listing at {index}"
        if row["VERSION"] == "Missing":
            assert not result["ok"] and result["error_code"] == "PRODUCT_FAMILY_NOT_FOUND", result
            missing += 1
            continue
        if row["VERSION"] == "Broad":
            assert not result["ok"] and result["error_code"] == "PRODUCT_FAMILY_LIMIT_EXCEEDED", result
            broad += 1
            continue
        assert result["ok"], result
        success += 1
        up = "MLCU" + row["ASOCIACION ML"][3:]
        ids = api.product_ids(result["product_family"]["attributes"])
        expected_products[up].update(ids)
        for product_id in ids:
            product = api.listings[up][product_id]
            assert product["note"] == NOTE
            expected_positions = {("13701104", "2262158"), ("13701104", "2262160")}
            assert positions(product["restrictions"]) == expected_positions
    for up, expected in expected_products.items():
        assert set(api.listings[up]) == expected, f"Unexpected/missing products for {up}"
    assert not any(result.get("error_type") == "technical" for result in outcome["results"])
    return {"verified_rows": len(rows), "successful_rows": success,
            "expected_missing_rows": missing, "expected_over_limit_rows": broad,
            "verified_products": sum(len(values) for values in expected_products.values())}


async def run_scenario(name: str, rows: list[dict], latency_seconds: float) -> dict:
    import httpx
    from config import settings
    from services.compatibility_orchestrator_service import process_excel_compatibilities_end_to_end
    from services.ml_client import ml_client

    api = StatefulAPI(rows, latency_seconds)
    progress = []
    external = Counter()

    def deny_http(request, *args, **kwargs):
        external["supabase" if "supabase" in str(request.url) else "other"] += 1
        raise AssertionError("Offline benchmark attempted external HTTP")

    with tempfile.TemporaryDirectory() as temporary, ExitStack() as stack:
        for key, value in {
            "upload_dir": temporary, "compatibility_family_cache_ttl_seconds": 3600,
            "compatibility_use_value_names": True, "compatibility_enable_copy": True,
            "compatibility_chunk_pause_seconds": 0, "compatibility_chunk_size": 300,
        }.items():
            stack.enter_context(patch.object(settings, key, value))
        stack.enter_context(patch("services.compatibility_orchestrator_service.JobStore.update",
                                  side_effect=lambda job_id, **kwargs: progress.append(kwargs)))
        stack.enter_context(patch.object(ml_client, "request", side_effect=api.request))
        stack.enter_context(patch.object(httpx.AsyncClient, "send", side_effect=deny_http))
        stack.enter_context(patch.object(httpx.Client, "send", side_effect=deny_http))

        async def run():
            return await process_excel_compatibilities_end_to_end(
                job_id="offline-benchmark", access_token="synthetic-token", user_id="123", rows=rows,
            )

        if name == "resume":
            verify(rows, await run(), api)
            api.reset_counters()
            progress.clear()
        started = time.perf_counter()
        outcome = await run()
        elapsed = time.perf_counter() - started
        verified = verify(rows, outcome, api)
        assert not external, external
        counts = Counter()
        families_per_request = []
        products_per_request = []
        for call in api.calls:
            method, path, body = call["method"], call["path"], call["body"]
            is_write = path.startswith("/user-products/") and method != "GET"
            counts["writes" if is_write else "reads"] += 1
            if path.endswith("/count_family_products"):
                counts["family_count"] += 1
            elif path.endswith("/top_values"):
                counts["catalog_values"] += 1
            elif path in {"/items", "/items/bulk"}:
                counts["item_multiget"] += 1
            elif path.startswith("/items/"):
                counts["item_get"] += 1
            elif path.endswith("/copy-paste"):
                counts["copy_post"] += 1
            elif method == "GET":
                counts["compatibility_get"] += 1
            else:
                counts["family_" + method.lower()] += 1
                families = body.get("products_families") or body.get("update", {}).get("products_families", [])
                families_per_request.append(len(families))
                products_per_request.append(sum(api.count(family["attributes"]) for family in families))
        if name == "resume":
            assert counts["writes"] == 0, "Verified resume repeated a write"
        # These rates are unchanged application policies, not claimed ML quotas.
        read_rate = settings.ml_read_requests_per_second
        write_rate = min(settings.ml_write_requests_per_second,
                         settings.ml_compatibility_write_requests_per_second,
                         settings.ml_write_max_requests_per_window / settings.ml_write_window_seconds,
                         settings.ml_compatibility_max_requests_per_window / settings.ml_compatibility_window_seconds)
        read_budget = max(0, counts["reads"] - 1) / read_rate
        write_budget = max(0, counts["writes"] - 1) / write_rate
        metrics = outcome["summary"].get("metrics", {})
        return {
            "scenario": name, **verified, "local_elapsed_seconds": round(elapsed, 6),
            "requests": {key: counts[key] for key in ["reads", "writes", "item_get", "item_multiget",
                "family_count", "catalog_values", "compatibility_get", "family_post", "family_put", "copy_post"]},
            "total_requests": len(api.calls), "max_families_per_request": max(families_per_request, default=0),
            "max_products_per_request": max(products_per_request, default=0),
            "simulated_request_payload_bytes": api.request_bytes,
            "simulated_response_payload_bytes": api.response_bytes,
            "job_progress_updates": len(progress),
            "supabase_http_requests_in_pipeline": external["supabase"],
            "external_http_requests": sum(external.values()),
            "simulated_429_responses": 0, "pipeline_retries": metrics.get("ml_retries", 0),
            "quota_budget_lower_bound_seconds": round(max(read_budget, write_budget), 3),
            "read_budget_seconds": round(read_budget, 3), "write_budget_seconds": round(write_budget, 3),
        }


async def benchmark(args: argparse.Namespace) -> dict:
    from config import settings

    selected = fixtures(args.scale)
    if args.scenario:
        selected = {name: selected[name] for name in args.scenario}
    results = []
    for name, rows in selected.items():
        runs = [await run_scenario(name, rows, args.latency_ms / 1000) for _ in range(args.repeat)]
        samples = [run["local_elapsed_seconds"] for run in runs]
        report = dict(runs[-1])
        report["local_elapsed_seconds"] = round(statistics.median(samples), 6)
        report["local_elapsed_samples_seconds"] = samples
        for run in runs:
            assert run["requests"] == report["requests"], "Request counts vary between repetitions"
        results.append(report)
    return {
        "mode": "offline_stateful_production_pipeline", "baseline_ref": args.baseline_ref,
        "synthetic_api_latency_ms": args.latency_ms, "repeat": args.repeat, "scale": args.scale,
        "read_policy_requests_per_second": settings.ml_read_requests_per_second,
        "compatibility_write_policy_requests_per_second": settings.ml_compatibility_write_requests_per_second,
        "limitations": [
            "API request transport is simulated; production Redis limiters and HTTP retries are tested separately.",
            "Local timings include synthetic latency and SQLite, and are not live Mercado Libre measurements.",
            "Quota budget is a lower bound at unchanged application rates; it is not an import ETA or official quota.",
            "Supabase count covers the per-row orchestrator only, excluding upload, token acquisition, queue and final process state.",
            "Zero simulated 429 responses does not guarantee zero 429 responses against Mercado Libre.",
        ], "scenarios": results,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline-ref")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--latency-ms", type=float, default=2.0)
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--scale", type=int, default=1)
    parser.add_argument("--scenario", action="append", choices=list(fixtures()))
    args = parser.parse_args()
    if args.repeat < 1 or args.scale < 1 or args.latency_ms < 0:
        parser.error("repeat/scale must be positive and latency nonnegative")
    logging.disable(logging.CRITICAL)
    with tempfile.TemporaryDirectory() as temporary:
        if args.baseline_ref:
            import services
            snapshot = Path(temporary)
            for module in BASELINE_MODULES:
                source = subprocess.run(
                    ["git", "show", f"{args.baseline_ref}:src/backend/compatibilties/services/{module}.py"],
                    cwd=WORKSPACE, check=True, capture_output=True,
                ).stdout
                (snapshot / f"{module}.py").write_bytes(source)
            services.__path__ = [str(snapshot), *services.__path__]
        report = asyncio.run(benchmark(args))
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
