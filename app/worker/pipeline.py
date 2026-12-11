"""Этап DLP в воркере (задача 7) + таймаут зависшей задачи (задача 10).

Поток обработки одного request_id:
  1. Запись запроса берётся из Redis.
  2. Каждое сообщение (история context + новое сообщение) отправляется в DLP
     отдельной задачей K2: task_id = "{request_id}-m{i}" (предложение Router из
     Router_contracts 0.2, раздел "Как проверять историю диалога"; не утверждено
     архитектором - см. замечание 5 спринта).
  3. Статус каждой задачи опрашивается до done/failed или дедлайна.
  4. Итог по правилам K2: block -> запрос blocked; failed/HTTP-ошибка/нет ответа/
     долгий нет результата -> запрос failed; allow/mask -> запрос готов к этапу
     модели (ready_for_model), модель пока НЕ вызывается: этап модели - задача 9
     (Ходаков, K3).

Карта замен (placeholder_map) сохраняется в отдельный ключ Redis и не
возвращается по K1 и не попадает в логи (правило K2, пункт 3). При terminal
(blocked/failed) карта не создаётся.
"""
from __future__ import annotations

import logging
import time

from .. import storage
from ..config import Settings
from .dlp_client import (
    CODE_DLP_FAILED,
    CODE_TIMEOUT,
    DlpClient,
    DlpClientError,
)

log = logging.getLogger(__name__)


def _poll_until_terminal(dlp: DlpClient, task_id: str, deadline: float, settings: Settings) -> dict:
    """Опрашивает GET /v1/mask/{task_id} до done/failed или дедлайна.

    Дедлайн (задача 10): если задача "зависла" и не выдала конечный результат
    за DLP_TASK_DEADLINE_S, запрос завершается failed с кодом TIMEOUT.
    """
    while True:
        state = dlp.get_task(task_id)
        status = state.get("status")
        if status in ("done", "failed"):
            return state
        if time.monotonic() >= deadline:
            raise DlpClientError(CODE_TIMEOUT, "DLP task deadline exceeded")
        time.sleep(settings.dlp_poll_interval_s)


def _merge_maps(target: dict, addition: dict) -> None:
    """Объединение карт замен разных сообщений с проверкой коллизий токенов
    (Router_contracts 0.2: "Когда объединяем карты замен, надо проверить, что
    токены из разных задач не совпали")."""
    for token, meta in addition.items():
        existing = target.get(token)
        if existing is not None and existing != meta:
            raise DlpClientError("DLP_ERROR", "Placeholder token collision across messages")
        target[token] = meta


def process_request(client, dlp: DlpClient, settings: Settings, request_id: str) -> dict | None:
    record = storage.get_request(client, request_id)
    if record is None:
        log.warning("worker: record missing request_id=%s", request_id)
        return None
    if record.get("status") != "pending":
        # Повтор поставил в очередь уже обработанный запрос - не обрабатываем дважды.
        log.info("worker: skip non-pending request_id=%s status=%s", request_id, record.get("status"))
        return record

    messages = [
        {"role": m["role"], "content": m["content"]} for m in record.get("context", [])
    ] + [{"role": "user", "content": record["text"]}]

    deadline = time.monotonic() + settings.dlp_task_deadline_s
    masked_messages: list[dict] = []
    merged_map: dict[str, dict] = {}

    try:
        for i, message in enumerate(messages):
            task_id = f"{request_id}-m{i}"
            dlp.create_task(task_id, message["content"])
            log.info("worker: dlp task created request_id=%s task_id=%s msg_index=%d", request_id, task_id, i)

            state = _poll_until_terminal(dlp, task_id, deadline, settings)

            if state["status"] == "failed":
                dlp_error = state.get("error", {})
                raise DlpClientError(
                    CODE_DLP_FAILED,
                    "DLP task failed ({})".format(dlp_error.get("code", "UNKNOWN")),
                )

            verdict = state.get("verdict")
            if verdict == "block":
                reason_code = state.get("block_reason_code") or "DLP_POLICY"
                return _finish_blocked(client, settings, request_id, reason_code)

            # allow: masked_text = разрешённый текст как есть; mask: замаскированный.
            if verdict == "mask":
                _merge_maps(merged_map, state.get("placeholder_map", {}))
            masked_messages.append({"role": message["role"], "content": state.get("masked_text")})
    except DlpClientError as exc:
        return _finish_failed(client, settings, request_id, exc.code, exc.message)

    # allow/mask: запрос готов к этапу модели. Модель здесь не вызывается -
    # этап модели реализует задача 9 (Ходаков, K3).
    if merged_map:
        storage.save_map(client, request_id, merged_map, settings.map_ttl_s)
    overall_verdict = "mask" if any(
        token_map.get("type") is not None for token_map in merged_map.values()
    ) else "allow"

    def _mutate(rec: dict) -> None:
        rec["stage"] = "ready_for_model"
        rec["verdict"] = overall_verdict
        rec["masked_messages"] = masked_messages
        rec["updated_at"] = time.time()

    record = storage.update_request(client, request_id, _mutate, settings.request_raw_ttl_s)
    log.info(
        "worker: dlp stage complete request_id=%s verdict=%s messages=%d stage=ready_for_model",
        request_id,
        overall_verdict,
        len(masked_messages),
    )
    return record


def _finish_failed(client, settings: Settings, request_id: str, code: str, message: str) -> dict | None:
    def _mutate(rec: dict) -> None:
        rec["status"] = "failed"
        rec["error"] = {"code": code, "message": message}
        rec["stage"] = None
        rec["updated_at"] = time.time()

    record = storage.update_request(client, request_id, _mutate, settings.result_ttl_s)
    log.info("worker: request failed request_id=%s code=%s", request_id, code)
    return record


def _finish_blocked(client, settings: Settings, request_id: str, reason_code: str) -> dict | None:
    def _mutate(rec: dict) -> None:
        rec["status"] = "blocked"
        rec["reason_code"] = reason_code
        rec["stage"] = None
        rec["updated_at"] = time.time()

    record = storage.update_request(client, request_id, _mutate, settings.result_ttl_s)
    log.info("worker: request blocked request_id=%s reason_code=%s", request_id, reason_code)
    return record
