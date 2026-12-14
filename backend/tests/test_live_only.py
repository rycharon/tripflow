"""Live-only configuration, provider failure behavior and checkpoint isolation."""

from contextlib import asynccontextmanager
from dataclasses import fields, replace
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from backend.app.core.config import Settings
from backend.app.main import create_app as create_live_app
from backend.app.agents.planner.agent import PlannerAgent
from backend.app.integrations.amap import MapToolError
from backend.app.integrations.maps import maps_for
from backend.app.tools.local import fetch_weather_forecast
from backend.tests.pg_test import clean_test_db, test_settings
from backend.tests.support.clients import FakeModelClient
from backend.tests.support.runtime import create_app as create_test_app
from backend.tests.test_sessions import PLAN


class LiveConfigurationTests(unittest.TestCase):
    def test_obsolete_mode_flags_cannot_enable_an_offline_runtime(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {}, clear=True):
            path = Path(folder) / "settings.env"
            path.write_text("TRIPFLOW_DATA_MODE=fixture\nTRIPFLOW_MODEL_MODE=scripted\n", encoding="utf-8")
            settings = Settings.from_env(path)
        self.assertFalse({"data_mode", "model_mode"} & {field.name for field in fields(Settings)})
        with self.assertRaisesRegex(ValueError, "AMAP_API_KEY"):
            settings.validate()
        with self.assertRaisesRegex(ValueError, "LLM_BASE_URL"):
            replace(settings, amap_key="map-key").validate()

    def test_default_app_fails_before_starting_without_live_credentials(self):
        with self.assertRaisesRegex(ValueError, "AMAP_API_KEY"):
            with TestClient(create_live_app(Settings())):
                self.fail("The application must not start an offline fallback")

    def test_planner_requires_an_explicit_model_client(self):
        with self.assertRaisesRegex(ValueError, "live model client"):
            PlannerAgent(None)

    def test_production_does_not_import_test_doubles(self):
        for root in (Path("backend/app"), Path("backend/scripts"), Path("backend/eval")):
            for path in root.rglob("*.py"):
                text = path.read_text(encoding="utf-8")
                self.assertNotIn("backend.tests", text, str(path))
                self.assertNotIn("integrations.fixture", text, str(path))


class LiveProviderFailureTests(unittest.IsolatedAsyncioTestCase):
    async def test_amap_connection_failure_is_not_replaced_with_recorded_routes(self):
        @asynccontextmanager
        async def broken(*args, **kwargs):
            raise RuntimeError("upstream unavailable")
            yield

        with patch("backend.app.integrations.maps.connect_amap", broken):
            with self.assertRaises(MapToolError) as raised:
                async with maps_for(test_settings())():
                    self.fail("Map connection unexpectedly succeeded")
        self.assertEqual(raised.exception.code, "upstream_unavailable")

    async def test_weather_failure_contains_no_synthetic_forecast(self):
        with patch("backend.app.tools.local.amap_forecast", new=AsyncMock(side_effect=RuntimeError("failed"))):
            result = await fetch_weather_forecast("南京", ["2027-01-16"], settings=test_settings())
        self.assertEqual(result["error"], "WEATHER_UNAVAILABLE")
        self.assertNotIn("days", result)


class LiveRuntimeContractTests(unittest.TestCase):
    def test_examples_are_current_input_templates_and_health_has_no_mode_switch(self):
        settings = clean_test_db()
        with TestClient(create_live_app(settings, model_client=FakeModelClient())) as client:
            health = client.get("/api/health").json()
            examples = client.get("/api/examples").json()
            self.assertEqual(client.get("/api/demo").status_code, 404)
        self.assertEqual(health["map_provider"], "amap")
        self.assertNotIn("data_mode", health)
        self.assertNotIn("model_mode", health)
        start = datetime.now(timezone(timedelta(hours=8))).date() + timedelta(days=7)
        self.assertIn(f"{start.year}年{start.month}月{start.day}日", examples["example_message"])
        self.assertNotIn("演示酒店", examples["example_message"])

    def test_previous_checkpoints_cannot_replay_recorded_data_into_live_sessions(self):
        with TestClient(create_test_app(clean_test_db())) as client:
            initial = client.post("/api/trips", json={"message": PLAN}).json()
            self.assertEqual(initial["workflow_version"], "5")
            self.assertNotIn("data_mode", initial)
            self.assertNotIn("model_mode", initial)
            sessions = client.app.state.sessions
            client.portal.call(sessions.graph.aupdate_state, sessions.config(initial["thread_id"]), {"workflow_version": "3"})
            self.assertEqual(client.get(f"/api/trips/{initial['thread_id']}/state").status_code, 409)
