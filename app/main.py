from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from app.api.v1.routes import K1HttpError, router as k1_router, safe_error_response
from app.application.ports import StoreUnavailableError
from app.container import RouterContainer, build_router_container
from app.core.errors import ErrorCode
from app.core.safe_logging import log_safe_event


def create_app(container: RouterContainer | None = None) -> FastAPI:
    di = container or build_router_container()

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        await di.processor.refresh_catalog()
        try:
            yield
        finally:
            await di.aclose()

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

    @application.exception_handler(StoreUnavailableError)
    async def _handle_store_error(_request: Request, exc: StoreUnavailableError) -> JSONResponse:
        log_safe_event(di.logger, "store_unavailable", code=str(exc))
        return safe_error_response(503, ErrorCode.SERVICE_UNAVAILABLE.value)

    @application.exception_handler(RequestValidationError)
    async def _handle_validation_error(_request: Request, _exc: RequestValidationError) -> JSONResponse:
        return safe_error_response(422, ErrorCode.INVALID_REQUEST.value)

    @application.exception_handler(Exception)
    async def _handle_unexpected(_request: Request, _exc: Exception) -> JSONResponse:
        return safe_error_response(500, ErrorCode.INTERNAL_ERROR.value)

    application.include_router(k1_router)
    return application


app = create_app()
