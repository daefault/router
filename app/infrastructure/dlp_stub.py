from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime, timedelta
import re
from typing import Literal

from app.domain.models import DlpCheckResult, DlpFragment, DlpIncident, utc_now

StubDlpMode = Literal[
    "auto", "allow", "mask", "block", "unavailable", "timeout", "expired", "invalid_response"
]

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_PHONE_RE = re.compile(r"\+?\d[\d\s\-()]{8,}\d")
_BLOCK_RE = re.compile(r"(BLOCK_POLICY_TRIGGER|TOP_SECRET_BLOCK)", re.IGNORECASE)


class StubDlpClient:
    """DLP внутри процесса для тестов. Сервис ходит в DLP по HTTP: dlp/http_client.py."""

    def __init__(
        self,
        *,
        default_mode: StubDlpMode = "auto",
        ttl_seconds: int = 1800,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self._default_mode: StubDlpMode = default_mode
        self._request_modes: dict[str, StubDlpMode] = {}
        self._ttl_seconds = ttl_seconds
        self._clock = clock
        self._ready = True
        self._total_checks = 0

    @property
    def total_checks(self) -> int:
        return self._total_checks

    def set_ready(self, ready: bool) -> None:
        self._ready = bool(ready)

    def set_request_mode(self, request_id: str, mode: StubDlpMode | None) -> None:
        if mode is None:
            self._request_modes.pop(request_id, None)
        else:
            self._request_modes[request_id] = mode

    async def is_ready(self) -> bool:
        return self._ready

    async def aclose(self) -> None:
        return None

    async def check_batch(
        self, request_id: str, fragments: Sequence[DlpFragment], timeout_seconds: float
    ) -> DlpCheckResult:
        del timeout_seconds
        self._total_checks += 1
        if not self._ready:
            return DlpCheckResult(request_id, "failed", error_code="DLP_UNAVAILABLE")

        mode = self._request_modes.get(request_id, self._default_mode)
        now = self._clock()
        exp = now + timedelta(seconds=self._ttl_seconds)

        if mode in ("unavailable", "timeout"):
            return DlpCheckResult(request_id, "failed", error_code=f"DLP_{mode.upper()}")
        if mode == "invalid_response":
            return DlpCheckResult("wrong-request-id", "done", "allow", tuple(fragments), DlpIncident(False))
        if mode == "expired":
            return DlpCheckResult(
                request_id, "done", "allow", tuple(fragments), DlpIncident(False), now - timedelta(seconds=5), True
            )
        if mode == "allow":
            return DlpCheckResult(request_id, "done", "allow", tuple(fragments), DlpIncident(False), exp, True)
        if mode == "block" or (mode == "auto" and any(_BLOCK_RE.search(f.text) for f in fragments)):
            return DlpCheckResult(request_id, "done", "block", (), DlpIncident(True, {"api_key": 1}), exp, True)

        emails = phones = 0
        masked: list[DlpFragment] = []
        for f in fragments:
            def _sub_email(_m: re.Match[str]) -> str:
                nonlocal emails
                emails += 1
                return f"<EMAIL_{emails}>"

            def _sub_phone(_m: re.Match[str]) -> str:
                nonlocal phones
                phones += 1
                return f"<PHONE_{phones}>"

            masked.append(DlpFragment(f.id, _PHONE_RE.sub(_sub_phone, _EMAIL_RE.sub(_sub_email, f.text))))

        counts = {k: v for k, v in (("email", emails), ("phone", phones)) if v}
        if counts or mode == "mask":
            if not counts:
                counts = {"other": 1}
                masked[0] = DlpFragment(masked[0].id, f"<MASKED_1> {masked[0].text}")
            return DlpCheckResult(request_id, "done", "mask", tuple(masked), DlpIncident(True, counts), exp, True)
        return DlpCheckResult(request_id, "done", "allow", tuple(fragments), DlpIncident(False), exp, True)
