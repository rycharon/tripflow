import json
import unittest
from uuid import uuid4

from fastapi.testclient import TestClient
from backend.tests.support.runtime import create_app
from backend.tests.pg_test import clean_test_db


class ProductProtocolTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(create_app(clean_test_db()))
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def run_agent(self, operation, thread="browser", message=None):
        response = self.client.post("/api/agui", json={
            "threadId": thread, "runId": uuid4().hex,
            "messages": [{"role": "user", "content": message}] if message else [],
            "forwardedProps": operation,
        })
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/event-stream", response.headers["content-type"])
        events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
        self.assertEqual(events[0]["type"], "RUN_STARTED")
        return events

    def snapshot(self, events):
        self.assertEqual(events[-1]["type"], "RUN_FINISHED")
        return next(item["snapshot"] for item in events if item["type"] == "STATE_SNAPSHOT")

    def test_agui_and_http_share_persistent_versions_and_pending_request(self):
        initial = self.snapshot(self.run_agent({"action": "create"},
                                message=self.client.get("/api/examples").json()["example_message"]))
        self.assertEqual(initial["version"], 1)
        thread = initial["thread_id"]
        changed = self.snapshot(self.run_agent({"action": "replan", "expected_version": 1},
                                              thread, "第2天南京博物院闭馆了，请找室内替代"))
        self.assertEqual(changed["run"]["status"], "awaiting_confirmation")
        self.assertEqual(self.client.get(f"/api/trips/{thread}/state").json(), changed)
        accepted = self.snapshot(self.run_agent({
            "action": "resume", "expected_version": 1, "run_id": changed["run"]["run_id"],
            "request_id": changed["run"]["pending"]["request_id"], "response": {"action": "approve"},
        }, thread))
        self.assertEqual(accepted["version"], 2)
        self.assertEqual(accepted["trip"]["days"][0], initial["trip"]["days"][0])
        self.assertEqual(accepted["trip"]["days"][2], initial["trip"]["days"][2])
        duplicate = self.run_agent({
            "action": "resume", "expected_version": 2, "run_id": changed["run"]["run_id"],
            "request_id": changed["run"]["pending"]["request_id"], "response": {"action": "approve"},
        }, thread)
        self.assertEqual(duplicate[-1]["type"], "RUN_ERROR")
        self.assertEqual(self.client.get(f"/api/trips/{thread}/state").json()["version"], 2)

    def test_missing_trip_and_malformed_operation_become_agui_errors(self):
        missing = self.run_agent({"action": "get"}, "unknown")
        self.assertEqual(missing[-1]["code"], "THREAD_NOT_FOUND")
        invalid = self.run_agent({"action": "replan", "expected_version": 1}, message=None)
        self.assertEqual(invalid[-1]["code"], "VALIDATION_ERROR")

    def test_default_suzhou_sample_is_a_complete_transit_plan(self):
        example = self.client.get("/api/examples").json()["examples"]["苏州"]
        result = self.client.post("/api/trips", json={"message": example}).json()
        self.assertEqual(result["run"]["status"], "completed")
        self.assertEqual(result["trip"]["intent"]["destination"], "苏州")
        self.assertEqual(result["trip"]["intent"]["transport_mode"], "transit")
