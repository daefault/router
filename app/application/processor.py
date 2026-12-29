from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime
import logging

from app.application.ports import DlpClientPort
from app.core.config import RouterSettings
from app.core.errors import ErrorCode, safe_message_for
from app.core.safe_logging import get_safe_logger, log_safe_event
from app.domain.models import (
    Capability,
    CheckedRequest,
    Completion,
    DlpCheckResult,
    ProviderAdapter,
    ProviderError,
    RouterJob,
    TerminalResult,
    utc_now,
)
from app.domain.dlp_context import check_and_restore_context
from app.domain.dlp_package import PackageLimitError, build_package
from app.domain.operation import JobLease
from app.domain.routing_policy import select_single_model

_ADAPTER_CODE_MAP: dict[str, str] = {
    "MODEL_UNAVAILABLE": ErrorCode.MODEL_UNAVAILABLE.value,
    "INVALID_MODEL": ErrorCode.MODEL_UNAVAILABLE.value,
    "RATE_LIMITED": ErrorCode.MODEL_UNAVAILABLE.value,
    "PROVIDER_TIMEOUT": ErrorCode.PROVIDER_TIMEOUT.value,
    "UNSUPPORTED_CAPABILITY": ErrorCode.UNSUPPORTED_CAPABILITY.value,
    "PROVIDER_ERROR": ErrorCode.PROVIDER_ERROR.value,
    "UNKNOWN_OUTCOME": ErrorCode.UNKNOWN_OUTCOME.value,
}


def failed_result(
    source: RouterJob | JobLease, code: str, *, model_id: str | None = None
) -> TerminalResult:
    return TerminalResult(
        request_id=source.request_id,
        chat_id=source.chat_id,
        status="failed",
        model_id=model_id,
        error_code=str(code),
        error_message=safe_message_for(code),
    )


class RequestProcessor:
    """Runs one job: DLP check -> Sprint 2 single-model gate -> K3 complete.

    Only decides how the job ends. Queue, lease and saving the result belong to RequestWorker.
    """

    def __init__(
        self,
        *,
        settings: RouterSettings,
        dlp_client: DlpClientPort,
        provider_adapter: ProviderAdapter,
        clock: Callable[[], datetime] = utc_now,
        logger: logging.Logger | None = None,
    ) -> None:
        self._settings = settings
        self._dlp = dlp_client
        self._adapter = provider_adapter
        self._clock = clock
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

    async def process(
        self,
        job: RouterJob,
        *,
        deadline: datetime,
        mark_dispatching: Callable[[], Awaitable[None]],
    ) -> TerminalResult:
        """mark_dispatching записывает отметку на диск и бросает исключение, если задачу забрали."""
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
            return failed_result(job, ErrorCode.CONTEXT_UNSAFE)
        if not package.fragments:
            return failed_result(job, ErrorCode.CONTEXT_UNSAFE)

        remaining = (deadline - self._clock()).total_seconds()
        if remaining <= 0:
            return failed_result(job, ErrorCode.TIMEOUT)
        try:
            dlp_res = await self._dlp.check_batch(
                job.request_id,
                package.fragments,
                min(self._settings.dlp_deadline_seconds, remaining),
            )
        except Exception:
            dlp_res = DlpCheckResult(job.request_id, "failed", error_code=ErrorCode.DLP_UNAVAILABLE.value)

        outcome = check_and_restore_context(package, dlp_res, now=self._clock())
        log_safe_event(
            self._logger, "dlp_checked", request_id=job.request_id, status=outcome.status, code=outcome.code
        )

        if outcome.status == "blocked":
            return TerminalResult(
                job.request_id, job.chat_id, "blocked", reason_code=ErrorCode.DLP_POLICY.value
            )
        # Сначала общий срок: если он вышел, код TIMEOUT, даже когда из-за него оборвали DLP.
        if self._clock() >= deadline:
            return failed_result(job, ErrorCode.TIMEOUT)
        if outcome.status != "approved" or outcome.context is None:
            return failed_result(job, outcome.code or ErrorCode.DLP_UNAVAILABLE)
        if outcome.expires_at is not None and outcome.expires_at <= self._clock():
            return failed_result(job, ErrorCode.DLP_EXPIRED)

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
            return failed_result(job, choice.error_code or ErrorCode.MODEL_UNAVAILABLE)

        cap = choice.capability
        checked_req = CheckedRequest(
            request_id=job.request_id,
            model_id=cap.model_id,
            messages=checked_messages,
            max_output_tokens=choice.max_output_tokens,
        )

        await mark_dispatching()
        try:
            completion = await self._adapter.complete(checked_req)
        except ProviderError as err:
            code = (
                ErrorCode.UNKNOWN_OUTCOME.value
                if err.outcome == "unknown"
                else _ADAPTER_CODE_MAP.get(err.code, ErrorCode.PROVIDER_ERROR.value)
            )
            return failed_result(job, code, model_id=cap.model_id)
        except Exception:
            return failed_result(job, ErrorCode.UNKNOWN_OUTCOME, model_id=cap.model_id)

        valid = (
            isinstance(completion, Completion)
            and completion.request_id == job.request_id
            and completion.model_id == cap.model_id
            and completion.finish_reason in ("stop", "length", "unknown")
            and isinstance(completion.text, str)
            and bool(completion.text)
        )
        if not valid:
            return failed_result(job, ErrorCode.PROVIDER_ERROR, model_id=cap.model_id)

        return TerminalResult(
            request_id=job.request_id,
            chat_id=job.chat_id,
            status="done",
            model_id=cap.model_id,
            answer=completion.text,
            usage=completion.usage,
        )
