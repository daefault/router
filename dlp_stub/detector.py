"""Синтетические детекторы заглушки DLP (только для стенда S1).

Настоящие DLP 1 и DLP 2 (Шестаков, Бородина) реализуют полноценное
распознавание; здесь минимальные regex-правила, чтобы демонстрировать
вердикты, карту замен и счётчики. Только синтетические данные (INTERFACE_MAP:
"Mock only synthetic").

Типы данных - обязательный список K2 v1.1.0. Реализованы детекторы для
person, phone, email, passport, api_key, inn; остальные типы добавят DLP-команды.
"""
from __future__ import annotations

import re
import secrets
from dataclasses import dataclass

# Типы данных K2 v1.1.0 (Router_contracts 0.2, "Правила K2")
K2_ENTITY_TYPES = (
    "person", "phone", "email", "passport", "bank_details", "api_key",
    "inn", "kpp", "ogrn", "organization", "other",
)


@dataclass(frozen=True)
class Entity:
    etype: str
    value: str
    start: int
    end: int


_PATTERNS: list[tuple[str, re.Pattern]] = [
    ("phone", re.compile(r"(?:\+7|8)[\s\-\(\)]?\d{3}[\s\-\(\)]?\d{3}[\s\-\(\)]?\d{2}[\s\-\(\)]?\d{2}")),
    ("email", re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+")),
    ("api_key", re.compile(r"\bsk-[A-Za-z0-9]{16,}\b")),
    ("passport", re.compile(r"\b\d{4}\s\d{6}\b")),
    ("inn", re.compile(r"\b\d{10}\b")),
]

# Частые не-имена, которые начинаются с заглавной буквы (исключаются из
# синтетического детектора person; полноценный NER делают команды DLP).
_CAP_WORD = re.compile(r"[А-ЯЁ][а-яё]+")
_PERSON_STOPWORDS = {
    "Позвони", "Напиши", "Отправь", "Подготовь", "Расскажи", "Скажи",
    "Сделай", "Напомни", "Проверь", "Создай", "Составь", "Найди",
    "Покажи", "Объясни", "Переведи", "Спасибо", "Привет", "Здравствуй",
    "Здравствуйте", "Добрый", "Уважаемый", "Пожалуйста", "Срочно",
    "Вопрос", "Отчёт", "Отчет", "Структура", "Телефон", "Почта",
    "Данные", "Ключ", "Квартал",
}


def _detect_persons(text: str) -> list[Entity]:
    """Синтетический детектор person: пара заглавных слов через один пробел,
    оба слова не из списка частых не-имён."""
    words = [(m.start(), m.end(), m.group(0)) for m in _CAP_WORD.finditer(text)]
    entities: list[Entity] = []
    i = 0
    while i < len(words) - 1:
        start1, end1, word1 = words[i]
        start2, end2, word2 = words[i + 1]
        adjacent = end1 + 1 == start2  # ровно один пробел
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
        for m in pattern.finditer(text):
            found.append((m.start(), m.end(), etype, m.group(0)))
    found.sort(key=lambda t: (t[0], -(t[1] - t[0])))
    result: list[Entity] = []
    last_end = -1
    for start, end, etype, value in found:
        if start >= last_end:
            result.append(Entity(etype=etype, value=value, start=start, end=end))
            last_end = end
    return result


def make_token(etype: str, seq: int) -> str:
    """Токен формата {{DLP_<ТИП>_<НОМЕР>_<СЛУЧАЙНАЯ ЧАСТЬ>}}, K2 v1.1.0.

    Случайная часть - 8 hex-символов CSPRNG (кандидат RFC-K2-001: 128 бит на
    задачу). Токен не является хешем значения.
    """
    rnd = secrets.token_hex(4).upper()
    return f"{{{{DLP_{etype.upper()}_{seq:03d}_{rnd}}}}}"


def mask_text(text: str, entities: list[Entity]) -> tuple[str, dict, dict]:
    """Заменяет найденные значения токенами.

    Возвращает (masked_text, placeholder_map, entity_counts):
      placeholder_map: токен -> {"type": ..., "original_value": ...}
      entity_counts:  счётчики вхождений по типам (кандидат RFC-K2-001:
                      occurrences per type).
    Одинаковые значение+тип внутри задачи получают один и тот же токен
    (кандидат RFC-K2-001: reuse within task).
    """
    masked = text
    placeholder_map: dict[str, dict] = {}
    tokens_by_value: dict[tuple[str, str], str] = {}
    counters: dict[str, int] = {}
    entity_counts: dict[str, int] = {}

    for entity in reversed(entities):
        key = (entity.etype, entity.value)
        if key not in tokens_by_value:
            counters[entity.etype] = counters.get(entity.etype, 0) + 1
            tokens_by_value[key] = make_token(entity.etype, counters[entity.etype])
        token = tokens_by_value[key]
        masked = masked[: entity.start] + token + masked[entity.end :]
        entity_counts[entity.etype] = entity_counts.get(entity.etype, 0) + 1
        placeholder_map[token] = {"type": entity.etype, "original_value": entity.value}

    return masked, placeholder_map, entity_counts
