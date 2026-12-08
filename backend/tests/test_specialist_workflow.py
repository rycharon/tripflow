"""Focused checks for specialist delegation and durable lodging selection."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from fastapi.testclient import TestClient

from backend.app.main import Settings, create_app
from backend.tests import test_sessions as session_cases
from backend.tests.test_sessions import CLOSURE, PLAN


class SpecialistWorkflowTests(unittest.TestCase):
    def test_lodging_selection_survives_restart_and_rejects_invalid_or_consumed_candidates(self):
        for city in ("南京", "苏州"):
            with self.subTest(city=city), TemporaryDirectory() as directory:
                settings = Settings(db_path=str(Path(directory) / "checkpoints.sqlite3"))
                with TestClient(create_app(settings)) as client:
                    message = client.get("/api/demo").json()["lodging_examples"][city]
                    pending = client.post("/api/trips", json={"message": message}).json()
                    self.assertEqual(pending["workflow_version"], "2")
                    self.assertEqual(pending["run"]["status"], "awaiting_selection")
                    self.assertIsNone(pending["trip"])
                    self.assertEqual([task["role"] for task in pending["run"]["tasks"]], ["attractions", "lodging"])
                    selection = pending["run"]["pending"]
                    candidate = selection["candidates"][0]
                    self.assertEqual(set(candidate["missing_fields"]), {"price", "availability"})
                    path = f"/api/trips/{pending['thread_id']}"
                    body = session_cases.SessionTests.reply_body(pending, "select", candidate_id="invented-id")
                    self.assertEqual(client.post(path + "/resume", json=body).status_code, 422)
                    self.assertEqual(client.get(path + "/state").json()["run"]["pending"], selection)
                with TestClient(create_app(settings)) as client:
                    self.assertEqual(client.get(path + "/state").json()["run"]["pending"], selection)
                    body["response"]["candidate_id"] = candidate["poi_id"]
                    response = client.post(path + "/resume", json=body)
                    self.assertEqual(response.status_code, 200, response.text)
                    committed = response.json()
                    self.assertEqual(committed["run"]["status"], "completed")
                    self.assertEqual(committed["version"], 1)
                    self.assertEqual(committed["trip"]["intent"]["destination"], city)
                    self.assertEqual(committed["trip"]["intent"]["lodging"]["poi_id"], candidate["poi_id"])
                    self.assertEqual(len(committed["run"]["tasks"]), 2)
                    body["expected_version"] = 1
                    self.assertEqual(client.post(path + "/resume", json=body).status_code, 409)

    def test_closure_delegates_to_attraction_agent_and_commits_only_the_affected_day(self):
        with TestClient(create_app(Settings(db_path=":memory:"))) as client:
            original = client.post("/api/trips", json={"message": PLAN}).json()
            path = f"/api/trips/{original['thread_id']}"
            pending = client.post(path + "/replan", json={"expected_version": 1, "message": CLOSURE}).json()
            self.assertEqual(pending["run"]["status"], "awaiting_confirmation")
            self.assertEqual([(task["role"], task["purpose"]) for task in pending["run"]["tasks"]], [("attractions", "replan")])
            self.assertTrue(any(step["kind"] == "delegate" for step in pending["run"]["trace"]))
            self.assertTrue(any(step["agent"] == "attractions" and step["tool_name"] == "search_nearby" for step in pending["run"]["trace"]))
            result = client.post(path + "/resume", json=session_cases.SessionTests.reply_body(pending, "approve")).json()
            self.assertEqual(result["version"], 2)
            for index in (0, 2):
                self.assertEqual(result["trip"]["days"][index], original["trip"]["days"][index])

    def test_global_budget_ends_before_a_specialist_can_be_started(self):
        with TestClient(create_app(Settings(db_path=":memory:", agent_step_limit=1))) as client:
            result = client.post("/api/trips", json={"message": PLAN}).json()
            self.assertEqual(result["run"]["status"], "no_feasible_plan")
            self.assertEqual(result["run"]["issues"][0]["code"], "agent_step_limit")
            self.assertEqual(result["run"]["tasks"], [])
