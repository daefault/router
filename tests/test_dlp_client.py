"""Клиент DLP на синтетических HTTP-ответах."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
import pytest

from app.worker.dlp_client import (
    CODE_DLP_EXPIRED,
    CODE_DLP_INVALID_RESPONSE,
    CODE_DLP_TIMEOUT,
    CODE_DLP_UNAVAILABLE,
    DlpClient,
    DlpClientError,
    DlpResult,
)
from app.worker.dlp_package import DlpPackage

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
    from app.worker.dlp_package import DlpFragment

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
) -> tuple[DlpClient, FakeClock]:
    clock = clock or FakeClock()
    client = DlpClient(
        "http://dlp.test",
        "test-dlp-token",
        deadline_s=deadline_s,
        poll_start_s=0.01,
        poll_max_s=0.02,
        poll_jitter=0.0,
        http_timeout_s=1.0,
        transport=httpx.MockTransport(handler),
        sleep=clock.sleep,
        monotonic=clock.monotonic,
        rand=lambda: 0.0,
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
