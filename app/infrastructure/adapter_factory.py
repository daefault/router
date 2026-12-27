from __future__ import annotations

import importlib
import json
import logging
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.core.config import RouterSettings
from app.domain.models import Capability, ProviderAdapter
from app.infrastructure.mock_provider import MockProviderAdapter, build_default_mock_catalog


class _ModelConfigItem(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, protected_namespaces=())

    model_id: str = Field(min_length=1)
    provider_id: str | None = Field(default=None, min_length=1)
    display_name: str | None = Field(default=None, min_length=1)
    available: bool
    supports_usage: bool = True
    supports_system_role: bool = True
    supported_parameters: list[str] = Field(default_factory=lambda: ["temperature", "max_output_tokens"])
    context_window: int | None = Field(default=None, ge=1)
    max_output_tokens: int | None = Field(default=None, ge=1)


def load_models_catalog(
    models_config: str | None, *, default_provider_id: str = "mock"
) -> tuple[Capability, ...]:
    if models_config is None or not models_config.strip():
        return build_default_mock_catalog()

    raw = models_config.strip()
    if not raw.startswith(("[", "{")):
        path = Path(raw)
        if not path.is_file():
            raise ValueError(f"models_config file not found: {raw}")
        raw = path.read_text(encoding="utf-8")

    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise ValueError("Invalid JSON in models_config") from exc

    items = parsed.get("models") if isinstance(parsed, dict) else parsed
    if not isinstance(items, list) or not items:
        raise ValueError("models_config must be a non-empty list or {'models': [...]}")

    caps: list[Capability] = []
    seen: set[str] = set()
    for raw_item in items:
        try:
            cfg = _ModelConfigItem.model_validate(raw_item)
        except ValidationError as exc:
            raise ValueError(f"Invalid model entry in models_config: {exc}") from exc
        if cfg.model_id in seen:
            raise ValueError(f"Duplicate model_id in models_config: {cfg.model_id}")
        seen.add(cfg.model_id)
        caps.append(
            Capability(
                provider_id=cfg.provider_id or default_provider_id,
                model_id=cfg.model_id,
                supported_parameters=frozenset(cfg.supported_parameters),
                context_window=cfg.context_window,
                max_output_tokens=cfg.max_output_tokens,
                supports_usage=cfg.supports_usage,
                available=cfg.available,
                display_name=cfg.display_name or cfg.model_id,
                supports_system_role=cfg.supports_system_role,
            )
        )
    return tuple(caps)


def build_provider_adapter(
    settings: RouterSettings, *, logger: logging.Logger | None = None
) -> ProviderAdapter:
    """Create configured K3 adapter via settings ('mock' or 'module.path:factory')."""
    catalog = load_models_catalog(settings.models_config, default_provider_id=settings.provider_id)
    spec = settings.provider_adapter.strip()

    if spec == "mock":
        return MockProviderAdapter(catalog=catalog, logger=logger)

    if ":" not in spec:
        raise ValueError(f"Unknown provider_adapter '{spec}'. Use 'mock' or 'module:factory'")

    module_name, attr_name = spec.split(":", 1)
    try:
        factory = getattr(importlib.import_module(module_name), attr_name)
    except (ImportError, AttributeError) as exc:
        raise ValueError(f"Cannot load provider adapter '{spec}'") from exc

    adapter = factory(settings=settings, catalog=catalog, logger=logger)
    if not isinstance(adapter, ProviderAdapter):
        raise ValueError(f"Factory '{spec}' did not return a ProviderAdapter")
    return adapter
