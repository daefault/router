"""Сборка пакета фрагментов для DLP.

В спринте 2 в пакет отправляется только новое сообщение. Порядок для будущего
расширения: история -> тексты файлов -> новое сообщение; ID уникальны внутри
пакета. Пустой фрагмент не добавляется.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping


@dataclass(frozen=True)
class DlpFragment:
    id: str
    text: str


@dataclass(frozen=True)
class DlpPackage:
    request_id: str
    fragments: tuple[DlpFragment, ...]

    def as_payload(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "fragments": [{"id": item.id, "text": item.text} for item in self.fragments],
        }


def build_package(record: Mapping[str, Any]) -> DlpPackage:
    """Собирает пакет для операции.

    История и файлы в пакет пока не входят: их добавление относится к задаче 16.
    Порядок и идентификаторы новых частей задаются здесь, а не в клиенте DLP.
    """
    request_id = str(record["request_id"])
    text = record.get("text", "")
    fragments: list[DlpFragment] = []
    if isinstance(text, str) and text:
        fragments.append(DlpFragment(id="m", text=text))
    return DlpPackage(request_id=request_id, fragments=tuple(fragments))
