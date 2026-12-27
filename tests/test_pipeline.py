"""Воркер: переходы DLP-этапа без вызова модели."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from time import time as real_time
from typing import Any

import pytest

from app import storage
from app.config import Settings
from app.domain.models import DlpIncident
from app.worker.dlp_client import DlpClientError, DlpResult
from app.worker.dlp_package import DlpFragment, DlpPackage, build_package
from app.worker.pipeline import process_request
from tests.conftest import FakeRedis

REQUEST_ID = "81823796-ec17-4911-a66e-062ac0a378b2"
EXPIRES = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat().replace("+00:00", "Z")


class FakeDlp:
    def __init__(self, result: DlpResult | None = None, error: DlpClientError | None = None):
        self.result = result
        self.error = error
        self.calls = 0
        self.packages: list[DlpPackage] = []

    def check(self, package: DlpPackage) -> DlpResult:
        self.calls += 1
        self.packages.append(package)
        if self.error is not None:
            raise self.error
        assert self.result is not None
        return self.result


def seed_record(
    fake_redis: FakeRedis,
    settings: Settings,
    *,
    age_seconds: int = 0,
) -> dict[str, Any]:
    created_at = datetime.fromtimestamp(real_time() - age_seconds, timezone.utc)
    record = storage.new_record(
        request_id=REQUEST_ID,
        chat_id="chat-1",
        owner="user-1",
        text="Позвони +7 900 000-00-00",
        context=[{"role": "user", "content": "Старое сообщение"}],
        attachments=[{"attachment_id": "att-1", "text": "Текст файла"}],
        model_preference={"mode": "auto"},
        allowed_model_ids=["model-a"],
        fingerprint="fingerprint",
        now_iso=created_at.isoformat().replace("+00:00", "Z"),
    )
    storage.save_request(fake_redis, record, settings.request_raw_ttl_s)
    return record


def test_package_includes_history_files_and_new_message(
    fake_redis: FakeRedis, settings: Settings
) -> None:
    record = seed_record(fake_redis, settings)
    package = build_package(record)
    assert package.request_id == REQUEST_ID
    assert [(item.id, item.text) for item in package.fragments] == [
        ("h0", "Старое сообщение"),
        ("f0", "Текст файла"),
        ("m", "Позвони +7 900 000-00-00"),
    ]
    assert [(part.id, part.role, part.source) for part in package.parts] == [
        ("h0", "user", "history"),
        ("f0", "user", "attachment"),
        ("m", "user", "message"),
    ]
    assert package.as_payload()["fragments"] == [
        {"id": "h0", "text": "Старое сообщение"},
        {"id": "f0", "text": "Текст файла"},
        {"id": "m", "text": "Позвони +7 900 000-00-00"},
    ]


def test_mask_stops_at_ready_for_model(fake_redis: FakeRedis, settings: Settings) -> None:
    seed_record(fake_redis, settings)
    dlp = FakeDlp(
        result=DlpResult(
            request_id=REQUEST_ID,
            verdict="mask",
            fragments=(
                DlpFragment(id="h0", text="Старое сообщение"),
                DlpFragment(id="f0", text="Текст файла"),
                DlpFragment(id="m", text="Позвони <PHONE_1>"),
            ),
            expires_at=EXPIRES,
            incident=DlpIncident(True, {"phone": 1}),
            asynchronous=True,
        )
    )
    process_request(fake_redis, dlp, settings, REQUEST_ID)  # type: ignore[arg-type]
    record = storage.get_request(fake_redis, REQUEST_ID)
    assert record is not None
    assert record["status"] == "pending"
    assert record["stage"] == "ready_for_model"
    assert record["text"] == "Позвони <PHONE_1>"
    assert record["verdict"] == "mask"
    assert record["dlp_expires_at"] == EXPIRES
    assert record["masked_messages"] == [
        {"role": "user", "content": "Старое сообщение"},
        {"role": "user", "content": "Текст файла"},
        {"role": "user", "content": "Позвони <PHONE_1>"},
    ]
    assert dlp.calls == 1
    assert len(dlp.packages) == 1
    assert [item.id for item in dlp.packages[0].fragments] == ["h0", "f0", "m"]


def test_allow_keeps_text_and_stops_at_ready_for_model(
    fake_redis: FakeRedis, settings: Settings
) -> None:
    seed_record(fake_redis, settings)
    dlp = FakeDlp(
        result=DlpResult(
            request_id=REQUEST_ID,
            verdict="allow",
            fragments=(
                DlpFragment(id="h0", text="Старое сообщение"),
                DlpFragment(id="f0", text="Текст файла"),
                DlpFragment(id="m", text="Позвони +7 900 000-00-00"),
            ),
            expires_at=EXPIRES,
            incident=DlpIncident(False),
            asynchronous=True,
        )
    )
    process_request(fake_redis, dlp, settings, REQUEST_ID)  # type: ignore[arg-type]
    record = storage.get_request(fake_redis, REQUEST_ID)
    assert record is not None
    assert record["status"] == "pending"
    assert record["stage"] == "ready_for_model"
    assert record["text"] == "Позвони +7 900 000-00-00"
    assert len(record["masked_messages"]) == 3


def test_block_finishes_with_dlp_policy(fake_redis: FakeRedis, settings: Settings) -> None:
    seed_record(fake_redis, settings)
    dlp = FakeDlp(
        result=DlpResult(
            request_id=REQUEST_ID,
            verdict="block",
            fragments=(),
            expires_at=EXPIRES,
        )
    )
    process_request(fake_redis, dlp, settings, REQUEST_ID)  # type: ignore[arg-type]
    record = storage.get_request(fake_redis, REQUEST_ID)
    assert record is not None
    assert record["status"] == "blocked"
    assert record["reason_code"] == "DLP_POLICY"
    assert record["stage"] is None
    assert record["text"] == ""
    assert "result_expires_at" in record


def test_dlp_timeout_finishes_failed_and_clears_text(
    fake_redis: FakeRedis, settings: Settings
) -> None:
    seed_record(fake_redis, settings)
    dlp = FakeDlp(error=DlpClientError("DLP_TIMEOUT", "DLP check deadline exceeded"))
    process_request(fake_redis, dlp, settings, REQUEST_ID)  # type: ignore[arg-type]
    record = storage.get_request(fake_redis, REQUEST_ID)
    assert record is not None
    assert record["status"] == "failed"
    assert record["error"] == {
        "code": "DLP_TIMEOUT",
        "message": "Request could not be processed",
    }
    assert record["stage"] is None
    assert record["text"] == ""
    assert record["context"] == []
    assert record["attachments"] == []


def test_queue_wait_over_timeout_finishes_failed_timeout(
    fake_redis: FakeRedis,
    settings: Settings,
) -> None:
    config = settings.model_copy(update={"operation_deadline_s": 1000.0})
    seed_record(fake_redis, config, age_seconds=31)
    dlp = FakeDlp(error=DlpClientError("DLP_TIMEOUT", "DLP must not be called"))
    process_request(fake_redis, dlp, config, REQUEST_ID)  # type: ignore[arg-type]
    record = storage.get_request(fake_redis, REQUEST_ID)
    assert record is not None
    assert record["status"] == "failed"
    assert record["error"] == {
        "code": "TIMEOUT",
        "message": "Request could not be processed",
    }
    assert record["stage"] is None
    assert record["text"] == ""
    assert dlp.calls == 0


def test_operation_deadline_over_timeout_finishes_failed_timeout(
    fake_redis: FakeRedis,
    settings: Settings,
) -> None:
    config = settings.model_copy(update={"queue_wait_timeout_s": 1000.0})
    seed_record(fake_redis, config, age_seconds=181)
    dlp = FakeDlp(error=DlpClientError("DLP_TIMEOUT", "DLP must not be called"))
    process_request(fake_redis, dlp, config, REQUEST_ID)  # type: ignore[arg-type]
    record = storage.get_request(fake_redis, REQUEST_ID)
    assert record is not None
    assert record["status"] == "failed"
    assert record["error"] == {
        "code": "TIMEOUT",
        "message": "Request could not be processed",
    }
    assert record["stage"] is None
    assert record["text"] == ""
    assert dlp.calls == 0


def test_operation_timeout_after_dlp_finishes_failed_timeout(
    fake_redis: FakeRedis,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = settings.model_copy(update={"queue_wait_timeout_s": 1000.0})
    seed_record(fake_redis, config, age_seconds=179)
    dlp = FakeDlp(
        result=DlpResult(
            request_id=REQUEST_ID,
            verdict="allow",
            fragments=(DlpFragment(id="m", text="Позвони +7 900 000-00-00"),),
            expires_at=EXPIRES,
        )
    )
    start = real_time()
    # Первый вызов time.time() в тесте делает FakeRedis при чтении записи.
    clock = iter([start, start, start + 2])
    monkeypatch.setattr(
        "app.worker.pipeline.time.time",
        lambda: next(clock, start + 3),
    )
    process_request(fake_redis, dlp, config, REQUEST_ID)  # type: ignore[arg-type]
    record = storage.get_request(fake_redis, REQUEST_ID)
    assert record is not None
    assert record["status"] == "failed"
    assert record["error"] == {
        "code": "TIMEOUT",
        "message": "Request could not be processed",
    }
    assert record["stage"] is None
    assert record["stage"] != "ready_for_model"
    assert record["text"] == ""
    assert dlp.calls == 1


@pytest.mark.parametrize(
    "code",
    ["DLP_UNAVAILABLE", "DLP_INVALID_RESPONSE", "DLP_TIMEOUT", "DLP_EXPIRED"],
)
def test_dlp_failure_matrix_never_reaches_ready_for_model(
    fake_redis: FakeRedis,
    settings: Settings,
    code: str,
) -> None:
    seed_record(fake_redis, settings)
    dlp = FakeDlp(error=DlpClientError(code, "synthetic DLP failure"))
    process_request(fake_redis, dlp, settings, REQUEST_ID)  # type: ignore[arg-type]
    record = storage.get_request(fake_redis, REQUEST_ID)
    assert record is not None
    assert record["status"] == "failed"
    assert record["error"] == {
        "code": code,
        "message": "Request could not be processed",
    }
    assert record["stage"] is None
    assert record["stage"] != "ready_for_model"
    assert dlp.calls == 1


def test_ready_for_model_is_not_processed_twice(fake_redis: FakeRedis, settings: Settings) -> None:
    record = seed_record(fake_redis, settings)
    record["stage"] = "ready_for_model"
    storage.save_request(fake_redis, record, 600)
    dlp = FakeDlp(error=DlpClientError("DLP_TIMEOUT", "should not be called"))
    process_request(fake_redis, dlp, settings, REQUEST_ID)  # type: ignore[arg-type]
    assert dlp.calls == 0
