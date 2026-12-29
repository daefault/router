"""Сборка пакета фрагментов для DLP.

Порядок: история -> тексты файлов -> новое сообщение. Пустые фрагменты не
добавляются. Роль, источник и порядок остаются у Router и в DLP не уходят:
в запрос попадают только id и текст.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal, Mapping

from app.domain.models import DlpFragment

MAX_PACKAGE_FRAGMENTS = 25
MAX_PACKAGE_TEXT_BYTES = 64 * 1024

PackageRole = Literal["user", "assistant"]
PackageSource = Literal["history", "attachment", "message"]


class PackageLimitError(ValueError):
    """Пакет превышает лимиты K2: 25 фрагментов или 64 KiB текста."""


@dataclass(frozen=True)
class PackagePart:
    id: str
    role: PackageRole
    source: PackageSource
    order: int


@dataclass(frozen=True)
class DlpPackage:
    request_id: str
    fragments: tuple[DlpFragment, ...]
    parts: tuple[PackagePart, ...] = ()

    def __post_init__(self) -> None:
        if self.parts and len(self.parts) != len(self.fragments):
            raise ValueError("Package metadata does not match fragments")

    def as_payload(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "fragments": [{"id": item.id, "text": item.text} for item in self.fragments],
        }


def _messages(record: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    raw = record.get("context", [])
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, Mapping)]


def _attachments(record: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    raw = record.get("attachments", [])
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, Mapping)]


def build_package(record: Mapping[str, Any]) -> DlpPackage:
    """Собирает полный пакет проверки для операции."""
    request_id = str(record["request_id"])
    fragments: list[DlpFragment] = []
    parts: list[PackagePart] = []
    total_bytes = 0

    def add(text: object, role: PackageRole, source: PackageSource, fragment_id: str) -> None:
        nonlocal total_bytes
        if not isinstance(text, str) or not text:
            return
        total_bytes += len(text.encode("utf-8"))
        if total_bytes > MAX_PACKAGE_TEXT_BYTES:
            raise PackageLimitError("DLP package text exceeds 64 KiB")
        fragments.append(DlpFragment(id=fragment_id, text=text))
        parts.append(PackagePart(id=fragment_id, role=role, source=source, order=len(parts)))
        if len(fragments) > MAX_PACKAGE_FRAGMENTS:
            raise PackageLimitError("DLP package exceeds 25 fragments")

    history_index = 0
    for message in _messages(record):
        role = message.get("role")
        if role not in ("user", "assistant"):
            raise ValueError("History role must be user or assistant")
        content = message.get("content")
        if isinstance(content, str) and content:
            add(content, role, "history", f"h{history_index}")
            history_index += 1

    file_index = 0
    for attachment in _attachments(record):
        text = attachment.get("text")
        if isinstance(text, str) and text:
            add(text, "user", "attachment", f"f{file_index}")
            file_index += 1

    add(record.get("text", ""), "user", "message", "m")
    return DlpPackage(request_id=request_id, fragments=tuple(fragments), parts=tuple(parts))
