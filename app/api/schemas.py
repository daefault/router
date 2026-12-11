"""Схемы K1 (черновик 0.1, Router_contracts 0.2). Роли в context: user и assistant
(предложение Router на S1, согласовать с ЛК)."""
from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field, model_validator


class ContextMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1)


class ModelPreference(BaseModel):
    mode: Literal["auto", "required"] = "auto"
    model_id: Optional[str] = None

    @model_validator(mode="after")
    def check_model_id(self) -> "ModelPreference":
        if self.mode == "required" and not self.model_id:
            raise ValueError("model_id обязателен при mode=required")
        return self


class CreateRequest(BaseModel):
    request_id: str = Field(min_length=1, max_length=128)
    chat_id: str = Field(min_length=1, max_length=128)
    text: str = Field(min_length=1)
    context: list[ContextMessage] = Field(default_factory=list)
    model_preference: ModelPreference = Field(default_factory=ModelPreference)
