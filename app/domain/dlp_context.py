"""Восстановление проверенного контекста из ответа DLP.

CheckedContext создаётся только этой функцией после успешной проверки ответа
DLP. В сообщения попадает только текст из ответа DLP; исходные тексты, карты
замен и служебные поля сюда не передаются.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

from app.domain.models import DlpCheckResult, Message, utc_now
from app.domain.security_gate import evaluate_dlp_result
from app.domain.dlp_package import DlpPackage, PackagePart


class _CheckedContextToken:
    __slots__ = ()


_TOKEN = _CheckedContextToken()


@dataclass(frozen=True)
class CheckedContext:
    messages: tuple[Message, ...]
    _token: object = field(repr=False, compare=False)

    def __post_init__(self) -> None:
        if not isinstance(self._token, _CheckedContextToken):
            raise TypeError("CheckedContext can only be created after DLP validation")


@dataclass(frozen=True)
class CheckedContextResult:
    status: Literal["approved", "blocked", "failed"]
    code: str | None
    context: CheckedContext | None
    expires_at: datetime | None


def _fallback_parts(package: DlpPackage) -> tuple[PackagePart, ...]:
    return tuple(
        PackagePart(id=item.id, role="user", source="message", order=index)
        for index, item in enumerate(package.fragments)
    )


def _restore(package: DlpPackage, result: DlpCheckResult) -> CheckedContext | None:
    parts = package.parts or _fallback_parts(package)
    if len(parts) != len(result.fragments) or len(parts) != len(package.fragments):
        return None
    checked = {item.id: item.text for item in result.fragments}
    messages: list[Message] = []
    for part in parts:
        checked_text = checked.get(part.id)
        if checked_text is None:
            return None
        role: Literal["user", "assistant"] = "user"
        if part.source == "history":
            role = part.role
        messages.append(Message(role, checked_text))
    return CheckedContext(tuple(messages), _TOKEN)


def check_and_restore_context(
    package: DlpPackage,
    dlp_result: DlpCheckResult,
    *,
    now: datetime | None = None,
) -> CheckedContextResult:
    """Проверяет ответ DLP и возвращает проверенный контекст для адаптера."""
    gate = evaluate_dlp_result(
        request_id=package.request_id,
        original_fragments=package.fragments,
        dlp_result=dlp_result,
        now=now or utc_now(),
    )
    if gate.status != "approved":
        return CheckedContextResult(
            status=gate.status,
            code=gate.code,
            context=None,
            expires_at=gate.expires_at,
        )

    context = _restore(package, dlp_result)
    if context is None:
        return CheckedContextResult(
            status="failed",
            code="DLP_INVALID_RESPONSE",
            context=None,
            expires_at=gate.expires_at,
        )
    return CheckedContextResult(
        status="approved",
        code=gate.code,
        context=context,
        expires_at=gate.expires_at,
    )
