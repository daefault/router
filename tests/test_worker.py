from __future__ import annotations

import io
import json
import logging
import unittest

from app.application.processor import RequestProcessor
from app.core.config import RouterSettings
from app.core.safe_logging import ALLOWED_LOG_FIELDS, SafeJsonFormatter
from app.domain.models import (
    Capability,
    DlpCheckResult,
    DlpFragment,
    DlpIncident,
    ModelPreference,
    RouterJob,
)
from app.domain.security_gate import evaluate_dlp_result
from app.infrastructure.dlp_stub import StubDlpClient
from app.infrastructure.memory_store import InMemoryJobStore, InMemoryQueue
from app.infrastructure.mock_provider import MockProviderAdapter
from app.workers.request_worker import RequestWorker


class TestWorkerSprint2(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.log_stream = io.StringIO()
        self.logger = logging.getLogger(f"test.worker.{self.id()}")
        self.logger.handlers.clear()
        self.logger.propagate = False
        self.logger.setLevel(logging.INFO)
        handler = logging.StreamHandler(self.log_stream)
        handler.setFormatter(SafeJsonFormatter())
        self.logger.addHandler(handler)

        self.settings = RouterSettings()
        self.dlp = StubDlpClient()
        self.mock = MockProviderAdapter(logger=self.logger)
        self.store = InMemoryJobStore()
        self.queue = InMemoryQueue()
        self.processor = RequestProcessor(
            settings=self.settings,
            dlp_client=self.dlp,
            provider_adapter=self.mock,
            job_store=self.store,
            logger=self.logger,
        )
        await self.processor.refresh_catalog()
        self.worker = RequestWorker(queue=self.queue, processor=self.processor)

    async def asyncTearDown(self) -> None:
        await self.mock.aclose()

    def _job(
        self,
        request_id: str,
        text: str = "Привет",
        *,
        mode: str = "auto",
        model_id: str | None = None,
        allowed: tuple[str, ...] = ("demo-model", "backup-model"),
    ) -> RouterJob:
        return RouterJob(
            request_id=request_id,
            chat_id="chat-1",
            actor_id="user-1",
            text=text,
            model_preference=ModelPreference(mode=mode, model_id=model_id),  # type: ignore[arg-type]
            allowed_model_ids=allowed,
        )

    async def test_mask_reaches_model_without_raw_pii_and_repeat_skips_second_call(self) -> None:
        phone = "+7 912 345-67-89"
        email = "secret@example.invalid"
        job = self._job("req-mask", text=f"Пиши {email}, звони {phone}")

        res = await self.worker.execute_direct(job)
        self.assertEqual(res.status, "done")
        self.assertEqual(res.model_id, "demo-model")
        self.assertEqual(self.mock.total_calls, 1)

        sent_text = self.mock.last_requests[0].messages[0].content
        self.assertIn("<EMAIL_1>", sent_text)
        self.assertIn("<PHONE_1>", sent_text)
        self.assertNotIn(phone, sent_text)
        self.assertNotIn(email, sent_text)

        # Redelivery of finished job must not call DLP or model again
        checks_before = self.dlp.total_checks
        again = await self.worker.execute_direct(job)
        self.assertEqual(again, res)
        self.assertEqual(self.mock.total_calls, 1)
        self.assertEqual(self.dlp.total_checks, checks_before)

        raw_logs = self.log_stream.getvalue()
        self.assertNotIn(phone, raw_logs)
        self.assertNotIn(email, raw_logs)
        for line in raw_logs.strip().splitlines():
            self.assertTrue(set(json.loads(line)).issubset(ALLOWED_LOG_FIELDS))

    async def test_sprint2_refuses_other_models_and_checks_capabilities(self) -> None:
        # Other model in required -> MODEL_UNAVAILABLE, 0 calls
        r_other = await self.worker.execute_direct(
            self._job("req-other", mode="required", model_id="backup-model")
        )
        self.assertEqual((r_other.status, r_other.error_code), ("failed", "MODEL_UNAVAILABLE"))

        # Forbidden model in required -> MODEL_FORBIDDEN
        r_forb = await self.worker.execute_direct(
            self._job("req-forb", mode="required", model_id="demo-model", allowed=("backup-model",))
        )
        self.assertEqual((r_forb.status, r_forb.error_code), ("failed", "MODEL_FORBIDDEN"))

        # auto when default_model_id is not allowed -> MODEL_UNAVAILABLE
        r_auto = await self.worker.execute_direct(self._job("req-auto-no", allowed=("backup-model",)))
        self.assertEqual((r_auto.status, r_auto.error_code), ("failed", "MODEL_UNAVAILABLE"))
        self.assertEqual(self.mock.total_calls, 0)

        # Model without system role -> UNSUPPORTED_CAPABILITY, 0 calls
        no_sys = Capability("mock", "demo-model", frozenset(), 4096, 512, True, True, supports_system_role=False)
        limited_mock = MockProviderAdapter(catalog=(no_sys,), logger=self.logger)
        proc = RequestProcessor(
            settings=self.settings,
            dlp_client=self.dlp,
            provider_adapter=limited_mock,
            job_store=InMemoryJobStore(),
            logger=self.logger,
        )
        await proc.refresh_catalog()
        r_cap = await proc.process(self._job("req-nosys", mode="required", model_id="demo-model"))
        self.assertEqual((r_cap.status, r_cap.error_code), ("failed", "UNSUPPORTED_CAPABILITY"))
        self.assertEqual(limited_mock.total_calls, 0)
        await limited_mock.aclose()

    async def test_model_without_max_output_tokens_support_is_rejected(self) -> None:
        cap = Capability("mock", "demo-model", frozenset(), 4096, 512, True, True)
        adapter = MockProviderAdapter(catalog=(cap,), logger=self.logger)
        proc = RequestProcessor(
            settings=self.settings,
            dlp_client=self.dlp,
            provider_adapter=adapter,
            job_store=InMemoryJobStore(),
            logger=self.logger,
        )
        await proc.refresh_catalog()
        res = await proc.process(self._job("req-no-params", mode="required", model_id="demo-model"))
        self.assertEqual((res.status, res.error_code), ("failed", "UNSUPPORTED_CAPABILITY"))
        self.assertEqual(adapter.total_calls, 0)
        await adapter.aclose()

    async def test_dlp_block_and_errors_never_call_model(self) -> None:
        cases = [
            ("r-blk", "block", "blocked", "DLP_POLICY", None),
            ("r-unavail", "unavailable", "failed", None, "DLP_UNAVAILABLE"),
            ("r-to", "timeout", "failed", None, "DLP_TIMEOUT"),
            ("r-exp", "expired", "failed", None, "DLP_EXPIRED"),
            ("r-inv", "invalid_response", "failed", None, "DLP_INVALID_RESPONSE"),
        ]
        for rid, mode, status, reason, err in cases:
            self.dlp.set_request_mode(rid, mode)  # type: ignore[arg-type]
            res = await self.worker.execute_direct(self._job(rid))
            self.assertEqual((res.status, res.reason_code, res.error_code), (status, reason, err))
        self.assertEqual(self.mock.total_calls, 0)

    def test_security_gate_rejects_malformed_dlp_verdicts(self) -> None:
        orig = (DlpFragment("m", "hello"),)
        self.assertEqual(
            evaluate_dlp_result(
                request_id="r1",
                original_fragments=orig,
                dlp_result=DlpCheckResult("r1", "done", "allow", (DlpFragment("m", "altered"),), DlpIncident(False)),
            ).code,
            "DLP_INVALID_RESPONSE",
        )
        self.assertEqual(
            evaluate_dlp_result(
                request_id="r2",
                original_fragments=orig,
                dlp_result=DlpCheckResult("r2", "done", "mask", (DlpFragment("m", "<M>"),), DlpIncident(True, {})),
            ).code,
            "DLP_INVALID_RESPONSE",
        )
        self.assertEqual(
            evaluate_dlp_result(
                request_id="r3",
                original_fragments=orig,
                dlp_result=DlpCheckResult("r3", "done", "block", orig, DlpIncident(True, {"api_key": 1})),
            ).code,
            "DLP_INVALID_RESPONSE",
        )

    async def test_k3_response_and_error_mapping(self) -> None:
        self.mock.set_request_scenario("r-unk-fin", "unknown_finish")
        self.assertEqual((await self.worker.execute_direct(self._job("r-unk-fin"))).status, "done")

        for rid, scenario, expected_code in (
            ("r-cf", "content_filter", "PROVIDER_ERROR"),
            ("r-empty", "empty_text", "PROVIDER_ERROR"),
            ("r-wrong", "wrong_model_binding", "PROVIDER_ERROR"),
            ("r-rl", "rate_limited", "MODEL_UNAVAILABLE"),
            ("r-inv", "invalid_model", "MODEL_UNAVAILABLE"),
            ("r-to", "timeout_unknown", "UNKNOWN_OUTCOME"),
        ):
            self.mock.set_request_scenario(rid, scenario)  # type: ignore[arg-type]
            res = await self.worker.execute_direct(self._job(rid))
            self.assertEqual((res.status, res.error_code), ("failed", expected_code))
