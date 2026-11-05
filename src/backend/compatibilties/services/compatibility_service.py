import asyncio
import json
import random
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, TypeAlias

from fastapi import HTTPException

from config import settings
from services.catalog_preload_service import CatalogPreloadService
from services.excel_service import (
    extract_item_id,
    get_row_value,
    normalize_engine,
    normalize_for_compare,
    normalize_text,
    normalize_transmission,
    parse_year_value,
)
from services.job_store import JobStore
from services.ml_client import ml_client
from services.compatibility_family_cache import family_cache_key, get_family_resolution, save_family_resolution
from services.redis_rate_limiter import CombinedRateLimiter, RedisWindowRateLimiter


@dataclass
class JobCaches:
    vehicle_families: dict[str, dict] = field(default_factory=dict)
    vehicle_family_locks: dict[str, asyncio.Lock] = field(default_factory=dict)
    item_detail: dict[str, dict] = field(default_factory=dict)
    item_detail_locks: dict[str, asyncio.Lock] = field(default_factory=dict)
    item_prefetch_errors: dict[str, HTTPException] = field(default_factory=dict)
    family_product_count: dict[
        tuple[str | None, str | None, str | None, str | None, str | None, str | None],
        int,
    ] = field(default_factory=dict)
    family_product_count_locks: dict[tuple, asyncio.Lock] = field(default_factory=dict)
    family_product_count_expiry: dict[tuple, float] = field(default_factory=dict)
    resolved_vehicles: dict[tuple, dict] = field(default_factory=dict)
    resolved_vehicle_locks: dict[tuple, asyncio.Lock] = field(default_factory=dict)


@dataclass
class JobMetrics:
    started_at: float = field(default_factory=time.monotonic)
    ml_requests: int = 0
    ml_retries: int = 0
    ml_rate_limited: int = 0
    ml_http_errors: int = 0
    ml_technical_errors: int = 0
    ml_limiter_wait_seconds: float = 0.0
    ml_http_seconds: float = 0.0
    cache_hits: int = 0
    cache_misses: int = 0
    negative_family_cache_hits: int = 0
    item_multiget_requests: int = 0
    item_multiget_loaded: int = 0

    def to_dict(self) -> dict:
        return {
            "duration_seconds": round(time.monotonic() - self.started_at, 2),
            "ml_requests": self.ml_requests,
            "ml_retries": self.ml_retries,
            "ml_rate_limited": self.ml_rate_limited,
            "ml_http_errors": self.ml_http_errors,
            "ml_technical_errors": self.ml_technical_errors,
            "ml_limiter_wait_seconds": round(self.ml_limiter_wait_seconds, 3),
            "ml_http_seconds": round(self.ml_http_seconds, 3),
            "cache_hits": self.cache_hits,
            "cache_misses": self.cache_misses,
            "negative_family_cache_hits": self.negative_family_cache_hits,
            "item_multiget_requests": self.item_multiget_requests,
            "item_multiget_loaded": self.item_multiget_loaded,
        }


class SimpleRateLimiter:
    def __init__(self, requests_per_second: float):
        self.requests_per_second = max(requests_per_second, 0.1)
        self.min_interval = 1.0 / self.requests_per_second
        self._lock = asyncio.Lock()
        self._last_ts = 0.0

    async def acquire(self) -> None:
        async with self._lock:
            now = time.monotonic()
            wait_time = self.min_interval - (now - self._last_ts)
            if wait_time > 0:
                await asyncio.sleep(wait_time)
            self._last_ts = time.monotonic()


def _settings_value(name: str, default: Any) -> Any:
    return getattr(settings, name, default)


READ_RATE_LIMITER = RedisWindowRateLimiter(
    redis_url=settings.redis_url,
    namespace="ml:read",
    requests_per_second=float(_settings_value("ml_read_requests_per_second", 0.8)),
)

WRITE_RATE_LIMITER = RedisWindowRateLimiter(
    redis_url=settings.redis_url,
    namespace="ml:write:global",
    requests_per_second=float(
        _settings_value("ml_write_requests_per_second", 100 / 60)
    ),
    max_requests_per_window=int(
        _settings_value("ml_write_max_requests_per_window", 100)
    ),
    window_seconds=int(
        _settings_value("ml_write_window_seconds", 60)
    ),
    cooldown_seconds=float(
        _settings_value("ml_write_cooldown_seconds", 120.0)
    ),
)

COMPATIBILITY_RATE_LIMITER = RedisWindowRateLimiter(
    redis_url=settings.redis_url,
    namespace="ml:compatibility",
    requests_per_second=settings.ml_compatibility_write_requests_per_second,
    max_requests_per_window=settings.ml_compatibility_max_requests_per_window,
    window_seconds=settings.ml_compatibility_window_seconds,
)
COMPATIBILITY_WRITE_RATE_LIMITER = CombinedRateLimiter(
    COMPATIBILITY_RATE_LIMITER, WRITE_RATE_LIMITER,
)
COMPATIBILITY_EXCEPTION_WRITE_RATE_LIMITER = COMPATIBILITY_WRITE_RATE_LIMITER
PRICE_STOCK_WRITE_RATE_LIMITER = WRITE_RATE_LIMITER
ITEM_PICTURES_RATE_LIMITER = RedisWindowRateLimiter(
    redis_url=settings.redis_url,
    namespace="ml:item_pictures",
    requests_per_second=settings.ml_item_pictures_requests_per_second,
    max_requests_per_window=settings.ml_item_pictures_max_requests_per_window,
    window_seconds=settings.ml_item_pictures_window_seconds,
)
ITEM_PICTURES_WRITE_RATE_LIMITER = CombinedRateLimiter(
    ITEM_PICTURES_RATE_LIMITER, WRITE_RATE_LIMITER,
)

RETRY_ATTEMPTS = int(_settings_value("ml_retry_attempts", 4))
RETRY_BASE_DELAY = float(_settings_value("ml_retry_base_delay", 1.0))
PROGRESS_UPDATE_EVERY = int(_settings_value("job_progress_update_every", 25))

ProgressCallback: TypeAlias = Callable[[int], Awaitable[None]]


def get_write_rate_policy() -> dict[str, float | int]:
    return {
        "requests_per_second": float(
            _settings_value("ml_write_requests_per_second", 100 / 60)
        ),
        "max_requests_per_window": int(
            _settings_value("ml_write_max_requests_per_window", 100)
        ),
        "window_seconds": int(_settings_value("ml_write_window_seconds", 60)),
        "cooldown_seconds": float(
            _settings_value("ml_write_cooldown_seconds", 120.0)
        ),
    }


def _is_retryable_http_exception(exc: HTTPException) -> bool:
    status = getattr(exc, "status_code", None)
    return status in {429, 500, 502, 503, 504}


def _retry_after_from_http_exception(exc: HTTPException) -> float | None:
    detail = getattr(exc, "detail", None)
    if isinstance(detail, dict):
        retry_after = detail.get("retry_after_seconds")
        if retry_after is None:
            return None
        try:
            return max(0.0, float(retry_after))
        except (TypeError, ValueError):
            return None
    return None


async def call_ml(
    fn: Callable[..., Awaitable[Any]],
    *args,
    metrics: JobMetrics,
    limiter: Any = None,
    client_managed_retry: bool = False,
    **kwargs,
) -> Any:
    last_exc: Exception | None = None
    limiter = limiter or READ_RATE_LIMITER

    # The HTTP client owns retries for these methods. Every actual attempt,
    # including token renewal and network retries, acquires the same budget.
    if client_managed_retry:
        return await fn(*args, rate_limiter=limiter, metrics=metrics, **kwargs)

    for attempt in range(RETRY_ATTEMPTS):
        try:
            await limiter.acquire()
            metrics.ml_requests += 1
            return await fn(*args, **kwargs)

        except HTTPException as exc:
            last_exc = exc

            if getattr(exc, "status_code", None) == 429:
                metrics.ml_rate_limited += 1

            if not _is_retryable_http_exception(exc) or attempt == RETRY_ATTEMPTS - 1:
                metrics.ml_http_errors += 1
                raise

            metrics.ml_retries += 1

            if getattr(exc, "status_code", None) == 429:
                retry_after_seconds = _retry_after_from_http_exception(exc)
                limiter_cooldown = max(
                    float(getattr(settings, "ml_retry_429_cooldown_seconds", 20.0)),
                    retry_after_seconds or 0.0,
                )
                if hasattr(limiter, "penalize"):
                    try:
                        await limiter.penalize(limiter_cooldown)
                    except Exception:
                        pass

                delay = min(
                    max(
                        float(getattr(settings, "ml_retry_429_min_delay_seconds", 12.0)),
                        retry_after_seconds or 0.0,
                    ),
                    float(getattr(settings, "ml_retry_max_delay_seconds", 60.0)),
                ) + random.uniform(0, 0.5)
            else:
                delay = min(
                    RETRY_BASE_DELAY * (2 ** attempt),
                    float(getattr(settings, "ml_retry_max_delay_seconds", 60.0)),
                ) + random.uniform(0, 0.4)

            await asyncio.sleep(delay)

        except Exception as exc:
            last_exc = exc

            if attempt == RETRY_ATTEMPTS - 1:
                metrics.ml_technical_errors += 1
                raise

            metrics.ml_retries += 1
            delay = min(
                RETRY_BASE_DELAY * (2 ** attempt),
                float(getattr(settings, "ml_retry_max_delay_seconds", 60.0)),
            ) + random.uniform(0, 0.4)
            await asyncio.sleep(delay)

    if last_exc:
        raise last_exc
    raise RuntimeError("call_ml terminó sin respuesta ni excepción")


def _cache_get(cache: dict, key: Any, metrics: JobMetrics) -> Any:
    if key in cache:
        metrics.cache_hits += 1
        return cache[key]
    metrics.cache_misses += 1
    return None


def build_vehicle_family_attributes(
    *,
    brand_id: str,
    model_id: str,
    year_id: str,
    version_id: str | None = None,
    transmission_id: str | None = None,
    engine_id: str | None = None,
) -> list[dict[str, str]]:
    attributes = [
        {"id": "BRAND", "value_id": str(brand_id)},
        {"id": "CAR_AND_VAN_MODEL", "value_id": str(model_id)},
        {"id": "YEAR", "value_id": str(year_id)},
    ]

    if version_id:
        attributes.append(
            {"id": "CAR_AND_VAN_SUBMODEL", "value_id": str(version_id)}
        )
    if engine_id:
        attributes.append(
            {"id": "CAR_AND_VAN_ENGINE", "value_id": str(engine_id)}
        )
    if transmission_id:
        attributes.append(
            {
                "id": "TRANSMISSION_CONTROL_TYPE",
                "value_id": str(transmission_id),
            }
        )

    return attributes


def build_product_family_key(product_family: dict) -> str:
    return json.dumps(product_family, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _negative_family_ttl_seconds() -> float:
    configured = settings.compatibility_family_cache_ttl_seconds
    return min(300.0, float(configured)) if configured > 0 else 300.0


def _expire_negative_product_count(caches: JobCaches, key: tuple) -> None:
    if caches.family_product_count_expiry.get(key, float("inf")) <= time.monotonic():
        caches.family_product_count.pop(key, None)
        caches.family_product_count_expiry.pop(key, None)


async def count_vehicle_family_products(
    access_token: str,
    user_id: int | str | None,
    brand_id: str | None,
    model_id: str | None,
    year_id: str | None,
    version_id: str | None,
    transmission_id: str | None,
    engine_id: str | None,
    caches: JobCaches,
    metrics: JobMetrics,
) -> tuple[int, list[dict[str, str]]]:
    key = (brand_id, model_id, year_id, version_id, transmission_id, engine_id)
    _expire_negative_product_count(caches, key)
    cached = _cache_get(caches.family_product_count, key, metrics)

    attributes = build_vehicle_family_attributes(
        brand_id=str(brand_id),
        model_id=str(model_id),
        year_id=str(year_id),
        version_id=version_id,
        transmission_id=transmission_id,
        engine_id=engine_id,
    )

    if key in caches.family_product_count:
        return int(cached), attributes

    async with caches.family_product_count_locks.setdefault(key, asyncio.Lock()):
        _expire_negative_product_count(caches, key)
        if key in caches.family_product_count:
            metrics.cache_hits += 1
            return caches.family_product_count[key], attributes
        count = await call_ml(
            ml_client.count_vehicle_family_products,
            access_token=access_token,
            user_id=user_id,
            attributes=attributes,
            domain_id=settings.ml_domain_id,
            metrics=metrics,
            limiter=READ_RATE_LIMITER,
            client_managed_retry=True,
        )
        resolved_count = max(0, int(count or 0))
        caches.family_product_count[key] = resolved_count
        if not 1 <= resolved_count <= 200:
            caches.family_product_count_expiry[key] = time.monotonic() + _negative_family_ttl_seconds()
        return resolved_count, attributes


async def get_item_detail_cached(
    access_token: str,
    user_id: int | str | None,
    item_id: str,
    caches: JobCaches,
    metrics: JobMetrics,
) -> dict:
    cached = _cache_get(caches.item_detail, item_id, metrics)
    if item_id in caches.item_detail:
        return cached
    if item_id in caches.item_prefetch_errors:
        raise caches.item_prefetch_errors[item_id]

    item_lock = caches.item_detail_locks.setdefault(item_id, asyncio.Lock())
    async with item_lock:
        if item_id in caches.item_detail:
            metrics.cache_hits += 1
            return caches.item_detail[item_id]

        data = await call_ml(
            ml_client.get_item_detail,
            access_token,
            item_id,
            user_id=user_id,
            metrics=metrics,
            limiter=READ_RATE_LIMITER,
            client_managed_retry=True,
        )
        caches.item_detail[item_id] = data
        return data


async def prefetch_item_details(
    *, access_token: str, user_id: int | str | None, rows: list[dict],
    caches: JobCaches, metrics: JobMetrics,
) -> None:
    """Read up to 20 targets per call; incomplete members use the normal GET.

    The current bulk contract uses status_code and body-prefixed field filters.
    Global authentication/quota/server failures are carried to the rows instead
    of multiplying an exhausted bulk request into twenty individual retries.
    """
    item_ids = list(dict.fromkeys(
        item_id for row in rows
        if (item_id := extract_item_id(get_row_value(row, "ASOCIACION ML")))
        and item_id not in caches.item_detail
        and all(get_row_value(row, field) not in (None, "") for field in (
            "MARCA", "MODELO", "AÑO", "VERSION", "CILINDRADA", "TRANSMISION",
        ))
        and parse_year_value(get_row_value(row, "AÑO")) is not None
    ))
    for item_id in item_ids:
        caches.item_prefetch_errors.pop(item_id, None)
    if len(item_ids) < 2:
        return
    for start in range(0, len(item_ids), 20):
        batch = item_ids[start:start + 20]
        if len(batch) == 1:
            continue
        metrics.item_multiget_requests += 1
        try:
            payload = await call_ml(
                ml_client.request, "GET", "/items/bulk", access_token=access_token,
                user_id=user_id,
                params={"ids": ",".join(batch),
                        "attributes": "body.id,body.category_id,body.user_product_id"},
                metrics=metrics, limiter=READ_RATE_LIMITER, client_managed_retry=True,
            )
        except HTTPException as exc:
            if exc.status_code in {400, 404, 405}:
                # An unavailable bulk resource can still be served individually.
                return
            for item_id in item_ids[start:]:
                caches.item_prefetch_errors[item_id] = exc
            return
        except Exception:
            failure = HTTPException(status_code=502, detail="No se pudo consultar el lote de publicaciones")
            for item_id in item_ids[start:]:
                caches.item_prefetch_errors[item_id] = failure
            return
        if not isinstance(payload, list):
            return
        requested = set(batch)
        quota_limited = False
        member_errors = False
        for entry in payload:
            if not isinstance(entry, dict):
                continue
            status = entry.get("status_code")
            if status in {401, 403, 429, 500, 502, 503, 504} and entry.get("id") in requested:
                # Bulk can return HTTP 200 while individual members are blocked.
                # Do not turn those failures into one retry chain per listing.
                caches.item_prefetch_errors[entry["id"]] = HTTPException(
                    status_code=status, detail=f"Mercado Libre no pudo consultar la publicación (HTTP {status})",
                )
                quota_limited = quota_limited or status == 429
                member_errors = True
                continue
            if status != 200:
                continue
            body = entry.get("body")
            if not isinstance(body, dict):
                continue
            item_id = body.get("id")
            if item_id not in requested or entry.get("id") not in (None, item_id):
                continue
            if not body.get("category_id") or not body.get("user_product_id"):
                continue
            caches.item_detail[item_id] = body
            metrics.item_multiget_loaded += 1
        if member_errors:
            metrics.ml_http_errors += 1
        if quota_limited:
            metrics.ml_rate_limited += 1
            await READ_RATE_LIMITER.penalize(max(60.0, settings.ml_retry_429_cooldown_seconds))


def dedup_key(row: dict) -> tuple:
    item_id = extract_item_id(get_row_value(row, "ASOCIACION ML"))
    brand_name = normalize_for_compare(get_row_value(row, "MARCA"))
    model_name = normalize_for_compare(get_row_value(row, "MODELO"))
    version_name = normalize_for_compare(get_row_value(row, "VERSION"))
    engine_name = normalize_for_compare(get_row_value(row, "CILINDRADA"))
    transmission_name = normalize_for_compare(get_row_value(row, "TRANSMISION"))
    year = parse_year_value(get_row_value(row, "AÑO"))

    return (
        item_id,
        brand_name,
        model_name,
        version_name,
        engine_name,
        transmission_name,
        year,
    )


def vehicle_resolution_key(row: dict) -> tuple:
    item_id = extract_item_id(get_row_value(row, "ASOCIACION ML"))
    brand_name = normalize_for_compare(get_row_value(row, "MARCA"))
    model_name = normalize_for_compare(get_row_value(row, "MODELO"))
    version_name = normalize_for_compare(get_row_value(row, "VERSION"))
    engine_name = normalize_for_compare(get_row_value(row, "CILINDRADA"))
    transmission_name = normalize_for_compare(get_row_value(row, "TRANSMISION"))
    year = parse_year_value(get_row_value(row, "AÑO"))

    return (
        item_id,
        brand_name,
        model_name,
        version_name,
        engine_name,
        transmission_name,
        year,
    )


async def resolve_vehicle_attribute_ids(
    *,
    access_token: str,
    user_id: int | str | None,
    catalog_cache: CatalogPreloadService,
    brand_name: str,
    model_name: str,
    year: int,
    version_name: str,
    engine_name: str,
    transmission_name: str,
) -> dict[str, str | None]:
    contextual_resolver = getattr(
        catalog_cache,
        "resolve_vehicle_attribute_ids",
        None,
    )
    if contextual_resolver is not None:
        return await contextual_resolver(
            access_token=access_token,
            user_id=user_id,
            brand_name=brand_name,
            model_name=model_name,
            year=year,
            version_name=version_name,
            engine_name=engine_name,
            transmission_name=transmission_name,
        )

    return {
        "brand_id": catalog_cache.resolve_brand_id(brand_name),
        "model_id": catalog_cache.resolve_model_id(model_name),
        "year_id": catalog_cache.resolve_year_id(year),
        "version_id": catalog_cache.resolve_version_id(version_name),
        "engine_id": catalog_cache.resolve_engine_id(engine_name),
        "transmission_id": catalog_cache.resolve_transmission_id(
            transmission_name
        ),
    }


async def resolve_id_vehicle_family(*, access_token, user_id, catalog_cache, caches, metrics, **vehicle) -> dict:
    ids = await resolve_vehicle_attribute_ids(
        access_token=access_token, user_id=user_id, catalog_cache=catalog_cache, **vehicle,
    )
    labels = {"brand_id": "MARCA", "model_id": "MODELO", "year_id": "AÑO",
              "version_id": "VERSION", "engine_id": "CILINDRADA", "transmission_id": "TRANSMISION"}
    missing = [labels[key] for key in labels if not ids.get(key)]
    if missing:
        return {"count": 0, "attributes": [], "missing_fields": missing}
    count, attributes = await count_vehicle_family_products(
        access_token=access_token, user_id=user_id, caches=caches, metrics=metrics, **ids,
    )
    return {"count": count, "attributes": attributes}


async def resolve_named_vehicle_family(*, access_token, user_id, catalog_cache, caches, metrics, **vehicle) -> dict:
    names = [("BRAND", vehicle["brand_name"]), ("CAR_AND_VAN_MODEL", vehicle["model_name"]),
             ("YEAR", str(vehicle["year"])), ("CAR_AND_VAN_SUBMODEL", vehicle["version_name"]),
             ("CAR_AND_VAN_ENGINE", vehicle["engine_name"]), ("TRANSMISSION_CONTROL_TYPE", vehicle["transmission_name"])]
    attributes = [{"id": attribute, "value_name": name} for attribute, name in names]
    key = family_cache_key(attributes)
    async with caches.vehicle_family_locks.setdefault(key, asyncio.Lock()):
        cached = caches.vehicle_families.get(key)
        if cached is None:
            cached = await get_family_resolution(key)
        if (cached is not None and isinstance(cached.get("count"), int)
                and cached["count"] >= 0 and isinstance(cached.get("attributes"), list)
                and (1 <= cached["count"] <= 200
                     or cached.get("cache_expires_at", 0) > time.time())):
            metrics.cache_hits += 1
            if not 1 <= cached["count"] <= 200:
                metrics.negative_family_cache_hits += 1
            caches.vehicle_families[key] = cached
            return cached
        try:
            count = await call_ml(
                ml_client.count_vehicle_family_products, access_token=access_token,
                user_id=user_id, attributes=attributes, domain_id=settings.ml_domain_id,
                metrics=metrics, limiter=READ_RATE_LIMITER, client_managed_retry=True,
            )
        except HTTPException as exc:
            if exc.status_code != 400:
                raise
            count = 0
        result = {"count": int(count), "attributes": attributes}
        if not count:
            result = await resolve_id_vehicle_family(
                access_token=access_token, user_id=user_id, catalog_cache=catalog_cache,
                caches=caches, metrics=metrics, **vehicle,
            )
        if 1 <= result["count"] <= 200:
            caches.vehicle_families[key] = result
            await save_family_resolution(key, result)
        else:
            # Only completed catalog lookups reach this branch. HTTP, auth and
            # network failures must never become a cached absence of vehicles.
            ttl = _negative_family_ttl_seconds()
            result["cache_expires_at"] = time.time() + ttl
            caches.vehicle_families[key] = result
            await save_family_resolution(key, result, ttl_seconds=ttl)
        return result


def build_vehicle_resolution_plan(rows: list[dict]) -> tuple[list[dict], list[list[int]]]:
    unique_key_to_index: dict[tuple, int] = {}
    unique_entries: list[dict] = []
    original_indices_by_unique_index: list[list[int]] = []

    for original_idx, row in enumerate(rows):
        key = vehicle_resolution_key(row)
        unique_index = unique_key_to_index.get(key)

        if unique_index is None:
            unique_index = len(unique_entries)
            unique_key_to_index[key] = unique_index
            unique_entries.append(
                {
                    "unique_index": unique_index,
                    "row": row,
                }
            )
            original_indices_by_unique_index.append([])

        original_indices_by_unique_index[unique_index].append(original_idx)

    return unique_entries, original_indices_by_unique_index


def build_unique_rows_plan(rows: list[dict]) -> tuple[list[dict], list[list[int]]]:
    unique_key_to_index: dict[tuple, int] = {}
    unique_entries: list[dict] = []
    original_indices_by_unique_index: list[list[int]] = []

    for original_idx, row in enumerate(rows):
        key = dedup_key(row)
        unique_index = unique_key_to_index.get(key)

        if unique_index is None:
            unique_index = len(unique_entries)
            unique_key_to_index[key] = unique_index
            unique_entries.append(
                {
                    "unique_index": unique_index,
                    "row": row,
                }
            )
            original_indices_by_unique_index.append([])

        original_indices_by_unique_index[unique_index].append(original_idx)

    return unique_entries, original_indices_by_unique_index


def build_results_summary(
    final_results: list[dict],
    *,
    total_rows: int,
    total_unique_rows: int,
    duplicated_rows: int,
    metrics: JobMetrics | dict | None = None,
) -> dict:
    rows_ok = sum(1 for r in final_results if r.get("ok"))
    rows_error = len(final_results) - rows_ok

    compat_total = 0
    compat_ok = 0
    compat_error = 0
    functional_errors = 0
    technical_errors = 0

    for r in final_results:
        if r.get("error_type") == "functional":
            functional_errors += 1
        elif r.get("error_type") == "technical":
            technical_errors += 1

        details = r.get("results", [])
        if not isinstance(details, list):
            details = []

        if details:
            compat_total += len(details)
            compat_ok += sum(1 for d in details if d.get("ok"))
            compat_error += sum(1 for d in details if not d.get("ok"))
        else:
            compat_total += 1
            if r.get("ok") is True:
                compat_ok += 1
            else:
                compat_error += 1

    if metrics is None:
        metrics_payload = {}
    elif isinstance(metrics, dict):
        metrics_payload = metrics
    else:
        metrics_payload = metrics.to_dict()

    return {
        "processed_rows": total_rows,
        "unique_rows": total_unique_rows,
        "duplicated_rows": duplicated_rows,
        "success_count": rows_ok,
        "error_count": rows_error,
        "functional_errors": functional_errors,
        "technical_errors": technical_errors,
        "compatibilities_total": compat_total,
        "compatibilities_ok": compat_ok,
        "compatibilities_error": compat_error,
        "metrics": metrics_payload,
    }


def _build_error_result(
    item_id: str | None,
    reason: str,
    *,
    brand_name: str = "",
    model_name: str = "",
    version_name: str = "",
    engine_name: str = "",
    transmission_name: str = "",
    year: int | None = None,
    error_type: str = "functional",
    error_code: str = "VALIDATION_ERROR",
    results: list[dict] | None = None,
) -> dict:
    error_details = results
    if error_details is None:
        error_details = [
            {
                "ok": False,
                "year": year,
                "reason": reason,
                "error_type": error_type,
                "error_code": error_code,
                "brand_name": brand_name,
                "model_name": model_name,
                "version_name": version_name,
                "engine_name": engine_name,
                "transmission_name": transmission_name,
                "item_id": item_id,
            }
        ]

    return {
        "ok": False,
        "item_id": item_id,
        "brand_name": brand_name,
        "model_name": model_name,
        "version_name": version_name,
        "engine_name": engine_name,
        "transmission_name": transmission_name,
        "year_requested": year,
        "success_count": 0,
        "error_count": 1,
        "error_type": error_type,
        "error_code": error_code,
        "reason": reason,
        "results": error_details,
    }


async def resolve_vehicle_product_row(
    access_token: str,
    user_id: int | str | None,
    row: dict,
    catalog_cache: CatalogPreloadService,
    caches: JobCaches,
    metrics: JobMetrics,
) -> dict:
    item_id = extract_item_id(get_row_value(row, "ASOCIACION ML"))
    brand_name = normalize_text(get_row_value(row, "MARCA"))
    model_name = normalize_text(get_row_value(row, "MODELO"))
    version_name = normalize_text(get_row_value(row, "VERSION"))
    engine_name = normalize_engine(get_row_value(row, "CILINDRADA"))
    transmission_name = normalize_transmission(get_row_value(row, "TRANSMISION"))
    year = parse_year_value(get_row_value(row, "AÑO"))
    familia = normalize_text(get_row_value(row, "FAMILIA"))
    posicion_dt = normalize_text(get_row_value(row, "POSICION_DT"))
    posicion_id = normalize_text(get_row_value(row, "POSICION_ID"))

    if not item_id:
        return _build_error_result(
            None,
            "Fila sin ASOCIACION ML",
            brand_name=brand_name,
            model_name=model_name,
            version_name=version_name,
            engine_name=engine_name,
            transmission_name=transmission_name,
            year=year,
            error_code="MISSING_ITEM_ID",
        )

    try:
        required_values = {
            "MARCA": brand_name,
            "MODELO": model_name,
            "AÑO": year,
            "VERSION": version_name,
            "CILINDRADA": engine_name,
            "TRANSMISION": transmission_name,
        }
        missing_fields = [
            field_name
            for field_name, value in required_values.items()
            if value in (None, "")
        ]
        if missing_fields:
            return _build_error_result(
                item_id,
                "Faltan datos obligatorios: " + ", ".join(missing_fields),
                brand_name=brand_name,
                model_name=model_name,
                version_name=version_name,
                engine_name=engine_name,
                transmission_name=transmission_name,
                year=year,
                error_code="MISSING_REQUIRED_VEHICLE_DATA",
            )

        item_detail = await get_item_detail_cached(
            access_token=access_token,
            user_id=user_id,
            item_id=item_id,
            caches=caches,
            metrics=metrics,
        )
        category_id = normalize_text(item_detail.get("category_id"))
        user_product_id = normalize_text(item_detail.get("user_product_id"))
        if not category_id or not user_product_id:
            return _build_error_result(
                item_id,
                "La publicación no tiene category_id o user_product_id",
                brand_name=brand_name,
                model_name=model_name,
                version_name=version_name,
                engine_name=engine_name,
                transmission_name=transmission_name,
                year=year,
                error_code="MISSING_ITEM_COMPATIBILITY_TARGET",
            )

        if settings.compatibility_use_value_names:
            resolution = await resolve_named_vehicle_family(
                access_token=access_token, user_id=user_id, catalog_cache=catalog_cache,
                caches=caches, metrics=metrics, brand_name=brand_name, model_name=model_name,
                year=year, version_name=version_name, engine_name=engine_name,
                transmission_name=transmission_name,
            )
            family_product_count = resolution["count"]
            family_attributes = resolution["attributes"]
        else:
            resolution = await resolve_id_vehicle_family(
                access_token=access_token, user_id=user_id, catalog_cache=catalog_cache,
                caches=caches, metrics=metrics, brand_name=brand_name, model_name=model_name,
                year=year, version_name=version_name, engine_name=engine_name,
                transmission_name=transmission_name,
            )
            family_product_count = resolution["count"]
            family_attributes = resolution["attributes"]

        if resolution.get("missing_fields"):
            return _build_error_result(
                item_id, "No se pudieron resolver en contexto: " + ", ".join(resolution["missing_fields"]),
                brand_name=brand_name, model_name=model_name, version_name=version_name,
                engine_name=engine_name, transmission_name=transmission_name, year=year,
                error_code="CONTEXTUAL_ATTRIBUTE_NOT_FOUND",
            )

        if family_product_count == 0:
            return _build_error_result(
                item_id,
                "No se encontraron productos para la familia de vehículo indicada",
                brand_name=brand_name,
                model_name=model_name,
                version_name=version_name,
                engine_name=engine_name,
                transmission_name=transmission_name,
                year=year,
                error_type="functional",
                error_code="PRODUCT_FAMILY_NOT_FOUND",
                results=[
                    {
                        "ok": False,
                        "year": year,
                        "reason": (
                            "No se encontraron productos para la familia de "
                            "vehículo indicada"
                        ),
                        "error_type": "functional",
                        "error_code": "PRODUCT_FAMILY_NOT_FOUND",
                    }
                ],
            )

        if family_product_count > 200:
            return _build_error_result(
                item_id,
                (
                    "La familia indicada coincide con "
                    f"{family_product_count} productos y supera el máximo oficial de 200"
                ),
                brand_name=brand_name,
                model_name=model_name,
                version_name=version_name,
                engine_name=engine_name,
                transmission_name=transmission_name,
                year=year,
                error_type="functional",
                error_code="PRODUCT_FAMILY_LIMIT_EXCEEDED",
            )

        product_family = {
            "domain_id": settings.ml_domain_id,
            "creation_source": "DEFAULT",
            "attributes": family_attributes,
        }
        product_family_key = build_product_family_key(product_family)

        return {
            "ok": True,
            "item_id": item_id,
            "category_id": category_id,
            "user_product_id": user_product_id,
            "brand_name": brand_name,
            "model_name": model_name,
            "version_name": version_name,
            "engine_name": engine_name,
            "transmission_name": transmission_name,
            "year_requested": year,
            "year_processed": year,
            "year": year,
            "compatibility_mode": "product_family",
            "product_family": product_family,
            "product_family_key": product_family_key,
            "family_product_count": family_product_count,
            "familia": familia,
            "posicion_dt": posicion_dt,
            "posicion_id": posicion_id,
            "success_count": 1,
            "error_count": 0,
            "results": [
                {
                    "ok": True,
                    "year": year,
                    "compatibility_mode": "product_family",
                    "product_family_key": product_family_key,
                    "matched_products_count": family_product_count,
                }
            ],
        }

    except HTTPException as exc:
        return _build_error_result(
            item_id,
            f"HTTPException: {exc.detail}",
            brand_name=brand_name,
            model_name=model_name,
            version_name=version_name,
            engine_name=engine_name,
            transmission_name=transmission_name,
            year=year,
            error_type="technical" if _is_retryable_http_exception(exc) else "functional",
            error_code=f"HTTP_{getattr(exc, 'status_code', 'ERROR')}",
        )
    except Exception as exc:
        return _build_error_result(
            item_id,
            f"Exception: {str(exc)}",
            brand_name=brand_name,
            model_name=model_name,
            version_name=version_name,
            engine_name=engine_name,
            transmission_name=transmission_name,
            year=year,
            error_type="technical",
            error_code="ROW_PROCESSING_EXCEPTION",
        )


async def resolve_vehicle_product_row_cached(
    *, access_token: str, user_id: int | str | None, row: dict,
    catalog_cache: CatalogPreloadService, caches: JobCaches, metrics: JobMetrics,
) -> dict:
    key = vehicle_resolution_key(row)
    async with caches.resolved_vehicle_locks.setdefault(key, asyncio.Lock()):
        if key in caches.resolved_vehicles:
            metrics.cache_hits += 1
            return dict(caches.resolved_vehicles[key])
        result = await resolve_vehicle_product_row(
            access_token=access_token, user_id=user_id, row=row,
            catalog_cache=catalog_cache, caches=caches, metrics=metrics,
        )
        # Failures remain retryable on another row; cache only resolved vehicles.
        if result.get("ok"):
            caches.resolved_vehicles[key] = dict(result)
        return result


def expand_resolved_rows_to_originals(
    *,
    unique_results: list[dict],
    original_rows: list[dict],
    original_indices_by_unique_index: list[list[int]],
) -> list[dict]:
    expanded: list[dict] = [None] * len(original_rows)  # type: ignore

    for unique_index, resolved in enumerate(unique_results):
        original_indices = original_indices_by_unique_index[unique_index]

        for original_idx in original_indices:
            original_row = original_rows[original_idx]

            original_item_id = extract_item_id(get_row_value(original_row, "ASOCIACION ML"))
            brand_name = normalize_text(get_row_value(original_row, "MARCA"))
            model_name = normalize_text(get_row_value(original_row, "MODELO"))
            version_name = normalize_text(get_row_value(original_row, "VERSION"))
            engine_name = normalize_engine(get_row_value(original_row, "CILINDRADA"))
            transmission_name = normalize_transmission(get_row_value(original_row, "TRANSMISION"))
            year = parse_year_value(get_row_value(original_row, "AÑO"))

            row_copy = dict(resolved)

            # MUY IMPORTANTE: sobreescribir con los valores originales de la fila
            row_copy["item_id"] = original_item_id
            row_copy["brand_name"] = brand_name
            row_copy["model_name"] = model_name
            row_copy["version_name"] = version_name
            row_copy["engine_name"] = engine_name
            row_copy["transmission_name"] = transmission_name
            row_copy["year"] = year
            row_copy["year_requested"] = year
            row_copy["year_processed"] = year
            row_copy["original_row_index"] = original_idx
            row_copy["was_duplicated_vehicle"] = len(original_indices) > 1

            # Propagar columnas de restricción desde la fila original
            row_copy["familia"] = normalize_text(get_row_value(original_row, "FAMILIA"))
            row_copy["posicion_dt"] = normalize_text(get_row_value(original_row, "POSICION_DT"))
            row_copy["posicion_id"] = normalize_text(get_row_value(original_row, "POSICION_ID"))

            expanded[original_idx] = row_copy

    return [
        row if row is not None else {
            "ok": False,
            "reason": "Resultado expandido faltante",
            "error_type": "technical",
            "error_code": "MISSING_EXPANDED_RESULT",
            "results": [],
        }
        for row in expanded
    ]

async def process_unique_rows_chunk(
    access_token: str,
    user_id: int | str | None,
    unique_entries: list[dict],
    catalog_cache: CatalogPreloadService,
    on_progress: Callable[[int], Awaitable[None]] | None = None,
) -> dict:
    caches = JobCaches()
    metrics = JobMetrics()
    if getattr(catalog_cache, "call_ml", None) is None:
        catalog_cache.call_ml = call_ml
    catalog_cache.metrics = metrics

    max_concurrency = settings.compatibility_max_concurrency
    progress_every = max(1, int(_settings_value("chunk_progress_update_every", 25)))

    semaphore = asyncio.Semaphore(max_concurrency)
    progress_lock = asyncio.Lock()

    total_entries = len(unique_entries)
    row_results: list[dict | None] = [None] * total_entries
    completed = 0

    if total_entries == 0:
        summary = build_results_summary(
            [],
            total_rows=0,
            total_unique_rows=0,
            duplicated_rows=0,
            metrics=metrics,
        )
        summary["processed_unique_rows"] = 0
        return {
            "results": [],
            "summary": summary,
        }

    async def worker(pos: int, entry: dict):
        nonlocal completed

        async with semaphore:
            result = await resolve_vehicle_product_row_cached(
                access_token=access_token,
                user_id=user_id,
                row=entry["row"],
                catalog_cache=catalog_cache,
                caches=caches,
                metrics=metrics,
            )

            result["unique_index"] = entry["unique_index"]
            row_results[pos] = result

            should_report = False
            completed_snapshot = 0

            async with progress_lock:
                completed += 1
                completed_snapshot = completed
                should_report = (
                    on_progress is not None
                    and (
                        completed_snapshot % progress_every == 0
                        or completed_snapshot == total_entries
                    )
                )

            if should_report and on_progress is not None:
                try:
                    await on_progress(completed_snapshot)
                except Exception:
                    pass

    await prefetch_item_details(
        access_token=access_token, user_id=user_id,
        rows=[entry["row"] for entry in unique_entries], caches=caches, metrics=metrics,
    )
    await asyncio.gather(*(worker(i, entry) for i, entry in enumerate(unique_entries)))

    final_results = [
        r if r is not None else {
            "ok": False,
            "reason": "Resultado faltante",
            "error_type": "technical",
            "error_code": "MISSING_RESULT",
            "results": [],
        }
        for r in row_results
    ]

    summary = build_results_summary(
        final_results,
        total_rows=total_entries,
        total_unique_rows=total_entries,
        duplicated_rows=0,
        metrics=metrics,
    )
    summary["processed_unique_rows"] = total_entries

    return {
        "results": final_results,
        "summary": summary,
    }


async def process_rows_for_job(
    job_id: str,
    access_token: str,
    user_id: int | str | None,
    rows: list[dict],
    *,
    catalog_cache: CatalogPreloadService | None = None,
    caches: JobCaches | None = None,
    metrics: JobMetrics | None = None,
    manage_job_updates: bool = True,
    on_progress: ProgressCallback | None = None,
) -> dict:
    caches = caches or JobCaches()
    metrics = metrics or JobMetrics()
    catalog_data = None

    if catalog_cache is None:
        catalog_cache = CatalogPreloadService(call_ml=call_ml, metrics=metrics)

        if manage_job_updates:
            JobStore.update(
                job_id,
                progress=3,
                message="Preparando catálogo de Mercado Libre...",
            )

        if not settings.compatibility_use_value_names:
            catalog_data = await catalog_cache.preload_all(
                access_token,
                user_id=user_id,
            )

    if manage_job_updates and catalog_data is not None:
        JobStore.update(
            job_id,
            progress=10,
            message="Catálogo preparado. Iniciando resolución de vehículos...",
            metrics={
                **metrics.to_dict(),
                "catalog_preload": (
                    catalog_data.stats() if hasattr(catalog_data, "stats") else {}
                ),
            },
        )

    total_rows = len(rows)

    unique_entries, original_indices_by_unique_index = build_vehicle_resolution_plan(rows)
    total_unique_rows = len(unique_entries)
    duplicated_rows = total_rows - total_unique_rows

    if total_unique_rows == 0:
        if manage_job_updates:
            JobStore.update(
                job_id,
                progress=95,
                message="No hay filas válidas para procesar",
                metrics=metrics.to_dict(),
            )
        return {
            "results": [],
            "summary": {
                "processed_rows": 0,
                "unique_rows": 0,
                "duplicated_rows": 0,
                "success_count": 0,
                "error_count": 0,
                "functional_errors": 0,
                "technical_errors": 0,
                "compatibilities_total": 0,
                "compatibilities_ok": 0,
                "compatibilities_error": 0,
                "metrics": metrics.to_dict(),
            },
        }

    semaphore = asyncio.Semaphore(settings.compatibility_max_concurrency)
    progress_lock = asyncio.Lock()

    completed = 0
    unique_results: list[dict | None] = [None] * total_unique_rows

    async def worker(pos: int, entry: dict):
        nonlocal completed

        async with semaphore:
            result = await resolve_vehicle_product_row_cached(
                access_token=access_token,
                user_id=user_id,
                row=entry["row"],
                catalog_cache=catalog_cache,
                caches=caches,
                metrics=metrics,
            )
            unique_results[pos] = result

            async with progress_lock:
                completed += 1
                should_report = (
                    completed % PROGRESS_UPDATE_EVERY == 0
                    or completed == total_unique_rows
                )
                if manage_job_updates and should_report:
                    progress = 10 + int((completed / total_unique_rows) * 85)
                    JobStore.update(
                        job_id,
                        progress=progress,
                        processed_rows=completed,
                        message=(
                            f"Procesando archivo: {completed}/{total_unique_rows} "
                            f"vehículos resueltos"
                        ),
                    )

            if on_progress is not None and should_report:
                try:
                    await on_progress(completed)
                except Exception:
                    pass

    await prefetch_item_details(
        access_token=access_token, user_id=user_id,
        rows=[entry["row"] for entry in unique_entries], caches=caches, metrics=metrics,
    )
    await asyncio.gather(*(worker(i, entry) for i, entry in enumerate(unique_entries)))

    final_unique_results = [
        r if r is not None else {
            "ok": False,
            "reason": "La fila no devolvió resultado",
            "error_type": "technical",
            "error_code": "MISSING_RESULT",
            "results": [],
        }
        for r in unique_results
    ]

    expanded_results = expand_resolved_rows_to_originals(
        unique_results=final_unique_results,
        original_rows=rows,
        original_indices_by_unique_index=original_indices_by_unique_index,
    )

    if manage_job_updates:
        metrics_payload = metrics.to_dict()
        if catalog_data is not None:
            metrics_payload = {
                **metrics_payload,
                "catalog_preload": (
                    catalog_data.stats() if hasattr(catalog_data, "stats") else {}
                ),
            }
        JobStore.update(
            job_id,
            progress=95,
            message="Preparando resumen final...",
            metrics=metrics_payload,
        )

    summary = build_results_summary(
        expanded_results,
        total_rows=total_rows,
        total_unique_rows=total_unique_rows,
        duplicated_rows=duplicated_rows,
        metrics=metrics,
    )

    return {
        "results": expanded_results,
        "summary": summary,
    }
