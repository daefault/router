from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from app.domain.models import Capability, Message, ModelPreference, estimate_tokens


@dataclass(frozen=True)
class ModelChoice:
    capability: Capability | None = None
    max_output_tokens: int | None = None
    error_code: str | None = None


def select_single_model(
    *,
    preference: ModelPreference,
    allowed_model_ids: Sequence[str],
    catalog: Sequence[Capability],
    default_model_id: str,
    checked_messages: Sequence[Message],
    default_max_output_tokens: int = 1024,
) -> ModelChoice:
    """Sprint 2 (M2) model check: only default_model_id is active; other models are refused."""
    allowed = set(allowed_model_ids)
    by_id = {cap.model_id: cap for cap in catalog}

    if preference.mode == "required":
        target = preference.model_id or ""
        if target not in allowed:
            return ModelChoice(error_code="MODEL_FORBIDDEN")
        if target != default_model_id:
            return ModelChoice(error_code="MODEL_UNAVAILABLE")
    else:
        target = default_model_id
        if target not in allowed:
            return ModelChoice(error_code="MODEL_UNAVAILABLE")

    cap = by_id.get(target)
    if cap is None or not cap.available:
        return ModelChoice(error_code="MODEL_UNAVAILABLE")

    max_out = _max_output_tokens(cap, checked_messages, default_max_output_tokens)
    if max_out is None:
        return ModelChoice(error_code="UNSUPPORTED_CAPABILITY")
    return ModelChoice(capability=cap, max_output_tokens=max_out)


def _max_output_tokens(
    cap: Capability,
    messages: Sequence[Message],
    default_max_output_tokens: int,
) -> int | None:
    if not cap.supports_system_role:
        return None
    if cap.context_window is None or cap.max_output_tokens is None:
        return None
    if "max_output_tokens" not in cap.supported_parameters:
        return None
    max_out = min(default_max_output_tokens, cap.max_output_tokens)
    estimated_input = estimate_tokens([m.content for m in messages])
    if estimated_input + max_out > cap.context_window:
        return None
    return max_out
