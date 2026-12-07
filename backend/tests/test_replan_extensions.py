import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi.testclient import TestClient

from backend.app.intent import ScriptedExtractor
from backend.app.main import Settings, create_app
from backend.app.replan_model import ScriptedReplanner
from backend.app.state import TripDraft
from backend.app.tools.fixture import load_city_fixture

from backend.tests.test_sessions import MUSEUM, PLAN


class ReplanExtensionTests(unittest.TestCase):
    def plan(self, client):
        reply = client.post("/api/trips", json={"message": PLAN})
        self.assertEqual(reply.status_code, 201, reply.text)
        initial = reply.json()
        self.assertEqual(initial["run"]["status"], "completed")
        return f"/api/trips/{initial['thread_id']}", initial

    def replan(self, client, path, message, version=1):
        reply = client.post(path + "/replan", json={"message": message, "expected_version": version})
        self.assertEqual(reply.status_code, 200, reply.text)
        return reply.json()

    def test_cross_day_confirmation_survives_restart_and_locks_other_date(self):
        with TemporaryDirectory() as directory:
            settings = Settings(db_path=str(Path(directory) / "trip.sqlite3"))
            with TestClient(create_app(settings)) as client:
                path, initial = self.plan(client)
                paused = self.replan(client, path, "把第3天的美龄宫移到第1天")
                self.assertEqual(paused["trip"], initial["trip"])
                self.assertEqual(paused["version"], 1)
                run = paused["run"]
                self.assertEqual(run["status"], "awaiting_confirmation")
                disruption = run["disruption"]
                self.assertEqual((disruption["affected_day"], disruption["destination_day"]), (3, 1))
                proposed = run["proposal"]
                self.assertEqual(proposed["removed_must_visit_ids"], [])
                self.assertEqual(len(proposed["additional_days"]), 1)
            with TestClient(create_app(settings)) as client:
                self.assertEqual(client.get(path + "/state").json(), paused)
                resume = {"expected_version": 1, "run_id": run["run_id"],
                          "request_id": run["pending"]["request_id"], "response": {"action": "approve"}}
                final_reply = client.post(path + "/resume", json=resume)
                self.assertEqual(final_reply.status_code, 200, final_reply.text)
                final = final_reply.json()
                self.assertEqual(final["version"], 2)
                self.assertEqual(final["run"]["status"], "completed")
                self.assertEqual(final["trip"]["days"][0], proposed["additional_days"][0]["after_day"])
                self.assertEqual(final["trip"]["days"][1], initial["trip"]["days"][1])
                self.assertEqual(final["trip"]["days"][2], proposed["after_day"])
                self.assertEqual(final["trip"]["intent"]["must_visit_poi_ids"], [MUSEUM])
                target = disruption["target_poi_id"]
                self.assertIn(target, {stop["poi_id"] for stop in final["trip"]["days"][0]["stops"]})
                self.assertNotIn(target, {stop["poi_id"] for stop in final["trip"]["days"][2]["stops"]})
                self.assertEqual(client.post(path + "/resume", json={**resume, "expected_version": 2}).status_code, 409)

    def test_move_to_closed_date_keeps_trip(self):
        with TestClient(create_app(Settings(db_path=":memory:"))) as client:
            path, initial = self.plan(client)
            result = self.replan(client, path, "把第2天的南京博物院移到第1天")
            self.assertEqual(result["run"]["status"], "no_feasible_plan")
            self.assertEqual(result["run"]["issues"][0]["code"], "move_poi_unavailable")
            self.assertEqual(result["trip"], initial["trip"])

    def test_delay_moves_day_start_and_preserves_other_dates(self):
        with TestClient(create_app(Settings(db_path=":memory:"))) as client:
            path, initial = self.plan(client)
            result = self.replan(client, path, "第2天出发延误90分钟")
            self.assertEqual(result["run"]["status"], "completed")
            self.assertEqual(result["version"], 2)
            self.assertEqual(result["run"]["requested_constraints"]["start_at"], "10:30")
            days = result["trip"]["days"]
            self.assertEqual(days[1]["constraints"]["start_at"], "10:30")
            self.assertTrue(all(stop["arrival_time"] >= "10:30" for stop in days[1]["stops"]))
            self.assertEqual(days[0], initial["trip"]["days"][0])
            self.assertEqual(days[2], initial["trip"]["days"][2])

    def test_suzhou_closure_preserves_the_saved_transport_mode(self):
        sample = load_city_fixture("苏州")
        for mode in ("driving", "walking", "transit"):
            with self.subTest(mode=mode):
                draft = TripDraft(destination="苏州", start_date=sample["start_date"], days=sample["days"],
                                  lodging=sample["lodging"]["name"], must_visit_names=["苏州博物馆"],
                                  pace="relaxed", transport_mode=mode)
                settings = Settings(db_path=":memory:")
                with TestClient(create_app(settings, initial_model=ScriptedExtractor([draft]))) as client:
                    initial = client.post("/api/trips", json={"message": "安排苏州三日游"}).json()
                    self.assertEqual(initial["run"]["status"], "completed")
                    path = f"/api/trips/{initial['thread_id']}"
                    paused = self.replan(client, path, "第2天苏州博物馆临时闭馆，找个室内场馆")
                    run = paused["run"]
                    self.assertEqual(run["status"], "awaiting_confirmation")
                    self.assertEqual(run["disruption"]["target_poi_id"], sample["must_visit_poi_id"])
                    approved = client.post(path + "/resume", json={
                        "run_id": run["run_id"], "request_id": run["pending"]["request_id"],
                        "expected_version": 1, "response": {"action": "approve"},
                    }).json()
                    self.assertEqual(approved["run"]["status"], "completed")
                    self.assertEqual(approved["trip"]["intent"]["transport_mode"], mode)
                    self.assertEqual(approved["trip"]["days"][0], initial["trip"]["days"][0])
                    self.assertEqual(approved["trip"]["days"][2], initial["trip"]["days"][2])

    def test_obvious_delay_conflict_ends_before_model_decision(self):
        class NoDecision(ScriptedReplanner):
            async def decide(self, context):
                raise AssertionError("Impossible schedules should stop before model decisions")

        with TestClient(create_app(Settings(db_path=":memory:"), replan_model=NoDecision())) as client:
            path, initial = self.plan(client)
            result = self.replan(client, path, "第2天延误，最早18:30出发")
            self.assertEqual(result["run"]["status"], "no_feasible_plan")
            self.assertEqual(result["run"]["issues"][0]["code"], "departure_after_deadline")
            self.assertEqual(result["trip"], initial["trip"])
