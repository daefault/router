from __future__ import annotations

import asyncio
import hmac
import json
import re
from typing import TYPE_CHECKING, Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from app.core.errors import ErrorCode, safe_message_for
from app.core.safe_logging import log_safe_event
from app.domain.models import Attachment, Message, ModelPreference, RouterJob, TerminalResult
from app.domain.operation import OperationView, request_fingerprint

if TYPE_CHECKING:
    from app.container import RouterContainer

UUID4_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
_NO_STORE = {"Cache-Control": "no-store"}

router = APIRouter()


class _StrictDTO(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, protected_namespaces=())


class MessageDTO(_StrictDTO):
    role: Literal["user", "assistant"]
    content: str


class AttachmentDTO(_StrictDTO):
    attachment_id: str = Field(min_length=1, max_length=128)
    text: str = Field(min_length=1)


class AutoPreferenceDTO(_StrictDTO):
    mode: Literal["auto"] = "auto"


class RequiredPreferenceDTO(_StrictDTO):
    mode: Literal["required"]
    model_id: str = Field(min_length=1, max_length=128)


class SubmitRequestDTO(_StrictDTO):
    request_id: str = Field(pattern=UUID4_RE.pattern)
    chat_id: str = Field(min_length=1, max_length=128)
    text: str
    # Число сообщений и файлов ограничивают настройки, см. submit_request.
    context: list[MessageDTO] = Field(default_factory=list)
    attachments: list[AttachmentDTO] = Field(default_factory=list)
    model_preference: Annotated[AutoPreferenceDTO | RequiredPreferenceDTO, Field(discriminator="mode")] = (
        Field(default_factory=AutoPreferenceDTO)
    )
    allowed_model_ids: list[Annotated[str, Field(min_length=1, max_length=128)]]

    @model_validator(mode="after")
    def _ensure_non_empty(self) -> SubmitRequestDTO:
        if not self.text and not self.attachments:
            raise ValueError("Either text or attachments must be non-empty")
        return self


class K1HttpError(Exception):
    def __init__(self, status_code: int, code: str) -> None:
        super().__init__(code)
        self.status_code = status_code
        self.code = code


def safe_error_response(status_code: int, code: str) -> JSONResponse:
    return JSONResponse(status_code=status_code, content={"error": {"code": code, "message": safe_message_for(code)}})


def _serialize_terminal(res: TerminalResult) -> dict[str, Any]:
    if res.status == "done":
        u = res.usage
        return {
            "request_id": res.request_id,
            "chat_id": res.chat_id,
            "status": "done",
            "answer": res.answer or "",
            "model_id": res.model_id or "",
            "usage": {"input_tokens": u.input_tokens if u else None, "output_tokens": u.output_tokens if u else None},
        }
    if res.status == "blocked":
        return {
            "request_id": res.request_id,
            "chat_id": res.chat_id,
            "status": "blocked",
            "reason_code": res.reason_code or ErrorCode.DLP_POLICY.value,
        }
    code = res.error_code or ErrorCode.INTERNAL_ERROR.value
    return {
        "request_id": res.request_id,
        "chat_id": res.chat_id,
        "status": "failed",
        "error": {"code": code, "message": res.error_message or safe_message_for(code)},
    }


def _view_response(view: OperationView, request_id: str) -> JSONResponse:
    """Ответ по уже известной операции: одинаковый для повтора POST и для GET."""
    if view.status == "conflict":
        return safe_error_response(409, ErrorCode.CONFLICT.value)
    if view.status == "expired":
        return safe_error_response(410, ErrorCode.RESULT_EXPIRED.value)
    if view.status == "pending":
        return _pending_response(200, request_id, view.chat_id)
    if view.status == "terminal" and view.result is not None:
        return JSONResponse(
            status_code=200, content=_serialize_terminal(view.result), headers=_NO_STORE
        )
    return safe_error_response(404, ErrorCode.NOT_FOUND.value)


def _pending_response(status_code: int, request_id: str, chat_id: str) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"request_id": request_id, "chat_id": chat_id, "status": "pending"},
        headers=_NO_STORE,
    )


def _to_job(dto: SubmitRequestDTO, actor_id: str) -> RouterJob:
    preference = (
        ModelPreference("required", dto.model_preference.model_id)
        if isinstance(dto.model_preference, RequiredPreferenceDTO)
        else ModelPreference("auto")
    )
    return RouterJob(
        request_id=dto.request_id,
        chat_id=dto.chat_id,
        actor_id=actor_id,
        text=dto.text,
        model_preference=preference,
        allowed_model_ids=tuple(dto.allowed_model_ids),
        context=tuple(Message(item.role, item.content) for item in dto.context),
        attachments=tuple(Attachment(item.attachment_id, item.text) for item in dto.attachments),
    )


def _verify_auth(request: Request, x_actor_id: str | None = Header(default=None, alias="X-Actor-Id")) -> str:
    di = request.app.state.container
    auth = request.headers.get("authorization", "")
    if not auth.startswith("Bearer ") or not hmac.compare_digest(auth[7:], di.settings.k1_service_token):
        raise K1HttpError(401, ErrorCode.UNAUTHORIZED.value)
    if not x_actor_id or not (1 <= len(x_actor_id) <= 128):
        raise K1HttpError(401, ErrorCode.UNAUTHORIZED.value)
    return x_actor_id


async def _dependencies_ready(di: RouterContainer) -> bool:
    """Оба Redis, выбранная DLP и настроенный адаптер."""
    store_ready, dlp_ready = await asyncio.gather(di.store.is_ready(), di.dlp_client.is_ready())
    return bool(store_ready and dlp_ready and di.processor.list_models())


@router.get("/health/live")
async def health_live() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/health/ready")
async def health_ready(request: Request) -> JSONResponse:
    if not await _dependencies_ready(request.app.state.container):
        return safe_error_response(503, ErrorCode.SERVICE_UNAVAILABLE.value)
    return JSONResponse(status_code=200, content={"status": "ok"})


@router.get("/v1/models")
async def list_models(request: Request, _actor: str = Depends(_verify_auth)) -> dict[str, Any]:
    return {
        "models": [
            {
                "model_id": c.model_id,
                "provider_id": c.provider_id,
                "display_name": c.display_name,
                "available": c.available,
                "context_window": c.context_window,
                "max_output_tokens": c.max_output_tokens,
            }
            for c in request.app.state.container.processor.list_models()
        ]
    }


@router.post("/v1/requests")
async def submit_request(request: Request, actor_id: str = Depends(_verify_auth)) -> JSONResponse:
    di: RouterContainer = request.app.state.container
    cfg = di.settings

    raw_bytes = await request.body()
    if len(raw_bytes) > cfg.k1_max_raw_json_bytes:
        return safe_error_response(413, ErrorCode.PAYLOAD_TOO_LARGE.value)
    try:
        parsed = json.loads(raw_bytes)
    except (ValueError, UnicodeDecodeError):
        return safe_error_response(400, ErrorCode.INVALID_REQUEST.value)
    try:
        dto = SubmitRequestDTO.model_validate(parsed)
    except ValidationError:
        return safe_error_response(422, ErrorCode.INVALID_REQUEST.value)

    if len(dto.context) > cfg.max_context_messages or len(dto.attachments) > cfg.max_attachments:
        return safe_error_response(422, ErrorCode.INVALID_REQUEST.value)

    text_bytes = (
        len(dto.text.encode("utf-8"))
        + sum(len(m.content.encode("utf-8")) for m in dto.context)
        + sum(len(a.text.encode("utf-8")) for a in dto.attachments)
    )
    if text_bytes > cfg.k1_max_total_text_bytes:
        return safe_error_response(413, ErrorCode.PAYLOAD_TOO_LARGE.value)

    # Повтор проверяем раньше очереди и готовности: ЛК узнаёт судьбу запроса и при перегрузке.
    fingerprint = request_fingerprint(dto.model_dump(mode="json"), cfg.hmac_key)
    known = await di.store.lookup(
        request_id=dto.request_id, actor_id=actor_id, fingerprint=fingerprint
    )
    if known.status != "miss":
        return _view_response(known, dto.request_id)

    if not dto.allowed_model_ids:
        return safe_error_response(422, ErrorCode.INVALID_REQUEST.value)
    if isinstance(dto.model_preference, RequiredPreferenceDTO) and (
        dto.model_preference.model_id not in dto.allowed_model_ids
    ):
        return safe_error_response(422, ErrorCode.MODEL_FORBIDDEN.value)
    if await di.store.waiting_count() >= cfg.max_pending_jobs:
        return safe_error_response(429, ErrorCode.RATE_LIMITED.value)
    if not await _dependencies_ready(di):
        return safe_error_response(503, ErrorCode.SERVICE_UNAVAILABLE.value)

    # Очередь и повтор проверяются ещё раз внутри submit одной операцией с постановкой задачи.
    submitted = await di.store.submit(_to_job(dto, actor_id), fingerprint)
    if submitted.status == "queue_full":
        return safe_error_response(429, ErrorCode.RATE_LIMITED.value)
    if submitted.status != "created":
        return _view_response(submitted, dto.request_id)

    log_safe_event(di.logger, "request_accepted", request_id=dto.request_id, status="pending")
    return _pending_response(202, dto.request_id, dto.chat_id)


@router.get("/v1/requests/{request_id}")
async def get_request(request_id: str, request: Request, actor_id: str = Depends(_verify_auth)) -> JSONResponse:
    if UUID4_RE.fullmatch(request_id) is None:
        return safe_error_response(404, ErrorCode.NOT_FOUND.value)
    view = await request.app.state.container.store.lookup(request_id=request_id, actor_id=actor_id)
    return _view_response(view, request_id)
