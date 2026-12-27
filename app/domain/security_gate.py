from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from app.domain.models import DlpCheckResult, DlpFragment, Message, utc_now

_DLP_ERROR_CODES = frozenset({"DLP_UNAVAILABLE", "DLP_INVALID_RESPONSE", "DLP_TIMEOUT", "DLP_EXPIRED"})


@dataclass(frozen=True)
class DlpGateResult:
    status: Literal["approved", "blocked", "failed"]
    code: str | None = None
    messages: tuple[Message, ...] = ()
    expires_at: datetime | None = None


def evaluate_dlp_result(
    *,
    request_id: str,
    original_fragments: Sequence[DlpFragment],
    dlp_result: DlpCheckResult,
    now: datetime | None = None,
) -> DlpGateResult:
    """Fail-closed K2 response validator; only approved responses may reach K3."""
    if not original_fragments:
        return DlpGateResult("failed", code="CONTEXT_UNSAFE")

    if dlp_result.request_id != request_id:
        return DlpGateResult("failed", code="DLP_INVALID_RESPONSE")

    if dlp_result.status != "done":
        code = dlp_result.error_code if dlp_result.error_code in _DLP_ERROR_CODES else "DLP_UNAVAILABLE"
        return DlpGateResult("failed", code=code)

    if dlp_result.verdict not in ("allow", "mask", "block"):
        return DlpGateResult("failed", code="DLP_INVALID_RESPONSE")

    inc = dlp_result.incident
    if inc is None or type(inc.detected) is not bool or not isinstance(inc.entity_counts, dict):
        return DlpGateResult("failed", code="DLP_INVALID_RESPONSE")
    if not all(isinstance(k, str) and type(v) is int and v >= 0 for k, v in inc.entity_counts.items()):
        return DlpGateResult("failed", code="DLP_INVALID_RESPONSE")
    if dlp_result.verdict in ("mask", "block") and (
        not inc.detected or not any(v > 0 for v in inc.entity_counts.values())
    ):
        return DlpGateResult("failed", code="DLP_INVALID_RESPONSE")

    if dlp_result.asynchronous or dlp_result.expires_at is not None:
        if dlp_result.expires_at is None or dlp_result.expires_at.tzinfo is None:
            return DlpGateResult("failed", code="DLP_INVALID_RESPONSE")
        if dlp_result.expires_at <= (now or utc_now()):
            return DlpGateResult("failed", code="DLP_EXPIRED")

    if dlp_result.verdict == "block":
        if dlp_result.fragments:
            return DlpGateResult("failed", code="DLP_INVALID_RESPONSE")
        return DlpGateResult("blocked", code="DLP_POLICY")

    checked = dlp_result.fragments
    if [f.id for f in checked] != [f.id for f in original_fragments]:
        return DlpGateResult("failed", code="DLP_INVALID_RESPONSE")
    if not all(isinstance(f.text, str) for f in checked):
        return DlpGateResult("failed", code="DLP_INVALID_RESPONSE")
    if dlp_result.verdict == "allow" and any(c.text != o.text for c, o in zip(checked, original_fragments)):
        return DlpGateResult("failed", code="DLP_INVALID_RESPONSE")

    return DlpGateResult(
        status="approved",
        code=dlp_result.verdict,
        messages=tuple(Message("user", f.text) for f in checked),
        expires_at=dlp_result.expires_at,
    )
