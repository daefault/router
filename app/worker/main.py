"""Воркер Router: берёт request_id из очереди Redis и проходит этап DLP."""

from __future__ import annotations

import logging
import signal
from types import FrameType
from typing import Any, cast

from redis.exceptions import ResponseError

from ..config import Settings
from ..logging_setup import setup_logging
from ..redis_client import make_redis_client
from .dlp_client import DlpClient
from .pipeline import process_request

log = logging.getLogger(__name__)


def _handle_stop(_signum: int, _frame: FrameType | None) -> None:
    # Docker останавливает контейнер SIGTERM: переводим его в штатный выход
    # из цикла, чтобы закрыть клиенты DLP и Redis.
    raise KeyboardInterrupt


def main() -> None:
    signal.signal(signal.SIGTERM, _handle_stop)
    settings = Settings.from_env()
    setup_logging(settings.log_level)
    client = make_redis_client(settings.redis_url)
    dlp = DlpClient(
        settings.dlp_base_url,
        settings.dlp_token,
        deadline_s=settings.dlp_task_deadline_s,
        poll_start_s=settings.dlp_poll_start_s,
        poll_max_s=settings.dlp_poll_max_s,
        poll_jitter=settings.dlp_poll_jitter,
        http_timeout_s=settings.dlp_http_timeout_s,
        ca_file=settings.dlp_ca_file,
        verify=settings.dlp_verify,
    )
    log.info(
        "worker started queue=%s dlp_base_url=%s deadline_s=%.1f",
        settings.queue_key,
        settings.dlp_base_url,
        settings.dlp_task_deadline_s,
    )
    try:
        while True:
            try:
                item = cast(
                    list[Any] | None,
                    client.brpop([settings.queue_key], timeout=1),
                )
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
                # В логах только тип исключения: без текста и ответа DLP.
                log.error(
                    "worker: unexpected error request_id=%s type=%s",
                    request_id,
                    type(exc).__name__,
                )
    except KeyboardInterrupt:
        log.info("worker stopped by keyboard interrupt")
    finally:
        dlp.close()
        client.close()


if __name__ == "__main__":
    main()
