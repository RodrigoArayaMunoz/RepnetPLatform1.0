"""Exercise bounded catalog reuse and bulk target reads without external APIs."""
import asyncio
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

from config import settings
from services.compatibility_family_cache import get_family_resolution, save_family_resolution
from services.compatibility_service import (
    JobCaches, JobMetrics, get_item_detail_cached, prefetch_item_details,
    resolve_named_vehicle_family, resolve_vehicle_product_row,
)


def row(item="MLC1"):
    return {"ASOCIACION ML": item, "MARCA": "Kia", "MODELO": "Cerato",
            "AÑO": 2013, "VERSION": "EX", "CILINDRADA": "1.6L L4 Gasolina",
            "TRANSMISION": "Manual"}


def item_entry(item):
    return {"id": item, "status_code": 200,
            "body": {"id": item, "category_id": "MLC22579", "user_product_id": "UP" + item}}


class NegativeResolutionCacheTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.object(settings, "upload_dir", self.enterContext(tempfile.TemporaryDirectory())))
        self.enterContext(patch.object(settings, "compatibility_family_cache_ttl_seconds", 3600))
        self.caches = JobCaches()
        self.metrics = JobMetrics()
        self.catalog = SimpleNamespace(resolve_vehicle_attribute_ids=AsyncMock(return_value={
            "brand_id": "1", "model_id": "2", "year_id": "3", "version_id": "4",
            "engine_id": "5", "transmission_id": "6",
        }))
        self.call = self.enterContext(patch("services.compatibility_service.call_ml", new=AsyncMock(return_value=0)))

    async def resolve(self, caches=None):
        return await resolve_named_vehicle_family(
            access_token="test", user_id="123", catalog_cache=self.catalog,
            caches=caches or self.caches, metrics=self.metrics, brand_name="Kia", model_name="Cerato",
            year=2013, version_name="EX", engine_name="1.6L L4 Gasolina", transmission_name="Manual",
        )

    async def test_concurrent_zero_families_resolve_names_and_ids_only_once(self):
        results = await asyncio.gather(*(self.resolve() for _ in range(100)))
        self.assertTrue(all(result["count"] == 0 for result in results))
        self.assertEqual(self.call.await_count, 2)
        self.catalog.resolve_vehicle_attribute_ids.assert_awaited_once()
        self.assertEqual(self.metrics.negative_family_cache_hits, 99)

    async def test_completed_zero_resolution_is_shared_across_jobs(self):
        await self.resolve()
        await self.resolve(JobCaches())
        self.assertEqual(self.call.await_count, 2)
        self.catalog.resolve_vehicle_attribute_ids.assert_awaited_once()

    async def test_zero_expires_in_memory_and_persistent_cache_then_recovers(self):
        with (patch("services.compatibility_service.time.time", return_value=1000),
              patch("services.compatibility_service.time.monotonic", return_value=1000)):
            await self.resolve()
        self.call.return_value = 2
        with (patch("services.compatibility_service.time.time", return_value=1301),
              patch("services.compatibility_service.time.monotonic", return_value=1301)):
            self.assertEqual((await self.resolve())["count"], 2)
        self.assertEqual(self.call.await_count, 3)

    async def test_id_zero_count_expires_together_with_named_fallback(self):
        with (patch("services.compatibility_service.time.time", return_value=1000),
              patch("services.compatibility_service.time.monotonic", return_value=1000)):
            await self.resolve()
        self.call.side_effect = [0, 3]
        with (patch("services.compatibility_service.time.time", return_value=1301),
              patch("services.compatibility_service.time.monotonic", return_value=1301)):
            self.assertEqual((await self.resolve())["count"], 3)
        self.assertEqual(self.call.await_count, 4)

    async def test_ambiguous_family_is_reused_but_remains_over_limit(self):
        self.call.return_value = 201
        results = await asyncio.gather(*(self.resolve() for _ in range(30)))
        self.assertTrue(all(result["count"] == 201 for result in results))
        self.call.assert_awaited_once()
        self.catalog.resolve_vehicle_attribute_ids.assert_not_awaited()

    async def test_missing_context_is_shared_without_treating_it_as_a_valid_family(self):
        self.catalog.resolve_vehicle_attribute_ids.return_value["version_id"] = None
        results = await asyncio.gather(*(self.resolve() for _ in range(30)))
        self.assertTrue(all(result["missing_fields"] == ["VERSION"] for result in results))
        self.call.assert_awaited_once()
        self.catalog.resolve_vehicle_attribute_ids.assert_awaited_once()

    async def test_http_failures_and_timeouts_are_never_cached(self):
        for failure in [HTTPException(status_code=status, detail="injected") for status in (401, 403, 429, 502, 503)] + [TimeoutError()]:
            with self.subTest(failure=failure):
                self.call.side_effect = failure
                with self.assertRaises(type(failure)):
                    await self.resolve()
                self.assertEqual(self.caches.vehicle_families, {})
                self.call.side_effect = None
                self.call.return_value = 1
                self.assertEqual((await self.resolve())["count"], 1)
                self.caches = JobCaches()
                # Each case gets a fresh persistent cache as well.
                self.enterContext(patch.object(settings, "upload_dir", self.enterContext(tempfile.TemporaryDirectory())))

    async def test_fallback_http_failure_does_not_cache_the_named_zero(self):
        self.call.side_effect = [0, HTTPException(status_code=503, detail="injected"), 2]
        with self.assertRaises(HTTPException):
            await self.resolve()
        self.assertEqual(self.caches.vehicle_families, {})
        self.assertEqual((await self.resolve())["count"], 2)

    async def test_short_persistent_ttl_does_not_change_positive_default(self):
        with patch("services.compatibility_family_cache.time.time", return_value=1000):
            await save_family_resolution("negative", {"count": 0}, ttl_seconds=300)
            await save_family_resolution("positive", {"count": 1})
        with patch("services.compatibility_family_cache.time.time", return_value=1301):
            self.assertIsNone(await get_family_resolution("negative"))
            self.assertEqual(await get_family_resolution("positive"), {"count": 1})

    async def test_invalid_row_never_reads_target_or_catalog(self):
        invalid = row()
        invalid["VERSION"] = ""
        result = await resolve_vehicle_product_row("test", "123", invalid, self.catalog, self.caches, self.metrics)
        self.assertEqual(result["error_code"], "MISSING_REQUIRED_VEHICLE_DATA")
        self.call.assert_not_awaited()


class BulkTargetReadTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.caches = JobCaches()
        self.metrics = JobMetrics()
        self.call = self.enterContext(patch("services.compatibility_service.call_ml", new=AsyncMock()))

    async def prefetch(self, rows):
        await prefetch_item_details(access_token="test", user_id="123", rows=rows,
                                    caches=self.caches, metrics=self.metrics)

    async def get(self, item):
        return await get_item_detail_cached("test", "123", item, self.caches, self.metrics)

    async def test_100_targets_need_five_requests_with_current_bulk_contract(self):
        async def api(*args, **kwargs):
            self.assertEqual(args[1:], ("GET", "/items/bulk"))
            self.assertEqual(kwargs["params"]["attributes"], "body.id,body.category_id,body.user_product_id")
            self.assertTrue(kwargs["client_managed_retry"])
            self.assertEqual(kwargs["user_id"], "123")
            ids = kwargs["params"]["ids"].split(",")
            self.assertLessEqual(len(ids), 20)
            return [item_entry(item) for item in reversed(ids)]
        self.call.side_effect = api
        rows = [row("MLC" + str(i)) for i in range(100)]
        await self.prefetch(rows + rows)
        targets = await asyncio.gather(*(self.get(r["ASOCIACION ML"]) for r in rows))
        self.assertEqual(self.call.await_count, 5)
        self.assertEqual(self.metrics.item_multiget_loaded, 100)
        self.assertEqual([target["id"] for target in targets], [r["ASOCIACION ML"] for r in rows])
        await self.prefetch(rows)
        self.assertEqual(self.call.await_count, 5)

    async def test_partial_response_falls_back_only_for_missing_member(self):
        self.call.side_effect = [[item_entry("MLC1"), {"id": "MLC2", "status_code": 404}], item_entry("MLC2")["body"]]
        await self.prefetch([row("MLC1"), row("MLC2")])
        self.assertEqual((await self.get("MLC1"))["id"], "MLC1")
        self.assertEqual((await self.get("MLC2"))["id"], "MLC2")
        self.assertEqual(self.call.await_count, 2)

    async def test_unrequested_mismatched_duplicate_and_incomplete_data_are_not_reused(self):
        self.call.return_value = [item_entry("MLC999"), {**item_entry("MLC1"), "id": "MLC2"},
                                  {"id": "MLC2", "status_code": 200, "body": {"id": "MLC2"}}]
        await self.prefetch([row("MLC1"), row("MLC2")])
        self.assertEqual(self.caches.item_detail, {})

    async def test_global_quota_or_server_failure_does_not_amplify_requests(self):
        for status in (401, 403, 429, 502, 503):
            with self.subTest(status=status):
                self.caches = JobCaches()
                self.call.reset_mock()
                self.call.side_effect = HTTPException(status_code=status, detail="injected")
                await self.prefetch([row("MLC" + str(i)) for i in range(40)])
                for i in range(40):
                    with self.assertRaises(HTTPException) as error:
                        await self.get("MLC" + str(i))
                    self.assertEqual(error.exception.status_code, status)
                self.call.assert_awaited_once()

    async def test_new_prefetch_can_recover_after_global_failure(self):
        self.call.side_effect = HTTPException(status_code=503, detail="injected")
        rows = [row("MLC1"), row("MLC2")]
        await self.prefetch(rows)
        self.call.side_effect = None
        self.call.return_value = [item_entry("MLC1"), item_entry("MLC2")]
        await self.prefetch(rows)
        self.assertEqual((await self.get("MLC2"))["id"], "MLC2")
        self.assertEqual(self.caches.item_prefetch_errors, {})

    async def test_member_failures_in_http200_do_not_start_individual_retry_chains(self):
        for status in (401, 403, 429, 500, 502, 503, 504):
            with self.subTest(status=status):
                self.caches = JobCaches()
                self.call.reset_mock()
                self.call.return_value = [{"id": f"MLC{i}", "status_code": status} for i in range(20)]
                with patch("services.compatibility_service.READ_RATE_LIMITER.penalize", new=AsyncMock()) as penalize:
                    await self.prefetch([row(f"MLC{i}") for i in range(20)])
                    for i in range(20):
                        with self.assertRaises(HTTPException) as failure:
                            await self.get(f"MLC{i}")
                        self.assertEqual(failure.exception.status_code, status)
                    self.call.assert_awaited_once()
                    if status == 429:
                        self.assertGreaterEqual(penalize.await_args.args[0], 60)
                    else:
                        penalize.assert_not_awaited()

    async def test_single_or_locally_invalid_target_avoids_extra_bulk_call(self):
        await self.prefetch([row(), {**row("MLC2"), "VERSION": ""}])
        self.call.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
