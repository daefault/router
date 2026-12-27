from __future__ import annotations

from collections import deque
from collections.abc import Iterable, Sequence
import logging
import re
from threading import Lock
import time
from typing import Literal

from app.core.safe_logging import get_safe_logger, log_safe_event
from app.domain.models import (
    K3_ALLOWED_ROLES,
    Capability,
    CheckedRequest,
    Completion,
    ProviderError,
    Usage,
    estimate_tokens,
)

MockScenario = Literal[
    "normal",
    "unknown_finish",
    "null_usage",
    "content_filter",
    "empty_text",
    "wrong_model_binding",
    "model_unavailable",
    "invalid_model",
    "rate_limited",
    "rejected",
    "timeout_unknown",
]

_PLACEHOLDER_RE = re.compile(r"<[A-Z][A-Z0-9_]*>")


def build_default_mock_catalog() -> tuple[Capability, ...]:
    params = frozenset({"temperature", "max_output_tokens"})
    return (
        Capability("mock", "demo-model", params, 8192, 1024, True, True, "Demo model"),
        Capability("mock", "backup-model", params, 8192, 1024, True, True, "Backup model"),
        Capability("mock", "code-model", frozenset({"max_output_tokens"}), 16384, 2048, True, True, "Code model"),
        Capability("mock", "offline-model", params, 8192, 1024, True, False, "Offline model"),
    )


class MockProviderAdapter:
    """In-process K3 0.4.0 mock adapter counting calls and keeping recent requests for tests."""

    def __init__(
        self,
        catalog: Iterable[Capability] | None = None,
        *,
        default_scenario: MockScenario = "normal",
        max_records: int = 500,
        logger: logging.Logger | None = None,
    ) -> None:
        items = tuple(catalog) if catalog is not None else build_default_mock_catalog()
        self._catalog: dict[str, Capability] = {c.model_id: c for c in items}
        self._default_scenario: MockScenario = default_scenario
        self._request_scenarios: dict[str, MockScenario] = {}
        self._received: deque[CheckedRequest] = deque(maxlen=max(1, max_records))
        self._total_calls = 0
        self._closed = False
        self._lock = Lock()
        self._logger = logger or get_safe_logger("router.k3_mock")

    def set_request_scenario(self, request_id: str, scenario: MockScenario | None) -> None:
        with self._lock:
            if scenario is None:
                self._request_scenarios.pop(request_id, None)
            else:
                self._request_scenarios[request_id] = scenario

    @property
    def total_calls(self) -> int:
        with self._lock:
            return self._total_calls

    @property
    def last_requests(self) -> tuple[CheckedRequest, ...]:
        with self._lock:
            return tuple(self._received)

    async def capabilities(self) -> Sequence[Capability]:
        with self._lock:
            return tuple(self._catalog.values())

    async def aclose(self) -> None:
        with self._lock:
            self._closed = True

    async def complete(self, request: CheckedRequest) -> Completion:
        started = time.monotonic()
        try:
            completion = self._execute(request)
        except ProviderError as err:
            self._record(request.request_id, "error", err.code, started)
            raise
        self._record(request.request_id, "ok", "OK", started)
        return completion

    def _execute(self, req: CheckedRequest) -> Completion:
        with self._lock:
            if self._closed:
                raise ProviderError("PROVIDER_ERROR", "Mock adapter is closed", False, "not_sent")
            cap = self._catalog.get(req.model_id)
            scenario = self._request_scenarios.get(req.request_id, self._default_scenario)

        if not req.request_id.strip() or not req.messages:
            raise ProviderError("PROVIDER_ERROR", "request_id and messages are required", False, "not_sent")
        for msg in req.messages:
            if msg.role not in K3_ALLOWED_ROLES or not msg.content.strip():
                raise ProviderError("PROVIDER_ERROR", "Invalid message role or empty content", False, "not_sent")

        if cap is None:
            raise ProviderError("INVALID_MODEL", "Unknown model_id", False, "not_sent")
        if not cap.available:
            raise ProviderError("MODEL_UNAVAILABLE", "Requested model is unavailable", True, "not_sent")
        if any(m.role == "system" for m in req.messages) and not cap.supports_system_role:
            raise ProviderError("UNSUPPORTED_CAPABILITY", "system role not supported", False, "not_sent")

        if req.temperature is not None:
            if "temperature" not in cap.supported_parameters:
                raise ProviderError("UNSUPPORTED_CAPABILITY", "temperature not supported", False, "not_sent")
            if not (0.0 <= float(req.temperature) <= 2.0):
                raise ProviderError("PROVIDER_ERROR", "temperature out of range", False, "not_sent")

        if req.max_output_tokens is not None:
            if "max_output_tokens" not in cap.supported_parameters:
                raise ProviderError("UNSUPPORTED_CAPABILITY", "max_output_tokens not supported", False, "not_sent")
            if type(req.max_output_tokens) is not int or req.max_output_tokens < 1:
                raise ProviderError("PROVIDER_ERROR", "max_output_tokens must be positive int", False, "not_sent")
            if cap.max_output_tokens is not None and req.max_output_tokens > cap.max_output_tokens:
                raise ProviderError("UNSUPPORTED_CAPABILITY", "max_output_tokens exceeds model limit", False, "not_sent")

        in_tokens = estimate_tokens([m.content for m in req.messages])
        planned_out = req.max_output_tokens or min(256, cap.max_output_tokens or 256)
        if cap.context_window is not None and in_tokens + planned_out > cap.context_window:
            raise ProviderError("UNSUPPORTED_CAPABILITY", "Estimated size exceeds context window", False, "not_sent")

        with self._lock:
            self._received.append(req)

        if scenario == "model_unavailable":
            raise ProviderError("MODEL_UNAVAILABLE", "Simulated unavailability", True, "not_sent")
        if scenario == "invalid_model":
            raise ProviderError("INVALID_MODEL", "Simulated invalid model", False, "rejected")
        if scenario == "rate_limited":
            raise ProviderError("RATE_LIMITED", "Simulated rate limit", True, "rejected")
        if scenario == "rejected":
            raise ProviderError("PROVIDER_ERROR", "Simulated rejection", False, "rejected")
        if scenario == "timeout_unknown":
            raise ProviderError("PROVIDER_TIMEOUT", "Simulated timeout after dispatch", True, "unknown")

        masks = list(dict.fromkeys(m for msg in req.messages for m in _PLACEHOLDER_RE.findall(msg.content)))
        reply = (
            ""
            if scenario == "empty_text"
            else (
                f"[mock:{req.model_id}] Замены: {', '.join(masks)}"
                if masks
                else f"[mock:{req.model_id}] Синтетический ответ ({len(req.messages)} сообщ.)."
            )
        )
        usage = (
            Usage(None, None)
            if scenario == "null_usage" or not cap.supports_usage
            else Usage(in_tokens, estimate_tokens([reply]))
        )
        finish_reason: Literal["stop", "length", "content_filter", "unknown"] = (
            "content_filter"
            if scenario == "content_filter"
            else ("unknown" if scenario == "unknown_finish" else "stop")
        )
        return Completion(
            request_id=req.request_id,
            model_id="wrong-model-id" if scenario == "wrong_model_binding" else cap.model_id,
            text=reply,
            usage=usage,
            finish_reason=finish_reason,
        )

    def _record(self, request_id: str, status: str, code: str, started: float) -> None:
        with self._lock:
            self._total_calls += 1
        log_safe_event(
            self._logger,
            "k3_mock_complete",
            service="k3_mock",
            request_id=request_id,
            status=status,
            code=code,
            duration_ms=max(0, int((time.monotonic() - started) * 1000)),
        )
