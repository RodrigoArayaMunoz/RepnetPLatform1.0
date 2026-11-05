"""Exceptions use one operation per listing and reconcile uncertain writes."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import HTTPException
from openpyxl import Workbook

from config import settings
from services import compatibility_exception_service as service
from services.compatibility_service import JobMetrics
from services.ml_client import MercadoLibreClient, ml_client


def gate():
    return SimpleNamespace(acquire=AsyncMock(), penalize=AsyncMock(), window_seconds=60)


def rows(ids):
    return [{"item_id": item, "mlc_raw": item or "", "original_row_index": i}
            for i, item in enumerate(ids)]


class ExceptionClientTests(unittest.IsolatedAsyncioTestCase):
    async def execute(self, responses, *, attempts=3, comment="Sin información", use_verification=True):
        calls = []
        def respond(request):
            calls.append(request.method)
            value = responses.pop(0)
            if isinstance(value, Exception):
                raise value
            status, body, headers = value
            return httpx.Response(status, json=body, headers=headers)
        client = MercadoLibreClient()
        client.client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        write, read, metrics = gate(), gate(), JobMetrics()
        try:
            with (patch.object(settings, "ml_retry_attempts", attempts),
                  patch("services.ml_client.asyncio.sleep", new=AsyncMock()) as sleep,
                  patch("services.ml_client.random.uniform", return_value=0)):
                try:
                    result = await client.add_item_compatibility_exception(
                        "token", "MLC123", comment, rate_limiter=write, metrics=metrics,
                        verification_rate_limiter=read if use_verification else None,
                    )
                except HTTPException as exc:
                    result = exc
        finally:
            await client.client.aclose()
        return result, calls, metrics, write, read, sleep

    async def test_new_exception_is_one_post_without_read_or_retry(self):
        result, calls, metrics, write, read, _ = await self.execute([(200, {}, {})])
        self.assertEqual(result, {})
        self.assertEqual(calls, ["POST"])
        self.assertEqual(metrics.ml_retries, 0)
        write.acquire.assert_awaited_once()
        read.acquire.assert_not_awaited()

    async def test_existing_exception_requires_current_true(self):
        result, calls, metrics, _, read, _ = await self.execute([(400, {}, {}), (200, {"has_exception": True}, {})])
        self.assertTrue(result["already_applied"])
        self.assertFalse(result["recovered_after_error"])
        self.assertEqual(calls, ["POST", "GET"])
        self.assertEqual(metrics.ml_retries, 0)
        read.acquire.assert_awaited_once()

    async def test_other_business_error_does_not_become_success(self):
        result, calls, _, _, _, _ = await self.execute([(400, {"message": "Inactive"}, {}), (200, {"has_exception": False}, {})])
        self.assertIsInstance(result, HTTPException)
        self.assertEqual(result.status_code, 400)
        self.assertEqual(calls, ["POST", "GET"])

    async def test_applied_post_with_lost_response_never_reposts(self):
        for failure in (httpx.ReadTimeout("lost response"), httpx.RemoteProtocolError("closed"), (503, {}, {})):
            with self.subTest(failure=type(failure).__name__):
                result, calls, metrics, _, _, _ = await self.execute([failure, (200, {"has_exception": True}, {})])
                self.assertTrue(result["recovered_after_error"])
                self.assertEqual(calls, ["POST", "GET"])
                self.assertEqual(metrics.ml_retries, 0)

    async def test_missing_write_retries_only_after_verified_false(self):
        result, calls, metrics, write, _, _ = await self.execute([
            httpx.ReadTimeout("lost response"), (200, {"has_exception": False}, {}), (200, {}, {}),
        ])
        self.assertEqual(result, {})
        self.assertEqual(calls, ["POST", "GET", "POST"])
        self.assertEqual(metrics.ml_retries, 1)
        self.assertEqual(write.acquire.await_count, 2)

    async def test_server_retry_after_is_honored_before_verification(self):
        result, calls, _, _, _, sleep = await self.execute([
            (503, {}, {"Retry-After": "120"}), (200, {"has_exception": True}, {}),
        ])
        self.assertTrue(result["recovered_after_error"])
        self.assertEqual(calls, ["POST", "GET"])
        sleep.assert_awaited_once_with(120)

    async def test_failed_or_malformed_verification_stops_writes(self):
        for verification in [(503, {}, {}), (200, {"has_exception": "true"}, {}), (200, {}, {}), (200, {"has_exception": 1}, {})]:
            with self.subTest(verification=verification):
                result, calls, _, _, _, _ = await self.execute([
                    httpx.ReadTimeout("lost"), verification,
                ], attempts=1)
                self.assertIsInstance(result, HTTPException)
                self.assertEqual(calls, ["POST", "GET"])

    async def test_429_uses_shared_cooldown_and_does_not_trigger_verification(self):
        result, calls, metrics, write, read, sleep = await self.execute([
            (429, {}, {"Retry-After": "90"}), (200, {}, {}),
        ])
        self.assertEqual(result, {})
        self.assertEqual(calls, ["POST", "POST"])
        self.assertEqual(metrics.ml_rate_limited, 1)
        self.assertEqual(metrics.ml_retries, 1)
        write.penalize.assert_awaited_with(90)
        sleep.assert_awaited_once_with(90)
        read.acquire.assert_not_awaited()

    async def test_exhausted_quota_does_not_restart_outer_retry_loop(self):
        result, calls, metrics, _, _, _ = await self.execute([(429, {}, {})] * 3)
        self.assertEqual(result.status_code, 429)
        self.assertEqual(calls, ["POST"] * 3)
        self.assertEqual(metrics.ml_retries, 2)

    async def test_authentication_denial_does_not_verify_or_succeed(self):
        for status in (401, 403):
            result, calls, _, _, read, _ = await self.execute([(status, {}, {})])
            self.assertEqual(result.status_code, status)
            self.assertEqual(calls, ["POST"])
            read.acquire.assert_not_awaited()

    async def test_invalid_comment_never_uses_api(self):
        for comment in ("", "  ", "x" * 256, None):
            result, calls, _, _, _, _ = await self.execute([], comment=comment)
            self.assertEqual(result.status_code, 400)
            self.assertEqual(calls, [])
        result, calls, _, _, _, _ = await self.execute([(200, {}, {})], comment="x" * 255)
        self.assertEqual(result, {})


class ExceptionJobTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(settings, "upload_dir", self.folder))
        self.enterContext(patch.object(settings, "compatibility_chunk_size", 2))
        self.enterContext(patch.object(settings, "compatibility_chunk_pause_seconds", 0))
        self.enterContext(patch.object(settings, "compatibility_exception_chunk_pause_seconds", 0))
        self.progress = self.enterContext(patch.object(service.JobStore, "update"))
        self.token = self.enterContext(patch.object(ml_client, "get_valid_token", new=AsyncMock(return_value="token")))

    async def run_rows(self, input_rows):
        with patch.object(service, "load_compatibility_exception_rows", return_value=input_rows):
            return await service.process_compatibility_exceptions_job("job", "123", "input.xlsx")

    async def test_duplicate_rows_across_chunks_write_once_and_preserve_results(self):
        with patch.object(service, "call_ml", new=AsyncMock(return_value={})) as call:
            outcome = await self.run_rows(rows(["MLC1", "MLC2", "MLC3", "MLC1", None, "MLC2"]))
        self.assertEqual(call.await_count, 3)
        self.assertTrue(all(c.kwargs["verification_rate_limiter"] is service.EXCEPTION_VERIFICATION_RATE_LIMITER for c in call.await_args_list))
        self.assertEqual(service.EXCEPTION_VERIFICATION_RATE_LIMITER.limiters,
                         (service.COMPATIBILITY_RATE_LIMITER, service.READ_RATE_LIMITER))
        self.assertEqual([r["original_row_index"] for r in outcome["results"]], list(range(6)))
        self.assertEqual([r["results"][0]["original_row_index"] for r in outcome["results"]], list(range(6)))
        self.assertEqual([r["was_reused"] for r in outcome["results"]], [False, False, False, True, False, True])
        self.assertEqual(outcome["summary"]["success_count"], 5)
        self.assertEqual(outcome["summary"]["error_count"], 1)
        self.assertEqual(outcome["summary"]["unique_rows"], 3)
        self.assertEqual(outcome["summary"]["duplicated_rows"], 2)
        self.assertEqual(outcome["summary"]["reported_items"], 3)
        self.assertEqual(self.progress.call_args.kwargs["processed_unique_rows"], 3)
        saved = json.loads(Path(self.folder, "job_compatibility_exceptions_result.json").read_text(encoding="utf-8"))
        self.assertEqual(saved, outcome["results"])

    async def test_failed_duplicates_share_failure_without_hiding_it_or_retrying(self):
        with patch.object(service, "call_ml", new=AsyncMock(side_effect=HTTPException(status_code=503, detail="unavailable"))) as call:
            outcome = await self.run_rows(rows(["MLC1"] * 100))
        call.assert_awaited_once()
        self.assertEqual(outcome["summary"]["error_count"], 100)
        self.assertEqual(outcome["summary"]["reported_items"], 0)

    async def test_invalid_only_file_uses_no_token_or_api(self):
        with patch.object(service, "call_ml", new=AsyncMock()) as call:
            outcome = await self.run_rows(rows([None, None]))
        call.assert_not_awaited()
        self.token.assert_not_awaited()
        self.assertEqual(outcome["summary"]["error_count"], 2)

    async def test_malformed_identifiers_are_rejected_locally(self):
        with patch.object(service, "call_ml", new=AsyncMock()) as call:
            outcome = await self.run_rows(rows(["nan", "not-an-item", "123", "MLC", "MLC123evil"]))
        call.assert_not_awaited()
        self.token.assert_not_awaited()
        self.assertEqual(outcome["summary"]["error_count"], 5)

    async def test_invalid_comment_fails_before_token_or_writes(self):
        with patch.object(settings, "ml_compatibility_exception_comment", "x" * 256):
            with self.assertRaises(ValueError):
                await self.run_rows(rows(["MLC1"]))
        self.token.assert_not_awaited()

    async def test_bounded_pool_continues_after_error_and_progress_is_monotonic(self):
        active = maximum = 0
        async def write(*args, **kwargs):
            nonlocal active, maximum
            active += 1
            maximum = max(maximum, active)
            await asyncio.sleep(0)
            active -= 1
            if args[2] == "MLC3":
                raise HTTPException(status_code=400, detail="invalid")
            return {}
        with (patch.object(settings, "compatibility_chunk_size", 10),
              patch.object(settings, "compatibility_max_concurrency", 3),
              patch.object(settings, "job_progress_update_every", 2),
              patch.object(service, "call_ml", side_effect=write)):
            outcome = await self.run_rows(rows([f"MLC{i}" for i in range(20)] * 2))
        self.assertLessEqual(maximum, 3)
        self.assertGreater(maximum, 1)
        self.assertEqual(outcome["summary"]["success_count"], 38)
        counts = [c.kwargs["processed_rows"] for c in self.progress.call_args_list if "processed_rows" in c.kwargs]
        self.assertEqual(counts, sorted(counts))
        self.assertEqual(counts[-1], 40)

    async def test_confirmed_existing_and_recovered_are_counted_separately(self):
        with patch.object(service, "call_ml", new=AsyncMock(side_effect=[
            {"already_applied": True}, {"already_applied": True, "recovered_after_error": True}, {},
        ])):
            outcome = await self.run_rows(rows(["MLC1", "MLC2", "MLC3", "MLC1"]))
        self.assertEqual(outcome["summary"]["newly_reported_items"], 1)
        self.assertEqual(outcome["summary"]["already_reported_items"], 2)
        self.assertEqual(outcome["summary"]["recovered_items"], 1)


class ExceptionReaderTests(unittest.TestCase):
    def test_xlsx_first_sheet_alias_blank_and_order_without_dataframe(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, "input.xlsx")
            workbook = Workbook()
            sheet = workbook.active
            sheet.title = "Excepciones"
            sheet.append([" MLC-NOINFORMADAS ", "extra"])
            for value in ("MLC123", None, "https://articulo.mercadolibre.cl/MLC-456-nombre", "MLC123"):
                sheet.append([value, "ignored"])
            workbook.save(path)
            workbook.close()
            with patch.object(service.pd, "read_excel", side_effect=AssertionError("full DataFrame used")):
                actual = service.load_compatibility_exception_rows(str(path))
            self.assertEqual([r["item_id"] for r in actual], ["MLC123", None, "MLC456", "MLC123"])
            self.assertEqual([r["original_row_index"] for r in actual], list(range(4)))
            path.unlink()  # Workbook must already be closed (also on Windows).

    def test_empty_wrong_header_and_csv(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, "input.xlsx")
            workbook = Workbook()
            workbook.active.append(["MLC"])
            workbook.save(path)
            with self.assertRaisesRegex(ValueError, "no tiene filas"):
                service.load_compatibility_exception_rows(str(path))
            workbook.active.cell(1, 1).value = "wrong"
            workbook.save(path)
            workbook.close()
            with self.assertRaisesRegex(ValueError, "columna MLC"):
                service.load_compatibility_exception_rows(str(path))
            csv = Path(folder, "input.csv")
            csv.write_text("ITEM_ID\nMLC123\nMLC123\n", encoding="utf-8")
            self.assertEqual(len(service.load_compatibility_exception_rows(str(csv))), 2)


if __name__ == "__main__":
    unittest.main()
