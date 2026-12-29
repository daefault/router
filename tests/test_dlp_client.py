"""Клиент DLP на синтетических HTTP-ответах."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
import pytest

from app.core.config import RouterSettings
from app.domain.dlp_package import DlpPackage
from app.infrastructure.dlp.client import (
    CODE_DLP_EXPIRED,
    CODE_DLP_INVALID_RESPONSE,
    CODE_DLP_TIMEOUT,
    CODE_DLP_UNAVAILABLE,
    DlpClient,
    DlpClientError,
    DlpResult,
)

REQUEST_ID = "81823796-ec17-4911-a66e-062ac0a378b2"


class FakeClock:
    def __init__(self) -> None:
        self.value = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.value

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.value += max(seconds, 0.0)


def package() -> DlpPackage:
    return DlpPackage(
        request_id=REQUEST_ID,
        fragments=(),
    )


def package_with_text(text: str = "Позвони +7 900 000-00-00") -> DlpPackage:
    from app.domain.dlp_package import DlpFragment

    return DlpPackage(
        request_id=REQUEST_ID,
        fragments=(DlpFragment(id="m", text=text),),
    )


def future_iso() -> str:
    return (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat().replace("+00:00", "Z")


def done(
    request_id: str = REQUEST_ID,
    *,
    verdict: str = "allow",
    fragments: list[dict[str, str]] | None = None,
    incident: dict[str, Any] | None = None,
    expires_at: str | None = None,
) -> dict[str, Any]:
    if fragments is None:
        fragments = [{"id": "m", "text": "Позвони +7 900 000-00-00"}]
    if incident is None:
        incident = {"detected": False, "entity_counts": {}}
    return {
        "request_id": request_id,
        "status": "done",
        "verdict": verdict,
        "fragments": fragments,
        "incident": incident,
        "expires_at": expires_at if expires_at is not None else future_iso(),
    }


def make_client(
    handler: Callable[[httpx.Request], httpx.Response],
    *,
    clock: FakeClock | None = None,
    deadline_s: float = 20.0,
    base_url: str = "http://dlp.test",
    token: str = "test-dlp-token",
    poll_start_s: float = 0.01,
    poll_max_s: float = 0.02,
    poll_jitter: float = 0.0,
    rand: Callable[[], float] | None = None,
) -> tuple[DlpClient, FakeClock]:
    clock = clock or FakeClock()
    client = DlpClient(
        base_url,
        token,
        deadline_s=deadline_s,
        poll_start_s=poll_start_s,
        poll_max_s=poll_max_s,
        poll_jitter=poll_jitter,
        http_timeout_s=1.0,
        transport=httpx.MockTransport(handler),
        sleep=clock.sleep,
        monotonic=clock.monotonic,
        rand=rand or (lambda: 0.0),
    )
    return client, clock


def test_post_200_done_immediately() -> None:
    seen_headers: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(request.headers.get("authorization"))
        return httpx.Response(200, json=done())

    client, _ = make_client(handler)
    try:
        result = client.check(package_with_text())
    finally:
        client.close()
    assert isinstance(result, DlpResult)
    assert result.verdict == "allow"
    assert seen_headers == ["Bearer test-dlp-token"]


def test_post_202_then_two_pending_get_200_then_done() -> None:
    stages = iter(["pending", "pending", "done"])

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(202, json={"request_id": REQUEST_ID, "status": "pending"})
        stage = next(stages)
        if stage == "pending":
            return httpx.Response(200, json={"request_id": REQUEST_ID, "status": "pending"})
        return httpx.Response(200, json=done())

    client, clock = make_client(handler)
    try:
        result = client.check(package_with_text())
    finally:
        client.close()
    assert result.verdict == "allow"
    assert len(clock.sleeps) == 3


def test_block_with_empty_fragments_returns_block() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=done(
                verdict="block",
                fragments=[],
                incident={"detected": True, "entity_counts": {"phone": 1}},
            ),
        )

    client, _ = make_client(handler)
    try:
        result = client.check(package_with_text())
    finally:
        client.close()
    assert result.verdict == "block"
    assert result.fragments == ()


# По решению по карточке №251 приоритет у ROUTING.md: 401 и 403 дают
# DLP_UNAVAILABLE, а не отдельные коды из DLP_K2_ANSWERS.md.
@pytest.mark.parametrize("status", [401, 403, 404, 409, 413, 500, 503])
def test_dlp_http_errors_become_unavailable(status: int) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(status, json={"request_id": REQUEST_ID, "status": "failed"})

    client, _ = make_client(handler)
    try:
        with pytest.raises(DlpClientError) as caught:
            client.check(package_with_text())
    finally:
        client.close()
    assert caught.value.code == CODE_DLP_UNAVAILABLE
    assert calls == 1


def test_5xx_has_no_retry() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(503)

    client, _ = make_client(handler)
    try:
        with pytest.raises(DlpClientError) as caught:
            client.check(package_with_text())
    finally:
        client.close()
    assert caught.value.code == CODE_DLP_UNAVAILABLE
    assert calls == 1


def test_410_becomes_expired_without_retry() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(410, json={"request_id": REQUEST_ID, "status": "failed"})

    client, _ = make_client(handler)
    try:
        with pytest.raises(DlpClientError) as caught:
            client.check(package_with_text())
    finally:
        client.close()
    assert caught.value.code == CODE_DLP_EXPIRED
    assert calls == 1


def test_incomplete_response_is_invalid() -> None:
    payload = done()
    payload.pop("fragments")

    client, _ = make_client(lambda request: httpx.Response(200, json=payload))
    try:
        with pytest.raises(DlpClientError) as caught:
            client.check(package_with_text())
    finally:
        client.close()
    assert caught.value.code == CODE_DLP_INVALID_RESPONSE


def test_foreign_request_id_is_invalid() -> None:
    payload = done(request_id="11111111-1111-4111-8111-111111111111")
    client, _ = make_client(lambda request: httpx.Response(200, json=payload))
    try:
        with pytest.raises(DlpClientError) as caught:
            client.check(package_with_text())
    finally:
        client.close()
    assert caught.value.code == CODE_DLP_INVALID_RESPONSE


def test_expired_expires_at_becomes_expired() -> None:
    payload = done(expires_at="2000-01-01T00:00:00Z")
    client, _ = make_client(lambda request: httpx.Response(200, json=payload))
    try:
        with pytest.raises(DlpClientError) as caught:
            client.check(package_with_text())
    finally:
        client.close()
    assert caught.value.code == CODE_DLP_EXPIRED


def test_polled_done_without_expires_at_is_invalid() -> None:
    payload = done()
    payload.pop("expires_at")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(202, json={"request_id": REQUEST_ID, "status": "pending"})
        return httpx.Response(200, json=payload)

    client, _ = make_client(handler)
    try:
        with pytest.raises(DlpClientError) as caught:
            client.check(package_with_text())
    finally:
        client.close()
    assert caught.value.code == CODE_DLP_INVALID_RESPONSE


def test_hanging_check_returns_timeout_without_real_sleep() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(202, json={"request_id": REQUEST_ID, "status": "pending"})
        return httpx.Response(200, json={"request_id": REQUEST_ID, "status": "pending"})

    clock = FakeClock()
    client, _ = make_client(handler, clock=clock, deadline_s=0.05)
    try:
        with pytest.raises(DlpClientError) as caught:
            client.check(package_with_text())
    finally:
        client.close()
    assert caught.value.code == CODE_DLP_TIMEOUT
    assert all(value > 0 for value in clock.sleeps)


def test_dlp_failed_status_becomes_unavailable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(202, json={"request_id": REQUEST_ID, "status": "pending"})
        return httpx.Response(
            200,
            json={
                "request_id": REQUEST_ID,
                "status": "failed",
                "error": {"code": "PROCESSING_ERROR", "message": "synthetic"},
            },
        )

    client, _ = make_client(handler)
    try:
        with pytest.raises(DlpClientError) as caught:
            client.check(package_with_text())
    finally:
        client.close()
    assert caught.value.code == CODE_DLP_UNAVAILABLE


def test_block_with_fragments_is_invalid() -> None:
    payload = done(
        verdict="block",
        fragments=[{"id": "m", "text": "x"}],
        incident={"detected": True, "entity_counts": {"phone": 1}},
    )
    client, _ = make_client(lambda request: httpx.Response(200, json=payload))
    try:
        with pytest.raises(DlpClientError) as caught:
            client.check(package_with_text())
    finally:
        client.close()
    assert caught.value.code == CODE_DLP_INVALID_RESPONSE


def test_get_202_is_not_a_pending_poll_response() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(202, json={"request_id": REQUEST_ID, "status": "pending"})
        return httpx.Response(202, json={"request_id": REQUEST_ID, "status": "pending"})

    client, _ = make_client(handler)
    try:
        with pytest.raises(DlpClientError) as caught:
            client.check(package_with_text())
    finally:
        client.close()
    assert caught.value.code == CODE_DLP_INVALID_RESPONSE


def test_poll_jitter_uses_settings_and_stays_in_range() -> None:
    stages = iter(["pending", "pending", "done"])
    randoms = iter([0.0, 0.5, 1.0])

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(202, json={"request_id": REQUEST_ID, "status": "pending"})
        if next(stages) == "pending":
            return httpx.Response(200, json={"request_id": REQUEST_ID, "status": "pending"})
        return httpx.Response(200, json=done())

    client, clock = make_client(
        handler,
        poll_start_s=0.25,
        poll_max_s=1.0,
        poll_jitter=0.2,
        rand=lambda: next(randoms),
    )
    try:
        result = client.check(package_with_text())
    finally:
        client.close()
    assert result.verdict == "allow"
    assert clock.sleeps == pytest.approx([0.25, 0.55, 1.0])


def test_dlp_timing_values_come_from_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DLP_TASK_DEADLINE_S", "0.05")
    monkeypatch.setenv("DLP_POLL_START_S", "0.01")
    monkeypatch.setenv("DLP_POLL_MAX_S", "0.02")
    monkeypatch.setenv("DLP_POLL_JITTER", "0")
    settings = RouterSettings(_env_file=None)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(202, json={"request_id": REQUEST_ID, "status": "pending"})
        return httpx.Response(200, json={"request_id": REQUEST_ID, "status": "pending"})

    client, _ = make_client(
        handler,
        deadline_s=settings.dlp_deadline_seconds,
        poll_start_s=settings.dlp_poll_start_seconds,
        poll_max_s=settings.dlp_poll_max_seconds,
        poll_jitter=settings.dlp_poll_jitter,
    )
    try:
        with pytest.raises(DlpClientError) as caught:
            client.check(package_with_text())
    finally:
        client.close()
    assert caught.value.code == CODE_DLP_TIMEOUT


def test_deadline_is_counted_from_post() -> None:
    clock = FakeClock()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            clock.value += 19.95
            return httpx.Response(202, json={"request_id": REQUEST_ID, "status": "pending"})
        return httpx.Response(200, json={"request_id": REQUEST_ID, "status": "pending"})

    client, _ = make_client(
        handler,
        clock=clock,
        deadline_s=20.0,
        poll_start_s=0.01,
        poll_max_s=0.02,
    )
    try:
        with pytest.raises(DlpClientError) as caught:
            client.check(package_with_text())
    finally:
        client.close()
    assert caught.value.code == CODE_DLP_TIMEOUT
    assert sum(clock.sleeps) < 0.1


@pytest.mark.parametrize(
    ("base_url", "token"),
    [
        ("http://dlp-a.test", "synthetic-token-a"),
        ("https://dlp-b.test", "synthetic-token-b"),
    ],
)
def test_base_url_and_token_are_read_from_settings(
    monkeypatch: pytest.MonkeyPatch,
    base_url: str,
    token: str,
) -> None:
    monkeypatch.setenv("DLP_BASE_URL", base_url)
    monkeypatch.setenv("DLP_TOKEN", token)
    settings = RouterSettings(_env_file=None)
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=done())

    client, _ = make_client(
        handler,
        base_url=settings.dlp_base_url,
        token=settings.dlp_token,
    )
    try:
        result = client.check(package_with_text())
    finally:
        client.close()
    assert result.verdict == "allow"
    assert len(seen) == 1
    assert str(seen[0].url) == f"{base_url}/interop/v1/check"
    assert seen[0].headers["authorization"] == f"Bearer {token}"


@pytest.mark.parametrize("status", [401, 403, 500, 503])
def test_http_error_without_request_id_keeps_it_null(status: int) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, text="SYNTHETIC-DLP-BODY-CANARY")

    client, _ = make_client(handler)
    try:
        with pytest.raises(DlpClientError) as caught:
            client.check(package_with_text())
    finally:
        client.close()
    assert caught.value.code == CODE_DLP_UNAVAILABLE
    assert caught.value.request_id is None
    assert "SYNTHETIC-DLP-BODY-CANARY" not in str(caught.value)


def test_failed_status_without_request_id_keeps_it_null() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(202, json={"request_id": REQUEST_ID, "status": "pending"})
        return httpx.Response(
            200,
            json={
                "status": "failed",
                "error": {"code": "SYNTHETIC_ERROR", "message": "SYNTHETIC-DLP-BODY-CANARY"},
            },
        )

    client, _ = make_client(handler)
    try:
        with pytest.raises(DlpClientError) as caught:
            client.check(package_with_text())
    finally:
        client.close()
    assert caught.value.code == CODE_DLP_UNAVAILABLE
    assert caught.value.request_id is None
    assert "SYNTHETIC-DLP-BODY-CANARY" not in str(caught.value)


def test_allow_with_changed_text_is_invalid() -> None:
    payload = done(
        verdict="allow",
        fragments=[{"id": "m", "text": "Позвони +7 900 000-00-01"}],
    )
    client, _ = make_client(lambda request: httpx.Response(200, json=payload))
    try:
        with pytest.raises(DlpClientError) as caught:
            client.check(package_with_text())
    finally:
        client.close()
    assert caught.value.code == CODE_DLP_INVALID_RESPONSE


def test_mask_without_incident_is_invalid() -> None:
    payload = done(
        verdict="mask",
        fragments=[{"id": "m", "text": "Позвони <PHONE_1>"}],
    )
    payload.pop("incident")
    client, _ = make_client(lambda request: httpx.Response(200, json=payload))
    try:
        with pytest.raises(DlpClientError) as caught:
            client.check(package_with_text())
    finally:
        client.close()
    assert caught.value.code == CODE_DLP_INVALID_RESPONSE


def test_immediate_done_without_expires_at_is_allowed() -> None:
    payload = done()
    payload.pop("expires_at")
    client, _ = make_client(lambda request: httpx.Response(200, json=payload))
    try:
        result = client.check(package_with_text())
    finally:
        client.close()
    assert result.verdict == "allow"
    assert result.expires_at is None
