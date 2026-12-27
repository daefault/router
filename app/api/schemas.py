"""Схемы K1 Router API 0.5.0.

Лишние поля отклоняются, типы не приводятся. Бизнес-проверка required-модели
выполняется в обработчике после проверки повтора, чтобы не нарушать порядок
проверок при приёме.
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..config import Settings

_LIMITS = Settings()

UUID4 = r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
RequestId = Annotated[str, Field(pattern=UUID4)]
OpaqueId = Annotated[str, Field(min_length=1, max_length=128)]
NonEmptyStr = Annotated[str, Field(min_length=1)]
Tokens = Annotated[int, Field(ge=0)] | None


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, protected_namespaces=())


class Message(Strict):
    role: Literal["user", "assistant"]
    content: str


class Attachment(Strict):
    attachment_id: OpaqueId
    text: NonEmptyStr


class AutoModel(Strict):
    mode: Literal["auto"] = "auto"


class RequiredModel(Strict):
    mode: Literal["required"]
    model_id: OpaqueId


class SubmitRequest(Strict):
    request_id: RequestId
    chat_id: OpaqueId
    text: str
    context: Annotated[list[Message], Field(max_length=_LIMITS.max_context_messages)] = Field(
        default_factory=list
    )
    attachments: Annotated[list[Attachment], Field(max_length=_LIMITS.max_attachments)] = Field(
        default_factory=list
    )
    model_preference: Annotated[AutoModel | RequiredModel, Field(discriminator="mode")] = Field(
        default_factory=AutoModel
    )
    allowed_model_ids: list[OpaqueId]

    @model_validator(mode="after")
    def has_content(self) -> SubmitRequest:
        if not self.text and not self.attachments:
            raise ValueError("text or attachment is required")
        return self


class Usage(Strict):
    input_tokens: Tokens
    output_tokens: Tokens


class ErrorBody(Strict):
    code: NonEmptyStr
    message: NonEmptyStr


class ErrorEnvelope(Strict):
    error: ErrorBody


class Pending(Strict):
    request_id: RequestId
    chat_id: OpaqueId
    status: Literal["pending"]


class Done(Strict):
    request_id: RequestId
    chat_id: OpaqueId
    status: Literal["done"]
    answer: str
    model_id: OpaqueId
    usage: Usage


class Blocked(Strict):
    request_id: RequestId
    chat_id: OpaqueId
    status: Literal["blocked"]
    reason_code: NonEmptyStr


class Failed(Strict):
    request_id: RequestId
    chat_id: OpaqueId
    status: Literal["failed"]
    error: ErrorBody


class Model(Strict):
    model_id: OpaqueId
    provider_id: OpaqueId
    display_name: NonEmptyStr
    available: bool
    context_window: Tokens
    max_output_tokens: Tokens


class ModelCatalog(Strict):
    models: list[Model]
