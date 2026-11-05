import asyncio
import json
import logging
import os
import re
from typing import Any

import pandas as pd
from fastapi import HTTPException

from config import settings
from services.compatibility_service import (
    COMPATIBILITY_EXCEPTION_WRITE_RATE_LIMITER,
    COMPATIBILITY_RATE_LIMITER,
    READ_RATE_LIMITER,
    JobMetrics,
    call_ml,
    get_write_rate_policy,
)
from services.excel_service import normalize_text, open_xlsx_rows
from services.job_store import JobStore
from services.ml_client import ml_client
from services.redis_rate_limiter import CombinedRateLimiter
from services.process_chunking_service import (
    chunk_sequence,
    count_chunks,
    format_pause_minutes,
    get_compatibility_exception_chunk_pause_seconds,
    get_compatibility_chunk_size,
)

logger = logging.getLogger(__name__)

# Recovery reads also consume the compatibility allowance conservatively, so
# checking existing/uncertain writes cannot add traffic above the app budget.
EXCEPTION_VERIFICATION_RATE_LIMITER = CombinedRateLimiter(COMPATIBILITY_RATE_LIMITER, READ_RATE_LIMITER)

MLC_COLUMN_ALIASES = [
    "MLC",
    "mlc",
    "Mlc",
    "MLC-NOINFORMADAS",
    "mlc-noinformadas",
    "Mlc-NoInformadas",
    "ITEM_ID",
    "item_id",
    "Item ID",
    "ITEM ID",
]


def load_json(path: str):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_json(path: str, data) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _load_dataframe(file_path: str) -> pd.DataFrame:
    if not os.path.exists(file_path):
        raise ValueError(f"No existe el archivo: {file_path}")

    ext = os.path.splitext(file_path)[1].lower()

    try:
        if ext == ".csv":
            df = pd.read_csv(file_path)
        elif ext in (".xlsx", ".xls"):
            try:
                df = pd.read_excel(file_path, sheet_name="Hoja1", engine="openpyxl")
            except ValueError:
                excel_file = pd.ExcelFile(file_path, engine="openpyxl")
                if not excel_file.sheet_names:
                    raise ValueError("El archivo Excel no contiene hojas")
                df = pd.read_excel(
                    file_path,
                    sheet_name=excel_file.sheet_names[0],
                    engine="openpyxl",
                )
        else:
            raise ValueError("Formato no soportado. Solo se aceptan .xlsx, .xls o .csv")
    except Exception as exc:
        raise ValueError(f"No se pudo leer el archivo: {str(exc)}")

    df = df.copy()
    df.columns = [str(c).strip() for c in df.columns]
    return df


def _resolve_mlc_column(df: pd.DataFrame) -> str:
    available = {str(col).strip(): str(col).strip() for col in df.columns}
    for alias in MLC_COLUMN_ALIASES:
        if alias in available:
            return available[alias]
    raise ValueError(
        "No se encontró la columna MLC en el archivo. Columnas aceptadas: "
        + ", ".join(MLC_COLUMN_ALIASES)
    )


def _exception_item_id(value: Any) -> str | None:
    match = re.search(r"\b(ML[AMCBU]|MCO)-?(\d+)\b", normalize_text(value), re.IGNORECASE)
    return (match.group(1) + match.group(2)).upper() if match else None


def load_compatibility_exception_rows(file_path: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    def append_row(value):
        item_id = _exception_item_id(value)
        rows.append(
            {
                "item_id": item_id,
                "mlc_raw": normalize_text(value),
                "original_row_index": len(rows),
            }
        )
    if os.path.splitext(file_path)[1].lower() == ".xlsx":
        # Keep only the requested column; avoid a second workbook parse and a
        # full DataFrame for large imports. The context manager closes the file.
        with open_xlsx_rows(file_path) as (headers, values):
            column = headers.index(_resolve_mlc_column(pd.DataFrame(columns=headers)))
            for cells in values:
                append_row(cells[column] if column < len(cells) else None)
    else:
        df = _load_dataframe(file_path)
        for value in df[_resolve_mlc_column(df)].tolist():
            append_row(value)
    if not rows:
        raise ValueError("El archivo no tiene filas")
    return rows


def plan_exception_rows(rows: list[dict]) -> list[dict]:
    """One operation per listing for the whole file, with every row retained."""
    plan = []
    by_item = {}
    for index, row in enumerate(rows):
        item_id = _exception_item_id(row.get("item_id"))
        row = {**row, "item_id": item_id}
        if item_id and item_id in by_item:
            by_item[item_id]["indices"].append(index)
            continue
        entry = {"row": row, "indices": [index]}
        plan.append(entry)
        if item_id:
            by_item[item_id] = entry
    return plan


async def _process_exception_row(
    access_token: str,
    row: dict[str, Any],
    user_id: str,
    comment: str,
    metrics: JobMetrics,
) -> dict[str, Any]:
    item_id = _exception_item_id(row.get("item_id"))
    original_row_index = row.get("original_row_index")

    if not item_id:
        return {
            "ok": False,
            "item_id": None,
            "brand_name": "Sin marca",
            "model_name": "Sin modelo",
            "reason": "Fila sin valor válido en la columna MLC",
            "error_code": "MISSING_ITEM_ID",
            "comment": comment,
            "original_row_index": original_row_index,
            "results": [
                {
                    "ok": False,
                    "item_id": None,
                    "reason": "Fila sin valor válido en la columna MLC",
                    "error_code": "MISSING_ITEM_ID",
                    "original_row_index": original_row_index,
                }
            ],
        }

    try:
        response = await call_ml(
            ml_client.add_item_compatibility_exception,
            access_token,
            item_id,
            comment,
            user_id=user_id,
            metrics=metrics,
            limiter=COMPATIBILITY_EXCEPTION_WRITE_RATE_LIMITER,
            client_managed_retry=True,
            verification_rate_limiter=EXCEPTION_VERIFICATION_RATE_LIMITER,
        )
        already_applied = isinstance(response, dict) and response.get("already_applied") is True
        reason = ("Excepción existente verificada en Mercado Libre" if already_applied
                  else "Excepción informada correctamente")
        return {
            "ok": True,
            "item_id": item_id,
            "brand_name": "Mercado Libre",
            "model_name": "Compatibilidad no informada",
            "reason": reason,
            "already_applied": already_applied,
            "recovered_after_error": isinstance(response, dict) and response.get("recovered_after_error") is True,
            "comment": comment,
            "original_row_index": original_row_index,
            "ml_response": response,
            "results": [
                {
                    "ok": True,
                    "item_id": item_id,
                    "reason": reason,
                    "original_row_index": original_row_index,
                }
            ],
        }
    except HTTPException as exc:
        return {
            "ok": False,
            "item_id": item_id,
            "brand_name": "Mercado Libre",
            "model_name": "Compatibilidad no informada",
            "reason": str(exc.detail),
            "error_code": f"HTTP_{getattr(exc, 'status_code', 'ERROR')}",
            "comment": comment,
            "original_row_index": original_row_index,
            "results": [
                {
                    "ok": False,
                    "item_id": item_id,
                    "reason": str(exc.detail),
                    "error_code": f"HTTP_{getattr(exc, 'status_code', 'ERROR')}",
                    "original_row_index": original_row_index,
                }
            ],
        }
    except Exception as exc:
        return {
            "ok": False,
            "item_id": item_id,
            "brand_name": "Mercado Libre",
            "model_name": "Compatibilidad no informada",
            "reason": str(exc),
            "error_code": "UNEXPECTED_EXCEPTION",
            "comment": comment,
            "original_row_index": original_row_index,
            "results": [
                {
                    "ok": False,
                    "item_id": item_id,
                    "reason": str(exc),
                    "error_code": "UNEXPECTED_EXCEPTION",
                    "original_row_index": original_row_index,
                }
            ],
        }


async def process_compatibility_exceptions_job(
    job_id: str,
    user_id: str,
    file_path: str,
) -> dict[str, Any]:
    rows = load_compatibility_exception_rows(file_path)
    total_rows = len(rows)
    comment = settings.ml_compatibility_exception_comment
    if not isinstance(comment, str) or not comment.strip() or len(comment) > 255:
        raise ValueError("El comentario de excepción debe tener entre 1 y 255 caracteres")
    plan = plan_exception_rows(rows)
    unique_items = sum(bool(entry["row"].get("item_id")) for entry in plan)
    duplicated_rows = total_rows - len(plan)
    metrics = JobMetrics()
    chunk_size = get_compatibility_chunk_size()
    pause_seconds = get_compatibility_exception_chunk_pause_seconds()
    total_chunks = count_chunks(len(plan), chunk_size)

    JobStore.update(
        job_id,
        status="processing",
        progress=5,
        total_rows=total_rows,
        total_unique_rows=unique_items,
        total_chunks=total_chunks,
        completed_chunks=0,
        message="Preparando archivo para informar excepciones...",
    )

    if total_rows == 0:
        summary = {
            "processed_rows": 0,
            "unique_rows": 0,
            "success_count": 0,
            "error_count": 0,
            "compatibilities_total": 0,
            "compatibilities_ok": 0,
            "compatibilities_error": 0,
            "comment_used": comment,
            "metrics": metrics.to_dict(),
        }
        return {"results": [], "summary": summary}

    access_token = await ml_client.get_valid_token(int(user_id)) if unique_items else ""

    max_concurrency = settings.compatibility_max_concurrency
    write_policy = get_write_rate_policy()

    logger.info(
        "[COMPATIBILITY_EXCEPTION][POLICY] chunk_size=%s pause_seconds=%s max_concurrency=%s requests_per_second=%.4f max_requests_per_window=%s window_seconds=%s cooldown_seconds=%s",
        chunk_size,
        pause_seconds,
        max_concurrency,
        write_policy["requests_per_second"],
        write_policy["max_requests_per_window"],
        write_policy["window_seconds"],
        write_policy["cooldown_seconds"],
    )

    progress_lock = asyncio.Lock()
    results: list[dict[str, Any] | None] = [None] * total_rows
    completed = 0
    completed_unique = 0
    next_progress_update = settings.job_progress_update_every

    async def worker(
        entry: dict[str, Any],
    ) -> None:
        nonlocal completed, completed_unique, next_progress_update
        row = entry["row"]
        result = await _process_exception_row(
            access_token=access_token,
            row=row,
            user_id=user_id,
            comment=comment,
            metrics=metrics,
        )
        for position, index in enumerate(entry["indices"]):
            original_index = rows[index].get("original_row_index", index)
            results[index] = {
                **result, "original_row_index": original_index, "was_reused": position > 0,
                "results": [{**nested, "original_row_index": original_index}
                            for nested in result.get("results", [])],
            }

        async with progress_lock:
            completed += len(entry["indices"])
            completed_unique += bool(row.get("item_id"))
            if completed < next_progress_update and completed != total_rows:
                return
            next_progress_update = completed + settings.job_progress_update_every
            progress = 10 + int((completed / max(total_rows, 1)) * 85)
            JobStore.update(
                job_id,
                progress=min(progress, 95),
                processed_rows=completed,
                processed_unique_rows=completed_unique,
                metrics=metrics.to_dict(),
                message=f"Procesando archivo: {completed}/{total_rows} filas procesadas",
            )

    for chunk_number, (_, chunk_entries) in enumerate(
        chunk_sequence(plan, chunk_size),
        start=1,
    ):
        JobStore.update(
            job_id,
            message=f"Procesando bloque {chunk_number}/{total_chunks}...",
        )

        # Fixed worker pool: do not create a waiting asyncio task for every row.
        pending = iter(chunk_entries)
        async def chunk_worker() -> None:
            for entry in pending:
                await worker(entry)
        await asyncio.gather(*(chunk_worker() for _ in range(min(max_concurrency, len(chunk_entries)))))

        JobStore.update(
            job_id,
            completed_chunks=chunk_number,
            processed_rows=completed,
            processed_unique_rows=completed_unique,
            metrics=metrics.to_dict(),
            message=f"Bloque {chunk_number}/{total_chunks} completado",
        )

        if chunk_number < total_chunks and pause_seconds > 0:
            JobStore.update(
                job_id,
                message=(
                    f"Bloque {chunk_number}/{total_chunks} completado. "
                    f"Esperando {format_pause_minutes(pause_seconds)} para continuar."
                ),
            )
            await asyncio.sleep(pause_seconds)

    final_results = [
        result
        if result is not None
        else {
            "ok": False,
            "item_id": rows[index].get("item_id"),
            "brand_name": "Mercado Libre",
            "model_name": "Compatibilidad no informada",
            "reason": "La fila no devolvió resultado",
            "error_code": "MISSING_RESULT",
            "comment": comment,
            "original_row_index": rows[index].get("original_row_index"),
            "results": [],
        }
        for index, result in enumerate(results)
    ]

    success_count = sum(1 for row in final_results if row.get("ok"))
    error_count = total_rows - success_count
    unique_results = [final_results[entry["indices"][0]] for entry in plan if entry["row"].get("item_id")]

    summary = {
        "processed_rows": total_rows,
        "unique_rows": unique_items,
        "duplicated_rows": duplicated_rows,
        "reported_items": sum(bool(row.get("ok")) for row in unique_results),
        "newly_reported_items": sum(bool(row.get("ok")) and not row.get("already_applied") for row in unique_results),
        "already_reported_items": sum(bool(row.get("ok")) and bool(row.get("already_applied")) for row in unique_results),
        "recovered_items": sum(bool(row.get("recovered_after_error")) for row in unique_results),
        "success_count": success_count,
        "error_count": error_count,
        "compatibilities_total": total_rows,
        "compatibilities_ok": success_count,
        "compatibilities_error": error_count,
        "comment_used": comment,
        "metrics": metrics.to_dict(),
    }

    result_path = os.path.join(settings.upload_dir, f"{job_id}_compatibility_exceptions_result.json")
    save_json(result_path, final_results)

    JobStore.update(
        job_id,
        status="success",
        progress=100,
        result_path=result_path,
        summary=summary,
        processed_rows=total_rows,
        processed_unique_rows=unique_items,
        metrics=metrics.to_dict(),
        message=f"Carga finalizada: {success_count} filas correctas y {error_count} con error",
    )

    return {"results": final_results, "summary": summary}
