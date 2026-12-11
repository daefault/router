"""Заглушка DLP по контракту K2 v1.1.0 (Router_contracts 0.2) - задача 3 спринта S1.

Методы:
  POST /v1/mask            -> 202 {"task_id","status":"pending"}; повтор того же
                              task_id с тем же текстом -> 200 текущее состояние
                              (кандидат RFC-K2-001); другой текст -> 409 TASK_ID_CONFLICT
  GET  /v1/mask/{task_id}  -> 200 pending | done (вердикт allow/mask/block) | failed;
                              404 TASK_NOT_FOUND; 410 TASK_EXPIRED

Ошибки K2 v1.1.0: 400 INVALID_REQUEST, 404 TASK_NOT_FOUND, 409 TASK_ID_CONFLICT,
410 TASK_EXPIRED, 413 TEXT_TOO_LARGE, 415 UNSUPPORTED_MEDIA_TYPE,
422 VALIDATION_ERROR, 500 INTERNAL_ERROR, 503 DLP_UNAVAILABLE.

Режимы (переменная DLP_STUB_MODE): allow | mask | block | fail | hang | unavailable.
Режимы нужны для демо-сценариев и проверки критериев приёмки: block - вердикт block, fail - status=failed,
hang - вечный pending (Router завершает задачу failed/TIMEOUT), unavailable - 503.

На локальном стенде S1 работает по HTTP; HTTPS Router->DLP - это S2 (Router_sprint1).
Текст пользователя не логируется (правило K2, пункт 4).
"""
from __future__ import annotations

import logging

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .config import StubSettings
from .logging_setup_stub import setup_logging
from .store import TaskConflictError, TaskStore

log = logging.getLogger(__name__)

# OpenAPI-описание тела и кодов K2: обработчик читает сырой Request, чтобы вернуть
# ровно те коды, что в таблице ошибок K2 v1.1.0 (400/415 до разбора тела), поэтому
# схема задана явно - для Swagger UI на /docs.
_MASK_REQUEST_SCHEMA = {
    "type": "object",
    "required": ["task_id", "text"],
    "properties": {
        "task_id": {
            "type": "string",
            "maxLength": 256,
            "description": "Идентификатор задачи, задаёт Router: {request_id}-m{i}",
        },
        "text": {
            "type": "string",
            "description": "Проверяемый текст (не логируется). Лимит DLP_MAX_TEXT_BYTES байт UTF-8",
        },
    },
}

_MASK_RESPONSES = {
    "200": {"description": "Повтор того же task_id с тем же текстом - текущее состояние (кандидат RFC-K2-001)"},
    "202": {"description": "Задача создана: {task_id, status: pending}"},
    "400": {"description": "INVALID_REQUEST - битый JSON или нет обязательных полей"},
    "409": {"description": "TASK_ID_CONFLICT - тот же task_id с другим текстом"},
    "413": {"description": "TEXT_TOO_LARGE - текст больше DLP_MAX_TEXT_BYTES"},
    "415": {"description": "UNSUPPORTED_MEDIA_TYPE - ожидается application/json"},
    "422": {"description": "VALIDATION_ERROR - некорректные типы полей"},
    "503": {"description": "DLP_UNAVAILABLE - режим unavailable"},
}

_POLL_RESPONSES = {
    "200": {"description": "pending | done (вердикт allow/mask/block) | failed"},
    "404": {"description": "TASK_NOT_FOUND - задачи нет (или истёк tombstone)"},
    "410": {"description": "TASK_EXPIRED - результат удалён после TTL (30 мин по K2)"},
    "503": {"description": "DLP_UNAVAILABLE - режим unavailable"},
}


def _error(status_code: int, code: str, message: str, task_id: str | None = None) -> JSONResponse:
    payload = {"error": {"code": code, "message": message}}
    if task_id is not None:
        payload["error"]["task_id"] = task_id
    return JSONResponse(status_code=status_code, content=payload)


def create_app(settings: StubSettings | None = None, configure_logging: bool = True) -> FastAPI:
    settings = settings or StubSettings.from_env()
    if configure_logging:
        from .logging_setup_stub import setup_logging

        setup_logging(settings.log_level)

    app = FastAPI(
        title="DLP stub (K2 v1.1.0)",
        version="1.1.0",
        description="Заглушка DLP для стенда S1: POST /v1/mask + GET /v1/mask/{task_id}",
    )
    app.state.cfg = settings
    app.state.store = TaskStore(
        mode=settings.mode,
        processing_s=settings.processing_s,
        result_ttl_s=settings.result_ttl_s,
        tombstone_ttl_s=settings.tombstone_ttl_s,
        max_text_bytes=settings.max_text_bytes,
    )

    log.info("dlp stub configured mode=%s", settings.mode)

    @app.post(
        "/v1/mask",
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {"application/json": {"schema": _MASK_REQUEST_SCHEMA}},
            },
            "responses": _MASK_RESPONSES,
        },
    )
    async def create_mask_task(request: Request) -> JSONResponse:
        cfg = request.app.state.cfg
        store: TaskStore = request.app.state.store
        if cfg.mode == "unavailable":
            return _error(503, "DLP_UNAVAILABLE", "DLP detectors are unavailable")
        content_type = request.headers.get("content-type", "")
        if "application/json" not in content_type.lower():
            return _error(415, "UNSUPPORTED_MEDIA_TYPE", "Expected application/json")
        try:
            body = await request.json()
        except Exception:
            return _error(400, "INVALID_REQUEST", "Malformed JSON body")
        if not isinstance(body, dict):
            return _error(400, "INVALID_REQUEST", "JSON object expected")
        task_id = body.get("task_id")
        text = body.get("text")
        if task_id is None or text is None:
            return _error(400, "INVALID_REQUEST", "Fields task_id and text are required")
        if not isinstance(task_id, str) or not task_id or len(task_id) > 256:
            return _error(422, "VALIDATION_ERROR", "Field task_id must be a non-empty string (<= 256)")
        if not isinstance(text, str) or not text:
            return _error(422, "VALIDATION_ERROR", "Field text must be a non-empty string")
        code = store.validate_text(text)
        if code == "TEXT_TOO_LARGE":
            return _error(413, "TEXT_TOO_LARGE", "Text is too large")
        try:
            state = store.create_task(task_id, text)
        except TaskConflictError:
            return _error(409, "TASK_ID_CONFLICT", "Same task_id with different text", task_id=task_id)
        # В логах только служебные поля: task_id и статус (не текст).
        log.info("dlp task state task_id=%s status=%s", task_id, state["status"])
        return JSONResponse(status_code=202 if state["status"] == "pending" else 200, content=state)

    @app.get("/v1/mask/{task_id}", openapi_extra={"responses": _POLL_RESPONSES})
    def get_mask_task(task_id: str, request: Request) -> JSONResponse:
        cfg = request.app.state.cfg
        store: TaskStore = request.app.state.store
        if cfg.mode == "unavailable":
            return _error(503, "DLP_UNAVAILABLE", "DLP detectors are unavailable")
        kind, state = store.get_state(task_id)
        if kind == "not_found":
            return _error(404, "TASK_NOT_FOUND", "Task not found", task_id=task_id)
        if kind == "expired":
            return _error(410, "TASK_EXPIRED", "Task expired", task_id=task_id)
        log.info("dlp task polled task_id=%s status=%s", task_id, state["status"])
        return JSONResponse(status_code=200, content=state)

    @app.get("/healthz")
    def healthz() -> dict:
        return {"status": "ok"}

    return app
