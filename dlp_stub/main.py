"""Заглушка DLP по interop K2 1.0.0.

Методы:
  POST /interop/v1/check                  -> 200 done или 202 pending
  GET  /interop/v1/check/{request_id}     -> 200 pending | done | failed
  GET  /health/ready                      -> 200 или 503

Режимы: allow | mask | fail | hang | unavailable. Режим block удалён: DLP его
не присылает, а blocked-операция проверяется подменой ответа в тестах.
"""

from __future__ import annotations

import logging
import secrets
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .config import StubSettings
from .logging_setup_stub import setup_logging
from .store import TaskConflictError, TaskStore

log = logging.getLogger(__name__)


def _failed(
    status_code: int,
    code: str,
    message: str,
    request_id: str | None = None,
) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={
            "request_id": request_id,
            "status": "failed",
            "error": {"code": code, "message": message},
        },
    )


def _authorized(request: Request, expected_token: str) -> bool:
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token:
        return False
    return secrets.compare_digest(token, expected_token)


def _pending(request_id: str) -> dict[str, Any]:
    return {"request_id": request_id, "status": "pending"}


def create_app(settings: StubSettings | None = None, configure_logging: bool = True) -> FastAPI:
    settings = settings or StubSettings.from_env()
    if configure_logging:
        setup_logging(settings.log_level)

    app = FastAPI(
        title="DLP stub (interop K2 1.0.0)",
        version="1.0.0",
        description="Заглушка DLP: POST /interop/v1/check + GET /interop/v1/check/{request_id}",
    )
    app.state.cfg = settings
    app.state.store = TaskStore(
        mode=settings.mode,
        processing_s=settings.processing_s,
        result_ttl_s=settings.result_ttl_s,
        tombstone_ttl_s=settings.tombstone_ttl_s,
        max_fragments=settings.max_fragments,
        max_text_bytes=settings.max_text_bytes,
    )

    log.info("dlp stub configured mode=%s", settings.mode)

    @app.post("/interop/v1/check")
    async def check(request: Request) -> JSONResponse:
        cfg: StubSettings = request.app.state.cfg
        store: TaskStore = request.app.state.store
        if not _authorized(request, cfg.token):
            return _failed(401, "UNAUTHORIZED", "Invalid DLP token")
        if cfg.mode == "unavailable":
            return _failed(503, "DLP_UNAVAILABLE", "DLP detectors are unavailable")

        body_bytes = await request.body()
        if len(body_bytes) > cfg.max_body_bytes:
            return _failed(413, "REQUEST_TOO_LARGE", "Request body is too large")
        try:
            body = await request.json()
        except Exception:
            return _failed(400, "INVALID_REQUEST", "Malformed JSON body")
        if not isinstance(body, dict):
            return _failed(400, "INVALID_REQUEST", "JSON object expected")

        request_id = body.get("request_id")
        if not isinstance(request_id, str) or not request_id or len(request_id) > 128:
            return _failed(400, "INVALID_REQUEST", "Field request_id must be a non-empty string")
        raw_fragments = body.get("fragments")
        if not isinstance(raw_fragments, list):
            return _failed(400, "INVALID_REQUEST", "Field fragments must be a list", request_id)

        fragments: list[tuple[str, str]] = []
        for raw in raw_fragments:
            if not isinstance(raw, dict):
                return _failed(400, "INVALID_REQUEST", "Fragment must be an object", request_id)
            fragment_id = raw.get("id")
            text = raw.get("text")
            if not isinstance(fragment_id, str) or not isinstance(text, str):
                return _failed(
                    400,
                    "INVALID_REQUEST",
                    "Fragment id and text must be strings",
                    request_id,
                )
            fragments.append((fragment_id, text))

        validation_error = store.validate_fragments(fragments)
        if validation_error == "TOO_MANY_FRAGMENTS":
            return _failed(413, "TOO_MANY_FRAGMENTS", "Too many fragments", request_id)
        if validation_error == "TEXT_TOO_LARGE":
            return _failed(413, "TEXT_TOO_LARGE", "Package text is too large", request_id)
        if validation_error is not None:
            return _failed(400, "INVALID_FRAGMENTS", "Fragment ids must be unique", request_id)

        try:
            state = store.create(request_id, fragments)
        except TaskConflictError:
            return _failed(
                409,
                "CONFLICT",
                "Same request_id with different content",
                request_id,
            )

        status = state.get("status")
        if status == "done":
            log.info("dlp check done request_id=%s", request_id)
            return JSONResponse(status_code=200, content=state)
        log.info("dlp check pending request_id=%s", request_id)
        if status == "failed":
            # POST отдаёт только pending/done; failed будет виден при опросе.
            return JSONResponse(status_code=202, content=_pending(request_id))
        return JSONResponse(status_code=202, content=state)

    @app.get("/interop/v1/check/{request_id}")
    def get_check(request_id: str, request: Request) -> JSONResponse:
        cfg: StubSettings = request.app.state.cfg
        store: TaskStore = request.app.state.store
        if not _authorized(request, cfg.token):
            return _failed(401, "UNAUTHORIZED", "Invalid DLP token", request_id)
        if cfg.mode == "unavailable":
            return _failed(503, "DLP_UNAVAILABLE", "DLP detectors are unavailable", request_id)

        kind, state = store.get_state(request_id)
        if kind == "not_found":
            return _failed(404, "NOT_FOUND", "Check not found", request_id)
        if kind == "expired":
            return _failed(410, "EXPIRED", "Check result expired", request_id)
        assert state is not None
        return JSONResponse(status_code=200, content=state)

    @app.get("/health/ready")
    def health_ready(request: Request) -> JSONResponse:
        cfg: StubSettings = request.app.state.cfg
        if cfg.mode == "unavailable":
            return JSONResponse(status_code=503, content={"status": "unavailable"})
        return JSONResponse(status_code=200, content={"status": "ok"})

    return app
