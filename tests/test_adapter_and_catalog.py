from __future__ import annotations

import io
import json
import logging
import unittest

from fastapi.testclient import TestClient

from app.core.config import RouterSettings
from app.core.safe_logging import ALLOWED_LOG_FIELDS, SafeJsonFormatter, log_safe_event
from app.domain.models import Capability, CheckedRequest, Message, ProviderAdapter, ProviderError
from app.infrastructure.adapter_factory import load_models_catalog
from app.infrastructure.mock_provider import MockProviderAdapter
from app.main import build_router_container, create_app


def create_second_adapter(
    *,
    settings: RouterSettings,
    catalog: tuple[Capability, ...],
    logger: logging.Logger | None = None,
) -> ProviderAdapter:
    del settings
    return MockProviderAdapter(catalog=catalog, logger=logger)


class TestAdapterAndCatalog(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.log_stream = io.StringIO()
        self.logger = logging.getLogger(f"test.adapter.{self.id()}")
        self.logger.handlers.clear()
        self.logger.propagate = False
        self.logger.setLevel(logging.INFO)
        handler = logging.StreamHandler(self.log_stream)
        handler.setFormatter(SafeJsonFormatter())
        self.logger.addHandler(handler)
        self.adapter = MockProviderAdapter(logger=self.logger)

    async def asyncTearDown(self) -> None:
        await self.adapter.aclose()

    async def test_protocol_catalog_and_unavailable_model(self) -> None:
        self.assertIsInstance(self.adapter, ProviderAdapter)
        by_id = {c.model_id: c for c in await self.adapter.capabilities()}
        self.assertTrue(by_id["demo-model"].available)
        self.assertFalse(by_id["offline-model"].available)

    async def test_complete_counts_calls_records_request_and_keeps_logs_safe(self) -> None:
        canary = "CHECKED-CANARY-9911"
        req = CheckedRequest(
            request_id="req-1",
            model_id="demo-model",
            messages=(Message("system", "Rule"), Message("user", f"{canary} <PHONE_1>")),
            max_output_tokens=256,
        )
        comp = await self.adapter.complete(req)
        self.assertEqual(comp.model_id, "demo-model")
        self.assertEqual(comp.finish_reason, "stop")
        self.assertIn("<PHONE_1>", comp.text)
        self.assertEqual(self.adapter.total_calls, 1)
        self.assertEqual(self.adapter.last_requests[0], req)

        logs = self.log_stream.getvalue()
        self.assertNotIn(canary, logs)
        self.assertNotIn("<PHONE_1>", logs)
        parsed = json.loads(logs.strip().splitlines()[-1])
        self.assertTrue(set(parsed).issubset(ALLOWED_LOG_FIELDS))

    async def test_validation_limits_and_system_role_support(self) -> None:
        with self.assertRaises(ProviderError) as ctx_unknown:
            await self.adapter.complete(CheckedRequest("r1", "no-model", (Message("user", "hi"),)))
        self.assertEqual((ctx_unknown.exception.code, ctx_unknown.exception.outcome), ("INVALID_MODEL", "not_sent"))

        with self.assertRaises(ProviderError) as ctx_off:
            await self.adapter.complete(CheckedRequest("r2", "offline-model", (Message("user", "hi"),)))
        self.assertEqual((ctx_off.exception.code, ctx_off.exception.outcome), ("MODEL_UNAVAILABLE", "not_sent"))

        with self.assertRaises(ProviderError) as ctx_temp:
            await self.adapter.complete(
                CheckedRequest("r3", "code-model", (Message("user", "hi"),), temperature=0.5)
            )
        self.assertEqual(ctx_temp.exception.code, "UNSUPPORTED_CAPABILITY")

        with self.assertRaises(ProviderError) as ctx_role:
            await self.adapter.complete(
                CheckedRequest("r4", "demo-model", (Message("tool", "x"),))  # type: ignore[arg-type]
            )
        self.assertEqual(ctx_role.exception.code, "PROVIDER_ERROR")

        no_sys = Capability("mock", "no-sys", frozenset(), 4096, 512, True, True, supports_system_role=False)
        limited = MockProviderAdapter(catalog=(no_sys,), logger=self.logger)
        with self.assertRaises(ProviderError) as ctx_sys:
            await limited.complete(CheckedRequest("r5", "no-sys", (Message("system", "p"), Message("user", "hi"))))
        self.assertEqual(ctx_sys.exception.code, "UNSUPPORTED_CAPABILITY")
        await limited.aclose()

    async def test_fault_scenarios_and_aclose(self) -> None:
        self.adapter.set_request_scenario("r-null", "null_usage")
        res = await self.adapter.complete(CheckedRequest("r-null", "demo-model", (Message("user", "hi"),)))
        self.assertEqual((res.usage.input_tokens, res.usage.output_tokens), (None, None))

        self.adapter.set_request_scenario("r-to", "timeout_unknown")
        with self.assertRaises(ProviderError) as ctx_to:
            await self.adapter.complete(CheckedRequest("r-to", "demo-model", (Message("user", "hi"),)))
        self.assertEqual((ctx_to.exception.code, ctx_to.exception.outcome), ("PROVIDER_TIMEOUT", "unknown"))

        await self.adapter.aclose()
        with self.assertRaises(ProviderError) as ctx_closed:
            await self.adapter.complete(CheckedRequest("r-closed", "demo-model", (Message("user", "hi"),)))
        self.assertEqual(ctx_closed.exception.outcome, "not_sent")

    def test_second_adapter_connects_via_settings_only(self) -> None:
        models_json = json.dumps(
            [
                {"provider_id": "second", "model_id": "m-on", "available": True, "context_window": 4096, "max_output_tokens": 512},
                {"provider_id": "second", "model_id": "m-off", "available": False, "context_window": 4096, "max_output_tokens": 512},
            ]
        )
        settings = RouterSettings(
            k1_service_token="TOK",
            provider_id="second",
            provider_adapter=f"{__name__}:create_second_adapter",
            models_config=models_json,
            default_model_id="m-on",
        )
        app = create_app(container=build_router_container(settings=settings), run_background_worker=False)
        with TestClient(app) as client:
            resp = client.get("/v1/models", headers={"Authorization": "Bearer TOK", "X-Actor-Id": "u1"})
            self.assertEqual(resp.status_code, 200)
            by_id = {m["model_id"]: m for m in resp.json()["models"]}
            self.assertEqual(set(by_id), {"m-on", "m-off"})
            self.assertTrue(by_id["m-on"]["available"])
            self.assertFalse(by_id["m-off"]["available"])

    def test_invalid_models_config_and_safe_logger_guard(self) -> None:
        with self.assertRaises(ValueError):
            load_models_catalog("{bad json")
        with self.assertRaises(ValueError):
            load_models_catalog(json.dumps([{"model_id": "m1"}]))
        with self.assertRaises(ValueError):
            load_models_catalog(json.dumps([{"model_id": "m1", "available": True}, {"model_id": "m1", "available": False}]))
        with self.assertRaises(ValueError):
            log_safe_event(self.logger, "bad", prompt="secret")
