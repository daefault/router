"""Синтетические детекторы заглушки DLP.

Только синтетика. Настоящие DLP реализуют полноценное распознавание; здесь
минимальные правила для демонстрации вердиктов и замен вида <PHONE_1>.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Entity:
    etype: str
    value: str
    start: int
    end: int


_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "phone",
        re.compile(r"(?:\+7|8)[\s\-\(\)]?\d{3}[\s\-\(\)]?\d{3}[\s\-\(\)]?\d{2}[\s\-\(\)]?\d{2}"),
    ),
    ("email", re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+")),
    ("api_key", re.compile(r"\bsk-[A-Za-z0-9]{16,}\b")),
    ("passport", re.compile(r"\b\d{4}\s\d{6}\b")),
    ("inn", re.compile(r"\b\d{10}\b")),
]

_CAP_WORD = re.compile(r"[А-ЯЁ][а-яё]+")
_PERSON_STOPWORDS = {
    "Позвони",
    "Напиши",
    "Отправь",
    "Подготовь",
    "Расскажи",
    "Скажи",
    "Сделай",
    "Напомни",
    "Проверь",
    "Создай",
    "Составь",
    "Найди",
    "Покажи",
    "Объясни",
    "Переведи",
    "Спасибо",
    "Привет",
    "Здравствуй",
    "Здравствуйте",
    "Добрый",
    "Уважаемый",
    "Пожалуйста",
    "Срочно",
    "Вопрос",
    "Отчёт",
    "Отчет",
    "Структура",
    "Телефон",
    "Почта",
    "Данные",
    "Ключ",
    "Квартал",
}


def _detect_persons(text: str) -> list[Entity]:
    words = [(m.start(), m.end(), m.group(0)) for m in _CAP_WORD.finditer(text)]
    entities: list[Entity] = []
    i = 0
    while i < len(words) - 1:
        start1, end1, word1 = words[i]
        start2, end2, word2 = words[i + 1]
        adjacent = end1 + 1 == start2
        if adjacent and word1 not in _PERSON_STOPWORDS and word2 not in _PERSON_STOPWORDS:
            entities.append(Entity(etype="person", value=text[start1:end2], start=start1, end=end2))
            i += 2
        else:
            i += 1
    return entities


def detect(text: str) -> list[Entity]:
    """Находит сущности, снимает пересечения (оставляет более длинное совпадение)."""
    found: list[tuple[int, int, str, str]] = []
    for entity in _detect_persons(text):
        found.append((entity.start, entity.end, entity.etype, entity.value))
    for etype, pattern in _PATTERNS:
        for match in pattern.finditer(text):
            found.append((match.start(), match.end(), etype, match.group(0)))
    found.sort(key=lambda item: (item[0], -(item[1] - item[0])))
    result: list[Entity] = []
    last_end = -1
    for start, end, etype, value in found:
        if start >= last_end:
            result.append(Entity(etype=etype, value=value, start=start, end=end))
            last_end = end
    return result


def make_token(etype: str, seq: int) -> str:
    return f"<{etype.upper()}_{seq}>"


def mask_text(
    text: str,
    entities: list[Entity],
    *,
    counters: dict[str, int] | None = None,
    tokens_by_value: dict[tuple[str, str], str] | None = None,
) -> tuple[str, dict[str, int]]:
    """Заменяет найденные значения токенами.

    Счётчики можно передать общими для всего пакета, чтобы номера не
    повторялись между фрагментами. Возвращает (masked_text, entity_counts).
    """
    seq_by_type = counters if counters is not None else {}
    tokens = tokens_by_value if tokens_by_value is not None else {}
    masked = text
    entity_counts: dict[str, int] = {}
    for entity in reversed(entities):
        key = (entity.etype, entity.value)
        token = tokens.get(key)
        if token is None:
            seq_by_type[entity.etype] = seq_by_type.get(entity.etype, 0) + 1
            token = make_token(entity.etype, seq_by_type[entity.etype])
            tokens[key] = token
        masked = masked[: entity.start] + token + masked[entity.end :]
        entity_counts[entity.etype] = entity_counts.get(entity.etype, 0) + 1
    return masked, entity_counts
