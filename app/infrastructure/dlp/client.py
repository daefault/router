"""Клиент DLP по interop K2 1.0.0.

Один пакет - один POST /interop/v1/check. Если DLP ответила 202, клиент
опрашивает GET /interop/v1/check/{request_id} с дедлайном, отсчитываемым от
POST. Повторы HTTP-запроса отключены: 5xx и 410 сразу завершают операцию.

В исключения не попадают текст пользователя и тело ответа DLP. Коды ошибок
операции: DLP_UNAVAILABLE, DLP_INVALID_RESPONSE, DLP_TIMEOUT, DLP_EXPIRED.
"""

from __future__ import annotations

import logging
import random
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, NoReturn, cast

import httpx

from app.domain.models import DlpIncident

from app.domain.dlp_package import DlpFragment, DlpPackage

log = logging.getLogger(__name__)

CODE_DLP_UNAVAILABLE = "DLP_UNAVAILABLE"
CODE_DLP_INVALID_RESPONSE = "DLP_INVALID_RESPONSE"
CODE_DLP_TIMEOUT = "DLP_TIMEOUT"
CODE_DLP_EXPIRED = "DLP_EXPIRED"

Verdict = Literal["allow", "mask", "block"]


@dataclass(frozen=True)
class DlpResult:
    request_id: str
    verdict: Verdict
    fragments: tuple[DlpFragment, ...]
    expires_at: str | None
    incident: DlpIncident | None = None
    asynchronous: bool = False


class DlpClientError(Exception):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        request_id: str | None = None,
        http_status: int | None = None,
    ) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.request_id = request_id
        self.http_status = http_status


class DlpClient:
    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        deadline_s: float,
        poll_start_s: float,
        poll_max_s: float,
        poll_jitter: float,
        http_timeout_s: float,
        ca_file: str | Path | None = None,
        verify: bool = True,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        rand: Callable[[], float] = random.random,
    ) -> None:
        self._deadline_s = deadline_s
        self._poll_start_s = poll_start_s
        self._poll_max_s = poll_max_s
        self._poll_jitter = poll_jitter
        self._http_timeout_s = http_timeout_s
        self._sleep = sleep
        self._monotonic = monotonic
        self._rand = rand
        self._now = lambda: datetime.now(timezone.utc)

        if transport is None:
            verify_arg: bool | str = True
            if not verify:
                verify_arg = False
            elif ca_file is not None:
                verify_arg = str(ca_file)
            # retries=0 явно: HTTP-клиент не повторяет ни POST, ни GET.
            transport = httpx.HTTPTransport(retries=0, verify=verify_arg)
        self._client = httpx.Client(
            base_url=base_url.rstrip("/"),
            headers={"Authorization": f"Bearer {token}"},
            timeout=http_timeout_s,
            transport=transport,
        )

    def close(self) -> None:
        self._client.close()

    def is_ready(self, timeout_s: float) -> bool:
        try:
            return self._client.get("/health/ready", timeout=timeout_s).status_code == 200
        except httpx.HTTPError:
            return False

    def check(self, package: DlpPackage, deadline_s: float | None = None) -> DlpResult:
        """deadline_s укорачивает срок из настроек, когда общее время операции на исходе."""
        limit = self._deadline_s if deadline_s is None else min(self._deadline_s, deadline_s)
        deadline = self._monotonic() + limit
        payload = package.as_payload()
        response = self._request(
            "POST",
            "/interop/v1/check",
            deadline=deadline,
            json=payload,
        )
        body = self._json_body(response, expected_status=response.status_code)
        if response.status_code == 200:
            return self._parse_done(
                body,
                package=package,
                polled=False,
                deadline=deadline,
            )
        if response.status_code == 202:
            self._parse_pending(body, package.request_id)
            return self._poll(package, deadline)
        raise self._http_error(response, body)

    def _poll(self, package: DlpPackage, deadline: float) -> DlpResult:
        delay = min(self._poll_start_s, self._poll_max_s)
        while True:
            remaining = deadline - self._monotonic()
            if remaining <= 0:
                raise DlpClientError(CODE_DLP_TIMEOUT, "DLP check deadline exceeded")
            self._sleep(min(self._jitter(delay), remaining))
            if self._monotonic() >= deadline:
                raise DlpClientError(CODE_DLP_TIMEOUT, "DLP check deadline exceeded")

            response = self._request(
                "GET",
                f"/interop/v1/check/{package.request_id}",
                deadline=deadline,
            )
            if response.status_code != 200:
                body = self._json_body(response, expected_status=response.status_code)
                raise self._http_error(response, body)
            body = self._json_body(response, expected_status=200)
            status = self._status(body)
            if status == "pending":
                self._parse_pending(body, package.request_id)
                delay = min(self._poll_max_s, delay * 2)
                continue
            if status == "done":
                return self._parse_done(
                    body,
                    package=package,
                    polled=True,
                    deadline=deadline,
                )
            if status == "failed":
                raise DlpClientError(
                    CODE_DLP_UNAVAILABLE,
                    "DLP check failed",
                    request_id=self._optional_request_id(body),
                    http_status=200,
                )
            raise DlpClientError(
                CODE_DLP_INVALID_RESPONSE,
                "DLP returned unknown status",
                request_id=self._optional_request_id(body),
                http_status=200,
            )

    def _request(
        self,
        method: str,
        url: str,
        *,
        deadline: float,
        json: dict[str, Any] | None = None,
    ) -> httpx.Response:
        remaining = deadline - self._monotonic()
        if remaining <= 0:
            raise DlpClientError(CODE_DLP_TIMEOUT, "DLP check deadline exceeded")
        request_timeout = min(self._http_timeout_s, remaining)
        try:
            if method == "POST":
                return self._client.post(url, json=json, timeout=request_timeout)
            return self._client.get(url, timeout=request_timeout)
        except httpx.TimeoutException as exc:
            if remaining <= self._http_timeout_s or self._monotonic() >= deadline:
                raise DlpClientError(CODE_DLP_TIMEOUT, "DLP check deadline exceeded") from exc
            raise DlpClientError(CODE_DLP_UNAVAILABLE, "DLP transport timeout") from exc
        except httpx.HTTPError as exc:
            raise DlpClientError(CODE_DLP_UNAVAILABLE, "DLP transport error") from exc

    def _parse_pending(self, body: object, request_id: str) -> None:
        if not isinstance(body, dict):
            raise DlpClientError(CODE_DLP_INVALID_RESPONSE, "DLP response is not an object")
        if body.get("request_id") != request_id:
            raise DlpClientError(
                CODE_DLP_INVALID_RESPONSE,
                "DLP request_id does not match",
                request_id=self._optional_request_id(body),
            )
        if self._status(body) != "pending":
            raise DlpClientError(
                CODE_DLP_INVALID_RESPONSE,
                "DLP status is not pending",
                request_id=self._optional_request_id(body),
            )

    def _parse_done(
        self,
        body: object,
        *,
        package: DlpPackage,
        polled: bool,
        deadline: float,
    ) -> DlpResult:
        if not isinstance(body, dict):
            self._invalid("DLP response is not an object")
        if body.get("request_id") != package.request_id:
            self._invalid("DLP request_id does not match", body)
        if self._status(body) != "done":
            self._invalid("DLP status is not done", body)
        if self._monotonic() > deadline:
            raise DlpClientError(
                CODE_DLP_TIMEOUT,
                "DLP check deadline exceeded",
                request_id=self._optional_request_id(body),
                http_status=200,
            )

        verdict = body.get("verdict")
        if verdict not in ("allow", "mask", "block"):
            self._invalid("DLP returned unknown verdict", body)
        result_verdict = cast(Verdict, verdict)

        raw_fragments = body.get("fragments")
        if not isinstance(raw_fragments, list):
            self._invalid("DLP fragments are not a list", body)
        fragments = self._parse_fragments(raw_fragments, body)

        if verdict == "block":
            if fragments:
                self._invalid("DLP block must not contain fragments", body)
        else:
            self._validate_fragment_set(fragments, package, body)
            if verdict == "allow":
                original = {item.id: item.text for item in package.fragments}
                if any(item.text != original[item.id] for item in fragments):
                    self._invalid("DLP allow changed a fragment", body)
            else:
                for item in fragments:
                    if not isinstance(item.text, str):
                        self._invalid("DLP fragment text is not a string", body)

        incident = self._validate_incident(body, str(result_verdict))
        expires_at = self._validate_expires_at(body, polled=polled)
        return DlpResult(
            request_id=package.request_id,
            verdict=result_verdict,
            fragments=fragments,
            expires_at=expires_at,
            incident=incident,
            asynchronous=polled,
        )

    def _parse_fragments(
        self, raw_fragments: list[object], body: object
    ) -> tuple[DlpFragment, ...]:
        fragments: list[DlpFragment] = []
        for raw in raw_fragments:
            if not isinstance(raw, dict):
                self._invalid("DLP fragment is not an object", body)
            fragment_id = raw.get("id")
            text = raw.get("text")
            if not isinstance(fragment_id, str) or not isinstance(text, str):
                self._invalid("DLP fragment fields are invalid", body)
            fragments.append(DlpFragment(id=fragment_id, text=text))
        return tuple(fragments)

    def _validate_fragment_set(
        self, fragments: tuple[DlpFragment, ...], package: DlpPackage, body: object
    ) -> None:
        if len(fragments) != len(package.fragments):
            self._invalid("DLP fragment count does not match", body)
        for got, expected in zip(fragments, package.fragments, strict=True):
            if got.id != expected.id:
                self._invalid("DLP fragment id or order does not match", body)

    def _validate_incident(self, body: dict[str, Any], verdict: str) -> DlpIncident:
        incident = body.get("incident")
        if not isinstance(incident, dict):
            self._invalid("DLP incident is missing", body)
        detected = incident.get("detected")
        if not isinstance(detected, bool):
            self._invalid("DLP incident.detected is not boolean", body)
        counts = incident.get("entity_counts")
        if not isinstance(counts, dict):
            self._invalid("DLP incident.entity_counts is not an object", body)
        parsed_counts: dict[str, int] = {}
        for name, count in counts.items():
            if not isinstance(name, str) or not isinstance(count, int) or isinstance(count, bool):
                self._invalid("DLP incident.entity_counts is invalid", body)
            if count < 0:
                self._invalid("DLP incident.entity_counts is negative", body)
            parsed_counts[name] = count
        if verdict in ("mask", "block"):
            if not detected or not any(value > 0 for value in parsed_counts.values()):
                self._invalid("DLP incident is not confirmed", body)
        return DlpIncident(detected, parsed_counts)

    def _validate_expires_at(self, body: dict[str, Any], *, polled: bool) -> str | None:
        value = body.get("expires_at")
        if value is None:
            if polled:
                self._invalid("DLP polled response has no expires_at", body)
            return None
        if not isinstance(value, str):
            self._invalid("DLP expires_at is not a string", body)
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            self._invalid("DLP expires_at is not ISO-8601", body)
        offset = parsed.utcoffset()
        if parsed.tzinfo is None or offset is None:
            self._invalid("DLP expires_at has no timezone", body)
        if offset.total_seconds() != 0:
            self._invalid("DLP expires_at is not UTC", body)
        if parsed <= self._now():
            raise DlpClientError(
                CODE_DLP_EXPIRED,
                "DLP check result expired",
                request_id=self._optional_request_id(body),
            )
        return parsed.isoformat().replace("+00:00", "Z")

    def _json_body(self, response: httpx.Response, *, expected_status: int) -> object:
        try:
            return response.json()
        except ValueError:
            if 400 <= expected_status:
                return None
            raise DlpClientError(
                CODE_DLP_INVALID_RESPONSE,
                "DLP returned non-JSON payload",
                request_id=None,
                http_status=response.status_code,
            )

    def _http_error(self, response: httpx.Response, body: object) -> DlpClientError:
        request_id = self._optional_request_id(body) if isinstance(body, dict) else None
        if response.status_code == 410:
            code = CODE_DLP_EXPIRED
            message = "DLP check result expired"
        elif 200 <= response.status_code < 300 or 300 <= response.status_code < 400:
            code = CODE_DLP_INVALID_RESPONSE
            message = "DLP returned unexpected HTTP status"
        else:
            code = CODE_DLP_UNAVAILABLE
            message = f"DLP HTTP {response.status_code}"
        return DlpClientError(
            code,
            message,
            request_id=request_id,
            http_status=response.status_code,
        )

    @staticmethod
    def _status(body: object) -> str | None:
        if not isinstance(body, dict):
            return None
        status = body.get("status")
        return status if isinstance(status, str) else None

    @staticmethod
    def _optional_request_id(body: object) -> str | None:
        if not isinstance(body, dict):
            return None
        request_id = body.get("request_id")
        return request_id if isinstance(request_id, str) else None

    def _invalid(self, message: str, body: object | None = None) -> NoReturn:
        raise DlpClientError(
            CODE_DLP_INVALID_RESPONSE,
            message,
            request_id=self._optional_request_id(body),
        )

    def _jitter(self, delay: float) -> float:
        # Сдвиг только вверх: пауза не становится меньше стартовых 250 мс.
        jittered = delay + delay * self._poll_jitter * self._rand()
        return min(self._poll_max_s, jittered)
