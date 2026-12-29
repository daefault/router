"""Сборка зависимостей: одна и та же для API и для воркера."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
import logging

from app.application.ports import DlpClientPort, OperationStorePort
from app.application.processor import RequestProcessor
from app.core.config import RouterSettings
from app.core.safe_logging import get_safe_logger
from app.domain.models import ProviderAdapter, utc_now
from app.infrastructure.adapter_factory import build_provider_adapter
from app.infrastructure.dlp.http_client import HttpDlpClient
from app.infrastructure.redis.operation_store import RedisOperationStore
from app.workers.request_worker import RequestWorker


@dataclass
class RouterContainer:
    settings: RouterSettings
    logger: logging.Logger
    dlp_client: DlpClientPort
    provider_adapter: ProviderAdapter
    store: OperationStorePort
    processor: RequestProcessor
    clock: Callable[[], datetime]

    def build_worker(self, consumer: str = "worker") -> RequestWorker:
        return RequestWorker(
            store=self.store,
            processor=self.processor,
            settings=self.settings,
            consumer=consumer,
            clock=self.clock,
            logger=self.logger,
        )

    async def aclose(self) -> None:
        await self.provider_adapter.aclose()
        await self.dlp_client.aclose()
        await self.store.aclose()


def build_router_container(
    *,
    settings: RouterSettings | None = None,
    dlp_client: DlpClientPort | None = None,
    provider_adapter: ProviderAdapter | None = None,
    store: OperationStorePort | None = None,
    clock: Callable[[], datetime] = utc_now,
    logger: logging.Logger | None = None,
) -> RouterContainer:
    """По умолчанию работают два Redis и DLP по HTTP. Подмены нужны тестам."""
    cfg = settings or RouterSettings()
    safe_log = logger or get_safe_logger(cfg.service_name, cfg.log_level)
    dlp = dlp_client or HttpDlpClient.from_settings(cfg)
    adapter = provider_adapter or build_provider_adapter(cfg, logger=safe_log)
    return RouterContainer(
        settings=cfg,
        logger=safe_log,
        dlp_client=dlp,
        provider_adapter=adapter,
        store=store or RedisOperationStore.from_settings(cfg),
        processor=RequestProcessor(
            settings=cfg, dlp_client=dlp, provider_adapter=adapter, clock=clock, logger=safe_log
        ),
        clock=clock,
    )
