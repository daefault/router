"""Воркер Router (S1): берёт request_id из очереди Redis и проходит этап DLP.

Запуск: python -m app.worker.main

Адрес DLP задаётся в настройках (DLP_BASE_URL) - переключение между DLP 1 и
DLP 2 без изменения кода. Вызов модели не реализован: это задача 9 (Ходаков,
K3) - после allow/mask запрос остаётся в pending в состоянии ready_for_model.
"""
from __future__ import annotations

import logging

from redis.exceptions import ResponseError

from ..config import Settings
from ..logging_setup import setup_logging
from ..redis_client import make_redis_client
from .dlp_client import DlpClient
from .pipeline import process_request

log = logging.getLogger(__name__)


def main() -> None:
    settings = Settings.from_env()
    setup_logging(settings.log_level)
    client = make_redis_client(settings.redis_url)
    dlp = DlpClient(settings.dlp_base_url, settings.dlp_http_timeout_s)
    log.info(
        "worker started queue=%s dlp_base_url=%s deadline_s=%.1f poll_s=%.2f",
        settings.queue_key,
        settings.dlp_base_url,
        settings.dlp_task_deadline_s,
        settings.dlp_poll_interval_s,
    )
    try:
        while True:
            try:
                item = client.brpop(settings.queue_key, timeout=1)
            except ResponseError as exc:
                log.error("worker: redis queue error %s", exc)
                raise
            if item is None:
                continue
            _, request_id = item
            log.info("worker: picked request_id=%s", request_id)
            try:
                process_request(client, dlp, settings, request_id)
            except Exception as exc:  # noqa: BLE001 - воркер не должен падать на одной задаче
                # В логах только тип исключения: без текста пользователя и карты замен.
                log.error(
                    "worker: unexpected error request_id=%s type=%s", request_id, type(exc).__name__
                )
    except KeyboardInterrupt:
        log.info("worker stopped by keyboard interrupt")
    finally:
        dlp.close()
        client.close()


if __name__ == "__main__":
    main()
