from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Literal, Protocol, runtime_checkable

K3Role = Literal["system", "user", "assistant"]
FinishReason = Literal["stop", "length", "content_filter", "unknown"]
ProviderOutcome = Literal["not_sent", "rejected", "unknown", "accepted"]
DlpVerdict = Literal["allow", "mask", "block"]

K3_ALLOWED_ROLES: frozenset[str] = frozenset({"system", "user", "assistant"})
PROVIDER_OUTCOMES: frozenset[str] = frozenset({"not_sent", "rejected", "unknown", "accepted"})


def utc_now() -> datetime:
    return datetime.now(UTC)


def estimate_tokens(texts: Sequence[str]) -> int:
    """Conservative estimate: two UTF-8 bytes per token plus per-message overhead."""
    return 8 + sum(max(1, (len(part.encode("utf-8")) + 1) // 2) + 6 for part in texts)


@dataclass(frozen=True)
class Usage:
    input_tokens: int | None
    output_tokens: int | None

    def __post_init__(self) -> None:
        for name, val in (("input_tokens", self.input_tokens), ("output_tokens", self.output_tokens)):
            if val is not None and (type(val) is not int or val < 0):
                raise ValueError(f"{name} must be a non-negative int or None")


@dataclass(frozen=True)
class Capability:
    provider_id: str
    model_id: str
    supported_parameters: frozenset[str]
    context_window: int | None
    max_output_tokens: int | None
    supports_usage: bool
    available: bool
    display_name: str = ""
    supports_system_role: bool = True

    def __post_init__(self) -> None:
        if not self.provider_id or not self.model_id:
            raise ValueError("provider_id and model_id must be non-empty")
        if not self.display_name:
            object.__setattr__(self, "display_name", self.model_id)


@dataclass(frozen=True)
class Message:
    role: K3Role
    content: str


@dataclass(frozen=True)
class CheckedRequest:
    request_id: str
    model_id: str
    messages: tuple[Message, ...]
    temperature: float | None = None
    max_output_tokens: int | None = None


@dataclass(frozen=True)
class Completion:
    request_id: str
    model_id: str
    text: str
    usage: Usage
    finish_reason: FinishReason


class ProviderError(Exception):
    def __init__(
        self,
        code: str,
        message: str,
        retryable: bool,
        outcome: ProviderOutcome,
    ) -> None:
        if outcome not in PROVIDER_OUTCOMES:
            raise ValueError(f"Unsupported outcome: {outcome}")
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.outcome: ProviderOutcome = outcome


@runtime_checkable
class ProviderAdapter(Protocol):
    async def capabilities(self) -> Sequence[Capability]: ...
    async def complete(self, request: CheckedRequest) -> Completion: ...
    async def aclose(self) -> None: ...


@dataclass(frozen=True)
class ModelPreference:
    mode: Literal["auto", "required"] = "auto"
    model_id: str | None = None

    def __post_init__(self) -> None:
        if self.mode == "required" and (not isinstance(self.model_id, str) or not self.model_id.strip()):
            raise ValueError("required mode requires non-empty model_id")


@dataclass(frozen=True)
class DlpFragment:
    id: str
    text: str


@dataclass(frozen=True)
class DlpIncident:
    detected: bool
    entity_counts: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class DlpCheckResult:
    request_id: str
    status: Literal["done", "failed"]
    verdict: DlpVerdict | None = None
    fragments: tuple[DlpFragment, ...] = ()
    incident: DlpIncident | None = None
    expires_at: datetime | None = None
    asynchronous: bool = False
    error_code: str | None = None


@dataclass(frozen=True)
class Attachment:
    attachment_id: str
    text: str


@dataclass(frozen=True)
class RouterJob:
    request_id: str
    chat_id: str
    actor_id: str
    text: str
    model_preference: ModelPreference = field(default_factory=ModelPreference)
    allowed_model_ids: tuple[str, ...] = ()
    context: tuple[Message, ...] = ()
    attachments: tuple[Attachment, ...] = ()


@dataclass(frozen=True)
class TerminalResult:
    request_id: str
    chat_id: str
    status: Literal["done", "blocked", "failed"]
    model_id: str | None = None
    answer: str | None = None
    usage: Usage | None = None
    reason_code: str | None = None
    error_code: str | None = None
    error_message: str | None = None
