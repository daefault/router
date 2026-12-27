from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
import logging
import time

from app.application.ports import DlpClientPort, JobStorePort
from app.core.config import RouterSettings
from app.core.errors import ErrorCode, safe_message_for
from app.core.safe_logging import get_safe_logger, log_safe_event
from app.domain.models import (
    Capability,
    CheckedRequest,
    DlpCheckResult,
    ProviderAdapter,
    ProviderError,
    RouterJob,
    TerminalResult,
    utc_now,
)
from app.domain.routing_policy import select_single_model
from app.worker.dlp_context import check_and_restore_context
from app.worker.dlp_package import PackageLimitError, build_package

_ADAPTER_CODE_MAP: dict[str, str] = {
    "MODEL_UNAVAILABLE": ErrorCode.MODEL_UNAVAILABLE.value,
    "INVALID_MODEL": ErrorCode.MODEL_UNAVAILABLE.value,
    "RATE_LIMITED": ErrorCode.MODEL_UNAVAILABLE.value,
    "PROVIDER_TIMEOUT": ErrorCode.PROVIDER_TIMEOUT.value,
    "UNSUPPORTED_CAPABILITY": ErrorCode.UNSUPPORTED_CAPABILITY.value,
    "PROVIDER_ERROR": ErrorCode.PROVIDER_ERROR.value,
    "UNKNOWN_OUTCOME": ErrorCode.UNKNOWN_OUTCOME.value,
}


class RequestProcessor:
    """Runs one queued job: DLP check -> Sprint 2 single-model gate -> K3 complete -> save result."""

    def __init__(
        self,
        *,
        settings: RouterSettings,
        dlp_client: DlpClientPort,
        provider_adapter: ProviderAdapter,
        job_store: JobStorePort,
        clock: Callable[[], datetime] = utc_now,
        monotonic: Callable[[], float] = time.monotonic,
        logger: logging.Logger | None = None,
    ) -> None:
        self._settings = settings
        self._dlp = dlp_client
        self._adapter = provider_adapter
        self._jobs = job_store
        self._clock = clock
        self._monotonic = monotonic
        self._logger = logger or get_safe_logger("router.worker")
        self._catalog: tuple[Capability, ...] = ()

    async def refresh_catalog(self) -> tuple[Capability, ...]:
        caps = tuple(await self._adapter.capabilities())
        seen: set[str] = set()
        for cap in caps:
            if cap.model_id in seen:
                raise ValueError(f"Duplicate model_id in adapter catalog: {cap.model_id}")
            seen.add(cap.model_id)
        self._catalog = caps
        return self._catalog

    def list_models(self) -> tuple[Capability, ...]:
        return self._catalog

    async def process(self, job: RouterJob) -> TerminalResult:
        existing = self._jobs.get_terminal(job.request_id)
        if existing is not None:
            return existing

        started = self._monotonic()
        deadline = started + self._settings.operation_deadline_seconds

        record = {
            "request_id": job.request_id,
            "text": job.text,
            "context": [{"role": message.role, "content": message.content} for message in job.context],
            "attachments": [
                {"attachment_id": item.attachment_id, "text": item.text} for item in job.attachments
            ],
        }
        try:
            package = build_package(record)
        except (PackageLimitError, ValueError):
            return self._finish_fail(job, ErrorCode.CONTEXT_UNSAFE.value, started)
        if not package.fragments:
            return self._finish_fail(job, ErrorCode.CONTEXT_UNSAFE.value, started)

        try:
            dlp_res = await self._dlp.check_batch(
                job.request_id, package.fragments, self._settings.dlp_deadline_seconds
            )
        except Exception:
            dlp_res = DlpCheckResult(job.request_id, "failed", error_code=ErrorCode.DLP_UNAVAILABLE.value)

        outcome = check_and_restore_context(package, dlp_res, now=self._clock())
        log_safe_event(
            self._logger, "dlp_checked", request_id=job.request_id, status=outcome.status, code=outcome.code
        )

        if outcome.status == "blocked":
            res = TerminalResult(job.request_id, job.chat_id, "blocked", reason_code=ErrorCode.DLP_POLICY.value)
            return self._commit(job, res, started)
        if outcome.status != "approved" or outcome.context is None:
            return self._finish_fail(job, outcome.code or ErrorCode.DLP_UNAVAILABLE.value, started)

        if self._monotonic() >= deadline:
            return self._finish_fail(job, ErrorCode.TIMEOUT.value, started)
        if outcome.expires_at is not None and outcome.expires_at <= self._clock():
            return self._finish_fail(job, ErrorCode.DLP_EXPIRED.value, started)

        checked_messages = outcome.context.messages
        choice = select_single_model(
            preference=job.model_preference,
            allowed_model_ids=job.allowed_model_ids,
            catalog=self._catalog,
            default_model_id=self._settings.default_model_id,
            checked_messages=checked_messages,
            default_max_output_tokens=self._settings.default_max_output_tokens,
        )
        if choice.capability is None:
            return self._finish_fail(job, choice.error_code or ErrorCode.MODEL_UNAVAILABLE.value, started)

        cap = choice.capability
        checked_req = CheckedRequest(
            request_id=job.request_id,
            model_id=cap.model_id,
            messages=checked_messages,
            max_output_tokens=choice.max_output_tokens,
        )

        try:
            completion = await self._adapter.complete(checked_req)
        except ProviderError as err:
            code = (
                ErrorCode.UNKNOWN_OUTCOME.value
                if err.outcome == "unknown"
                else _ADAPTER_CODE_MAP.get(err.code, ErrorCode.PROVIDER_ERROR.value)
            )
            return self._finish_fail(job, code, started, model_id=cap.model_id)
        except Exception:
            return self._finish_fail(job, ErrorCode.UNKNOWN_OUTCOME.value, started, model_id=cap.model_id)

        valid = (
            completion.request_id == job.request_id
            and completion.model_id == cap.model_id
            and completion.finish_reason in ("stop", "length", "unknown")
            and isinstance(completion.text, str)
            and bool(completion.text)
        )
        if not valid:
            return self._finish_fail(job, ErrorCode.PROVIDER_ERROR.value, started, model_id=cap.model_id)

        res = TerminalResult(
            request_id=job.request_id,
            chat_id=job.chat_id,
            status="done",
            model_id=cap.model_id,
            answer=completion.text,
            usage=completion.usage,
        )
        return self._commit(job, res, started)

    def _finish_fail(
        self, job: RouterJob, code: str, started: float, *, model_id: str | None = None
    ) -> TerminalResult:
        res = TerminalResult(
            request_id=job.request_id,
            chat_id=job.chat_id,
            status="failed",
            model_id=model_id,
            error_code=code,
            error_message=safe_message_for(code),
        )
        return self._commit(job, res, started)

    def _commit(self, job: RouterJob, res: TerminalResult, started: float) -> TerminalResult:
        self._jobs.save_terminal(job.request_id, res)
        log_safe_event(
            self._logger,
            "request_finished",
            request_id=job.request_id,
            status=res.status,
            code=res.error_code or res.reason_code or "OK",
            duration_ms=int((self._monotonic() - started) * 1000),
        )
        return res
