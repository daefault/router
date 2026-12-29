"""Порт DLP поверх клиента K2: переводит ответ и ошибки клиента в доменные типы."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from datetime import datetime

from app.core.config import RouterSettings
from app.domain.dlp_package import DlpPackage
from app.domain.models import DlpCheckResult, DlpFragment
from app.infrastructure.dlp.client import DlpClient, DlpClientError


class HttpDlpClient:
    """Клиент K2 синхронный, поэтому каждый вызов идёт в отдельном потоке."""

    def __init__(self, client: DlpClient, *, ready_timeout_seconds: float) -> None:
        self._client = client
        self._ready_timeout = ready_timeout_seconds

    @classmethod
    def from_settings(cls, settings: RouterSettings) -> HttpDlpClient:
        client = DlpClient(
            settings.dlp_base_url,
            settings.dlp_token,
            deadline_s=settings.dlp_deadline_seconds,
            poll_start_s=settings.dlp_poll_start_seconds,
            poll_max_s=settings.dlp_poll_max_seconds,
            poll_jitter=settings.dlp_poll_jitter,
            http_timeout_s=settings.dlp_http_timeout_seconds,
            ca_file=settings.dlp_ca_file,
            verify=settings.dlp_verify,
        )
        return cls(client, ready_timeout_seconds=settings.dlp_ready_timeout_seconds)

    async def is_ready(self) -> bool:
        return await asyncio.to_thread(self._client.is_ready, self._ready_timeout)

    async def check_batch(
        self, request_id: str, fragments: Sequence[DlpFragment], timeout_seconds: float
    ) -> DlpCheckResult:
        package = DlpPackage(request_id=request_id, fragments=tuple(fragments))
        try:
            result = await asyncio.to_thread(self._client.check, package, timeout_seconds)
        except DlpClientError as exc:
            return DlpCheckResult(request_id, "failed", error_code=exc.code)
        return DlpCheckResult(
            request_id=result.request_id,
            status="done",
            verdict=result.verdict,
            fragments=result.fragments,
            incident=result.incident,
            expires_at=datetime.fromisoformat(result.expires_at) if result.expires_at else None,
            asynchronous=result.asynchronous,
        )

    async def aclose(self) -> None:
        self._client.close()
