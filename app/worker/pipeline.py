"""Этап DLP в воркере.

Один POST с одним пакетом и, при необходимости, опрос до done/failed.
allow/mask оставляют операцию в pending со stage=ready_for_model: вызов модели
относится к задаче 8. block завершает операцию blocked/DLP_POLICY, ошибки DLP -
failed с точным кодом.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime
from typing import Any

from app.domain.models import DlpCheckResult

from .. import storage
from ..config import Settings
from .dlp_client import DlpClient, DlpClientError, DlpResult
from .dlp_context import CheckedContext, check_and_restore_context
from .dlp_package import DlpPackage, build_package

log = logging.getLogger(__name__)

_FAILED_MESSAGE = "Request could not be processed"


def _terminal_fields(settings: Settings) -> dict[str, Any]:
    now = time.time()
    return {
        "updated_at": now,
        "result_expires_at": int(now) + settings.result_ttl_s,
        "stage": None,
    }


def _clear_sensitive(record: dict[str, Any]) -> None:
    record["text"] = ""
    record["context"] = []
    record["attachments"] = []
    record.pop("masked_messages", None)


def _finish_failed(
    client: Any,
    settings: Settings,
    request_id: str,
    code: str,
) -> dict[str, Any] | None:
    def mutate(record: dict[str, Any]) -> None:
        record.update(_terminal_fields(settings))
        record["status"] = "failed"
        record["error"] = {"code": code, "message": _FAILED_MESSAGE}
        _clear_sensitive(record)

    record = storage.update_request(client, request_id, mutate, settings.result_ttl_s)
    log.info("worker: request failed request_id=%s code=%s", request_id, code)
    return record


def _finish_blocked(
    client: Any,
    settings: Settings,
    request_id: str,
    result: DlpResult,
) -> dict[str, Any] | None:
    def mutate(record: dict[str, Any]) -> None:
        record.update(_terminal_fields(settings))
        record["status"] = "blocked"
        record["reason_code"] = "DLP_POLICY"
        record["dlp_expires_at"] = result.expires_at
        _clear_sensitive(record)

    record = storage.update_request(client, request_id, mutate, settings.result_ttl_s)
    log.info("worker: request blocked request_id=%s reason_code=DLP_POLICY", request_id)
    return record


def _created_at_ts(record: dict[str, Any]) -> float | None:
    raw = record.get("created_at")
    if not isinstance(raw, str):
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _timed_out(
    record: dict[str, Any],
    settings: Settings,
    now: float,
    *,
    check_queue_wait: bool,
) -> bool:
    created_at = _created_at_ts(record)
    if created_at is None:
        return False
    age = now - created_at
    if check_queue_wait and age > settings.queue_wait_timeout_s:
        return True
    return age > settings.operation_deadline_s


def _restore_context(package: DlpPackage, result: DlpResult) -> CheckedContext | None:
    if result.incident is None:
        return None
    expires_at: datetime | None = None
    if result.expires_at is not None:
        try:
            expires_at = datetime.fromisoformat(result.expires_at.replace("Z", "+00:00"))
        except ValueError:
            return None
    dlp_result = DlpCheckResult(
        request_id=result.request_id,
        status="done",
        verdict=result.verdict,
        fragments=result.fragments,
        incident=result.incident,
        expires_at=expires_at,
        asynchronous=result.asynchronous,
    )
    outcome = check_and_restore_context(package, dlp_result)
    if outcome.status != "approved" or outcome.context is None:
        return None
    return outcome.context


def _apply_result(
    record: dict[str, Any],
    package: DlpPackage,
    result: DlpResult,
    context: CheckedContext,
) -> None:
    fragments = {item.id: item.text for item in result.fragments}
    message_part = next((part for part in package.parts if part.source == "message"), None)
    record["text"] = fragments.get(message_part.id, record.get("text", "")) if message_part else ""
    record["masked_messages"] = [
        {"role": message.role, "content": message.content} for message in context.messages
    ]
    record["verdict"] = result.verdict
    record["dlp_expires_at"] = result.expires_at
    record["stage"] = "ready_for_model"
    record["updated_at"] = time.time()


def process_request(
    client: Any,
    dlp: DlpClient,
    settings: Settings,
    request_id: str,
) -> dict[str, Any] | None:
    record = storage.get_request(client, request_id)
    if record is None:
        log.warning("worker: record missing request_id=%s", request_id)
        return None
    if record.get("status") != "pending" or record.get("stage") == "ready_for_model":
        log.info(
            "worker: skip request_id=%s status=%s stage=%s",
            request_id,
            record.get("status"),
            record.get("stage"),
        )
        return record

    if _timed_out(record, settings, time.time(), check_queue_wait=True):
        return _finish_failed(client, settings, request_id, "TIMEOUT")

    package = build_package(record)
    try:
        result = dlp.check(package)
    except DlpClientError as exc:
        return _finish_failed(client, settings, request_id, exc.code)
    except Exception as exc:  # noqa: BLE001 - операция должна получить терминальный статус
        log.error(
            "worker: unexpected dlp error request_id=%s type=%s",
            request_id,
            type(exc).__name__,
        )
        return _finish_failed(client, settings, request_id, "INTERNAL_ERROR")

    if _timed_out(record, settings, time.time(), check_queue_wait=False):
        return _finish_failed(client, settings, request_id, "TIMEOUT")

    if result.verdict == "block":
        return _finish_blocked(client, settings, request_id, result)

    context = _restore_context(package, result)
    if context is None:
        return _finish_failed(client, settings, request_id, "DLP_INVALID_RESPONSE")

    def mutate(updated: dict[str, Any]) -> None:
        _apply_result(updated, package, result, context)

    updated = storage.update_request(
        client,
        request_id,
        mutate,
        settings.request_raw_ttl_s,
    )
    if updated is not None:
        log.info(
            "worker: dlp stage complete request_id=%s verdict=%s stage=ready_for_model",
            request_id,
            result.verdict,
        )
    return updated
