"""Router API: приём K1, повторы, лимиты, статус и готовность."""

from __future__ import annotations

import datetime as dt
import json
import logging
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from .. import storage
from ..config import Settings
from ..redis_client import make_redis_client
from .schemas import SubmitRequest

log = logging.getLogger(__name__)

_ERROR_MESSAGES = {
    "UNAUTHORIZED": "Unauthorized",
    "NOT_FOUND": "Request not found",
    "CONFLICT": "Request already exists with different content",
    "RESULT_EXPIRED": "Request result expired",
    "INVALID_REQUEST": "Invalid request",
    "REQUEST_TOO_LARGE": "Request is too large",
    "QUEUE_FULL": "Request queue is full",
    "MODEL_FORBIDDEN": "Model is not allowed",
    "SERVICE_UNAVAILABLE": "Service is not ready",
}


def _utcnow_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _error(
    status_code: int,
    code: str,
    message: str | None = None,
    *,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"error": {"code": code, "message": message or _ERROR_MESSAGES[code]}},
        headers=headers,
    )


def _owner(request: Request) -> str | None:
    value = request.headers.get("x-user-id", "")
    if 1 <= len(value) <= 128:
        return value
    return None


def _verify_value(settings: Settings) -> bool | str:
    if not settings.dlp_verify:
        return False
    if settings.dlp_ca_file is not None:
        return str(settings.dlp_ca_file)
    return True


def _text_bytes(data: object) -> int:
    if not isinstance(data, dict):
        return 0
    total = 0
    text = data.get("text")
    if isinstance(text, str):
        total += len(text.encode("utf-8"))
    context = data.get("context")
    if isinstance(context, list):
        for item in context:
            if isinstance(item, dict) and isinstance(item.get("content"), str):
                total += len(item["content"].encode("utf-8"))
    attachments = data.get("attachments")
    if isinstance(attachments, list):
        for item in attachments:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                total += len(item["text"].encode("utf-8"))
    return total


def _is_expired(record: dict[str, Any]) -> bool:
    if record.get("status") not in ("done", "blocked", "failed"):
        return False
    expires_at = record.get("result_expires_at")
    return isinstance(expires_at, int | float) and time.time() >= float(expires_at)


def _state_body(record: dict[str, Any]) -> dict[str, Any]:
    status = record.get("status", "pending")
    body: dict[str, Any] = {
        "request_id": record["request_id"],
        "chat_id": record.get("chat_id", ""),
        "status": status,
    }
    if status == "blocked":
        body["reason_code"] = record.get("reason_code", "DLP_POLICY")
    elif status == "failed":
        body["error"] = record.get(
            "error",
            {"code": "INTERNAL_ERROR", "message": "Request could not be processed"},
        )
    elif status == "done":
        body["answer"] = record.get("answer", "")
        body["model_id"] = record.get("model_id", "")
        body["usage"] = record.get("usage", {"input_tokens": None, "output_tokens": None})
    return body


def _state_response(record: dict[str, Any], status_code: int = 200) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content=_state_body(record),
        headers={"Cache-Control": "no-store"},
    )


def create_app(
    settings: Settings | None = None,
    redis_client: Any = None,
    configure_logging: bool = True,
    dlp_ready: Callable[[], bool] | None = None,
) -> FastAPI:
    settings = settings or Settings.from_env()
    if configure_logging:
        from ..logging_setup import setup_logging

        setup_logging(settings.log_level)

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        yield
        http: httpx.Client | None = application.state.dlp_http
        if http is not None:
            http.close()

    app = FastAPI(
        title="Router API",
        version="0.5.0",
        description="Router K1: POST/GET /v1/requests, health/readiness",
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.redis_injected = redis_client is not None
    app.state.redis = (
        redis_client if redis_client is not None else make_redis_client(settings.redis_url)
    )
    app.state.dlp_ready = dlp_ready
    app.state.dlp_http = None
    if dlp_ready is None:
        app.state.dlp_http = httpx.Client(
            base_url=settings.dlp_base_url.rstrip("/"),
            timeout=settings.dlp_ready_timeout_s,
            verify=_verify_value(settings),
        )
    log.info("router api configured queue=%s", settings.queue_key)

    def dlp_is_ready() -> bool:
        if app.state.dlp_ready is not None:
            return bool(app.state.dlp_ready())
        http: httpx.Client | None = app.state.dlp_http
        if http is None:
            return False
        try:
            return http.get("/health/ready").status_code == 200
        except httpx.HTTPError:
            return False

    def redis_is_ready() -> bool:
        try:
            app.state.redis.ping()
            return True
        except Exception:
            return False

    def handle_create(data: object, owner: str) -> JSONResponse:
        s: Settings = app.state.settings
        client = app.state.redis

        try:
            payload = SubmitRequest.model_validate(data)
        except ValidationError:
            return _error(422, "INVALID_REQUEST")

        snapshot = payload.model_dump(mode="json")
        fingerprint = storage.request_fingerprint(snapshot, s.router_hmac_key)
        request_id = payload.request_id

        try:
            dedupe = storage.get_fingerprint(client, request_id)
            record = storage.get_request(client, request_id)
        except Exception:
            return _error(503, "SERVICE_UNAVAILABLE")

        if dedupe is not None:
            if dedupe.get("owner") != owner:
                return _error(404, "NOT_FOUND")
            if dedupe.get("fingerprint") != fingerprint:
                return _error(409, "CONFLICT")
            if record is None or _is_expired(record):
                return _error(410, "RESULT_EXPIRED")
            return _state_response(record)
        if record is not None:
            # Запись без отпечатка возможна только у старой операции.
            if record.get("owner") != owner:
                return _error(404, "NOT_FOUND")
            if _is_expired(record):
                return _error(410, "RESULT_EXPIRED")
            return _state_response(record)

        if not payload.allowed_model_ids:
            return _error(422, "MODEL_FORBIDDEN")
        preference = payload.model_preference
        if preference.mode == "required" and preference.model_id not in payload.allowed_model_ids:
            return _error(422, "MODEL_FORBIDDEN")

        try:
            queue_length = storage.queue_length(client, s.queue_key)
        except Exception:
            return _error(503, "SERVICE_UNAVAILABLE")
        if queue_length >= s.max_queue_length:
            return _error(429, "QUEUE_FULL")

        if not dlp_is_ready():
            return _error(503, "SERVICE_UNAVAILABLE")

        now_iso = _utcnow_iso()
        record = storage.new_record(
            request_id=request_id,
            chat_id=payload.chat_id,
            owner=owner,
            text=payload.text,
            context=[item.model_dump(mode="json") for item in payload.context],
            attachments=[item.model_dump(mode="json") for item in payload.attachments],
            model_preference=preference.model_dump(mode="json"),
            allowed_model_ids=list(payload.allowed_model_ids),
            fingerprint=fingerprint,
            now_iso=now_iso,
        )
        try:
            storage.create_operation(
                client,
                record,
                {"owner": owner, "fingerprint": fingerprint},
                queue_key=s.queue_key,
                request_ttl_s=s.request_raw_ttl_s,
                replay_ttl_s=s.replay_ttl_s,
            )
        except Exception:
            return _error(503, "SERVICE_UNAVAILABLE")

        log.info("request accepted request_id=%s status=pending", request_id)
        return _state_response(
            {"request_id": request_id, "chat_id": payload.chat_id, "status": "pending"}, 202
        )

    @app.post("/v1/requests", status_code=202)
    async def create_request(request: Request) -> JSONResponse:
        owner = _owner(request)
        if owner is None:
            return _error(401, "UNAUTHORIZED")
        s: Settings = request.app.state.settings

        content_length = request.headers.get("content-length")
        if content_length is not None:
            try:
                if int(content_length) > s.max_body_bytes:
                    return _error(413, "REQUEST_TOO_LARGE")
            except ValueError:
                pass

        raw = await request.body()
        if len(raw) > s.max_body_bytes:
            return _error(413, "REQUEST_TOO_LARGE")
        try:
            data = json.loads(raw)
        except (UnicodeDecodeError, ValueError):
            return _error(400, "INVALID_REQUEST")
        if _text_bytes(data) > s.max_text_bytes:
            return _error(413, "REQUEST_TOO_LARGE")
        return await run_in_threadpool(handle_create, data, owner)

    @app.get("/v1/requests/{request_id}")
    def get_request(request_id: str, request: Request) -> JSONResponse:
        owner = _owner(request)
        if owner is None:
            return _error(401, "UNAUTHORIZED", headers={"Cache-Control": "no-store"})
        try:
            record = storage.get_request(request.app.state.redis, request_id)
            dedupe = storage.get_fingerprint(request.app.state.redis, request_id)
        except Exception:
            return _error(
                503,
                "SERVICE_UNAVAILABLE",
                headers={"Cache-Control": "no-store"},
            )
        if record is not None:
            if record.get("owner") != owner:
                return _error(404, "NOT_FOUND", headers={"Cache-Control": "no-store"})
            if _is_expired(record):
                return _error(410, "RESULT_EXPIRED", headers={"Cache-Control": "no-store"})
            return _state_response(record)
        if dedupe is not None and dedupe.get("owner") == owner:
            return _error(410, "RESULT_EXPIRED", headers={"Cache-Control": "no-store"})
        return _error(404, "NOT_FOUND", headers={"Cache-Control": "no-store"})

    @app.get("/health/live")
    def health_live() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        """Синоним /health/live; удаляется при консолидации."""
        return {"status": "ok"}

    @app.get("/health/ready")
    def health_ready() -> JSONResponse:
        if redis_is_ready() and dlp_is_ready():
            return JSONResponse(status_code=200, content={"status": "ok"})
        return JSONResponse(status_code=503, content={"status": "unavailable"})

    @app.get("/readyz")
    def readyz() -> JSONResponse:
        """Синоним /health/ready; удаляется при консолидации."""
        return health_ready()

    return app
