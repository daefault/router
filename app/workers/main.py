"""Процесс воркера: python -m app.workers.main."""

from __future__ import annotations

import asyncio
import os
import signal
import socket

from app.container import RouterContainer, build_router_container
from app.core.safe_logging import log_safe_event


async def serve(container: RouterContainer, stop: asyncio.Event) -> None:
    """По сигналу остановки каждый обработчик заканчивает текущую задачу и выходит."""
    await container.processor.refresh_catalog()
    name = f"{socket.gethostname()}-{os.getpid()}"
    try:
        async with asyncio.TaskGroup() as group:
            for index in range(container.settings.worker_concurrency):
                group.create_task(container.build_worker(f"{name}-{index}").run(stop))
            log_safe_event(container.logger, "worker_started")
    finally:
        await container.aclose()
        log_safe_event(container.logger, "worker_stopped")


async def main() -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(number, lambda *_: loop.call_soon_threadsafe(stop.set))
    await serve(build_router_container(), stop)


if __name__ == "__main__":
    asyncio.run(main())
