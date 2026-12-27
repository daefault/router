from __future__ import annotations

import hashlib
import hmac
import json
import re
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from app.core.errors import ErrorCode, safe_message_for
from app.core.safe_logging import log_safe_event
from app.domain.models import Attachment, Message, ModelPreference, RouterJob, TerminalResult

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
    context: list[MessageDTO] = Field(default_factory=list, max_length=20)
    attachments: list[AttachmentDTO] = Field(default_factory=list, max_length=4)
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


def _dedup_response(status: str, request_id: str, chat_id: str, res: TerminalResult | None) -> JSONResponse | None:
    if status == "not_found":
        return safe_error_response(404, ErrorCode.NOT_FOUND.value)
    if status == "conflict":
        return safe_error_response(409, ErrorCode.CONFLICT.value)
    if status == "expired":
        return safe_error_response(410, ErrorCode.RESULT_EXPIRED.value)
    if status == "pending":
        return JSONResponse(
            status_code=200,
            content={"request_id": request_id, "chat_id": chat_id, "status": "pending"},
            headers=_NO_STORE,
        )
    if status == "terminal" and res is not None:
        return JSONResponse(status_code=200, content=_serialize_terminal(res), headers=_NO_STORE)
    return None


def _payload_hmac(key: str, dto: SubmitRequestDTO) -> str:
    raw = json.dumps(
        dto.model_dump(mode="json"),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hmac.new(key.encode("utf-8"), raw, hashlib.sha256).hexdigest()


def _verify_auth(request: Request, x_actor_id: str | None = Header(default=None, alias="X-Actor-Id")) -> str:
    di = request.app.state.container
    auth = request.headers.get("authorization", "")
    if not auth.startswith("Bearer ") or not hmac.compare_digest(auth[7:], di.settings.k1_service_token):
        raise K1HttpError(401, ErrorCode.UNAUTHORIZED.value)
    if not x_actor_id or not (1 <= len(x_actor_id) <= 128):
        raise K1HttpError(401, ErrorCode.UNAUTHORIZED.value)
    return x_actor_id


@router.get("/health/live")
async def health_live() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/health/ready")
async def health_ready(request: Request) -> JSONResponse:
    di = request.app.state.container
    if not (await di.dlp_client.is_ready() and di.processor.list_models()):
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
    di = request.app.state.container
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

    text_bytes = (
        len(dto.text.encode("utf-8"))
        + sum(len(m.content.encode("utf-8")) for m in dto.context)
        + sum(len(a.text.encode("utf-8")) for a in dto.attachments)
    )
    if text_bytes > cfg.k1_max_total_text_bytes:
        return safe_error_response(413, ErrorCode.PAYLOAD_TOO_LARGE.value)

    digest = _payload_hmac(cfg.k1_service_token, dto)
    seen_status, existing = di.job_store.lookup_submission(
        request_id=dto.request_id, actor_id=actor_id, payload_hmac=digest
    )
    if (resp := _dedup_response(seen_status, dto.request_id, dto.chat_id, existing)) is not None:
        return resp

    if not dto.allowed_model_ids:
        return safe_error_response(422, ErrorCode.INVALID_REQUEST.value)
    if isinstance(dto.model_preference, RequiredPreferenceDTO) and (
        dto.model_preference.model_id not in dto.allowed_model_ids
    ):
        return safe_error_response(422, ErrorCode.MODEL_FORBIDDEN.value)
    if di.queue.pending_count() >= cfg.max_pending_jobs:
        return safe_error_response(429, ErrorCode.RATE_LIMITED.value)
    if not (await di.dlp_client.is_ready() and di.processor.list_models()):
        return safe_error_response(503, ErrorCode.SERVICE_UNAVAILABLE.value)

    reg_status, reg_existing = di.job_store.create_submission(
        request_id=dto.request_id, chat_id=dto.chat_id, actor_id=actor_id, payload_hmac=digest
    )
    if (resp := _dedup_response(reg_status, dto.request_id, dto.chat_id, reg_existing)) is not None:
        return resp

    pref = (
        ModelPreference("required", dto.model_preference.model_id)
        if isinstance(dto.model_preference, RequiredPreferenceDTO)
        else ModelPreference("auto")
    )
    job = RouterJob(
        request_id=dto.request_id,
        chat_id=dto.chat_id,
        actor_id=actor_id,
        text=dto.text,
        model_preference=pref,
        allowed_model_ids=tuple(dto.allowed_model_ids),
        context=tuple(Message(item.role, item.content) for item in dto.context),
        attachments=tuple(Attachment(item.attachment_id, item.text) for item in dto.attachments),
    )
    try:
        di.queue.enqueue(job)
    except OverflowError:
        di.job_store.delete_submission(dto.request_id)
        return safe_error_response(429, ErrorCode.RATE_LIMITED.value)

    log_safe_event(di.logger, "request_accepted", request_id=dto.request_id, status="pending")
    return JSONResponse(
        status_code=202,
        content={"request_id": dto.request_id, "chat_id": dto.chat_id, "status": "pending"},
        headers=_NO_STORE,
    )


@router.get("/v1/requests/{request_id}")
async def get_request(request_id: str, request: Request, actor_id: str = Depends(_verify_auth)) -> JSONResponse:
    status, chat_id, res = request.app.state.container.job_store.get_for_actor(request_id, actor_id)
    resp = _dedup_response(status, request_id, chat_id or "", res)
    assert resp is not None
    return resp
