"""Общая сборка для тестов: хранилище в памяти, DLP и модель внутри процесса."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
import logging

from app.application.ports import DlpClientPort, OperationStorePort
from app.container import RouterContainer, build_router_container
from app.core.config import RouterSettings
from app.domain.models import ProviderAdapter, RouterJob, TerminalResult, utc_now
from app.infrastructure.dlp_stub import StubDlpClient
from app.infrastructure.memory_store import InMemoryOperationStore

TOKEN = "SYNTHETIC-K1-TEST-TOKEN"


class Clock:
    """Управляемые часы: срок проверяем без ожидания."""

    def __init__(self) -> None:
        self.now = datetime.now(UTC).replace(microsecond=0)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


def headers(actor: str = "user-1") -> dict[str, str]:
    return {
        "Authorization": f"Bearer {TOKEN}",
        "X-Actor-Id": actor,
        "Content-Type": "application/json",
    }


def make_settings(**overrides: object) -> RouterSettings:
    # _env_file=None: тесты не зависят от .env разработчика.
    return RouterSettings(_env_file=None, **{"k1_service_token": TOKEN, **overrides})


def make_container(
    *,
    settings: RouterSettings | None = None,
    dlp_client: DlpClientPort | None = None,
    provider_adapter: ProviderAdapter | None = None,
    store: OperationStorePort | None = None,
    clock: Callable[[], datetime] = utc_now,
    logger: logging.Logger | None = None,
) -> RouterContainer:
    cfg = settings or make_settings()
    return build_router_container(
        settings=cfg,
        dlp_client=dlp_client or StubDlpClient(clock=clock),
        provider_adapter=provider_adapter,
        store=store or InMemoryOperationStore(cfg, clock=clock),
        clock=clock,
        logger=logger,
    )


async def run_job(container: RouterContainer, job: RouterJob) -> TerminalResult:
    """Ставит задачу в очередь, обрабатывает её и возвращает сохранённый итог."""
    await container.store.submit(job, "fingerprint")
    await container.build_worker().drain()
    view = await container.store.lookup(request_id=job.request_id, actor_id=job.actor_id)
    assert view.result is not None, view
    return view.result
