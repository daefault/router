from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
import logging

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from app.api.v1.routes import K1HttpError, router as k1_router, safe_error_response
from app.application.ports import DlpClientPort
from app.application.processor import RequestProcessor
from app.core.config import RouterSettings
from app.core.errors import ErrorCode
from app.core.safe_logging import get_safe_logger
from app.domain.models import ProviderAdapter
from app.infrastructure.adapter_factory import build_provider_adapter
from app.infrastructure.dlp_stub import StubDlpClient
from app.infrastructure.memory_store import InMemoryJobStore, InMemoryQueue
from app.workers.request_worker import RequestWorker


@dataclass
class RouterContainer:
    settings: RouterSettings
    logger: logging.Logger
    dlp_client: DlpClientPort
    provider_adapter: ProviderAdapter
    job_store: InMemoryJobStore
    queue: InMemoryQueue
    processor: RequestProcessor
    worker: RequestWorker


def build_router_container(
    *,
    settings: RouterSettings | None = None,
    dlp_client: DlpClientPort | None = None,
    provider_adapter: ProviderAdapter | None = None,
    logger: logging.Logger | None = None,
) -> RouterContainer:
    cfg = settings or RouterSettings()
    safe_log = logger or get_safe_logger(cfg.service_name)
    dlp = dlp_client or StubDlpClient()
    adapter = provider_adapter or build_provider_adapter(cfg, logger=safe_log)
    job_store = InMemoryJobStore(
        result_ttl_seconds=cfg.result_ttl_seconds,
        dedup_ttl_seconds=cfg.dedup_tombstone_ttl_seconds,
    )
    queue = InMemoryQueue(max_pending=cfg.max_pending_jobs)
    processor = RequestProcessor(
        settings=cfg,
        dlp_client=dlp,
        provider_adapter=adapter,
        job_store=job_store,
        logger=safe_log,
    )
    worker = RequestWorker(queue=queue, processor=processor)
    return RouterContainer(
        settings=cfg,
        logger=safe_log,
        dlp_client=dlp,
        provider_adapter=adapter,
        job_store=job_store,
        queue=queue,
        processor=processor,
        worker=worker,
    )


def create_app(
    *,
    container: RouterContainer | None = None,
    run_background_worker: bool = False,
    worker_poll_interval_seconds: float = 0.02,
) -> FastAPI:
    di = container or build_router_container()

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        await di.processor.refresh_catalog()
        worker_task: asyncio.Task[None] | None = None
        if run_background_worker:

            async def _worker_loop() -> None:
                while True:
                    if await di.worker.process_next() is None:
                        await asyncio.sleep(worker_poll_interval_seconds)

            worker_task = asyncio.create_task(_worker_loop(), name="router-worker")

        try:
            yield
        finally:
            if worker_task is not None:
                worker_task.cancel()
                with suppress(asyncio.CancelledError):
                    await worker_task
            await di.provider_adapter.aclose()

    application = FastAPI(
        title="LLM Gateway Router",
        version="0.5.0",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
    )
    application.state.container = di

    @application.exception_handler(K1HttpError)
    async def _handle_k1_error(_request: Request, exc: K1HttpError) -> JSONResponse:
        return safe_error_response(exc.status_code, exc.code)

    @application.exception_handler(RequestValidationError)
    async def _handle_validation_error(_request: Request, _exc: RequestValidationError) -> JSONResponse:
        return safe_error_response(422, ErrorCode.INVALID_REQUEST.value)

    @application.exception_handler(Exception)
    async def _handle_unexpected(_request: Request, _exc: Exception) -> JSONResponse:
        return safe_error_response(500, ErrorCode.INTERNAL_ERROR.value)

    application.include_router(k1_router)
    return application


app = create_app(run_background_worker=True)
