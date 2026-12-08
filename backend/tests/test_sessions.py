import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend.app.intent import IntentExtractionError
from backend.app.main import Settings, create_app
from backend.app.replan_model import ScriptedReplanner
from backend.app.replanning import ReplanData
from backend.app.tools.amap import Coordinate, MapToolError, PoiDetails, PoiHit, TravelTime
from backend.app.tools.fixture import fixture_tools
from backend.app.workflow_state import ChangePatch, Decision


PLAN = "2027年1月16日到18日南京玩三天，住宿选演示数据里的新街口酒店，喜欢历史，南京博物院必去，节奏轻松，预算1200元"
CLOSURE = "第2天的南京博物院临时闭馆了，帮我找个顺路的室内景点"
MUSEUM = "B001907TGR"
SIX_DYNASTIES = "B0019135C5"


class SessionTests(unittest.TestCase):
    def make_plan(self, client):
        response = client.post("/api/trips", json={"message": PLAN})
        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertEqual(data["run"]["status"], "completed")
        self.assertEqual(data["version"], 1)
        return "/api/trips/" + data["thread_id"], data

    def start_replan(self, client, path, message=CLOSURE, version=1):
        response = client.post(path + "/replan", json={"message": message, "expected_version": version})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    @staticmethod
    def reply_body(snapshot, action, **extras):
        run = snapshot["run"]
        return {"run_id": run["run_id"], "request_id": run["pending"]["request_id"],
                "expected_version": snapshot["version"], "response": {"action": action, **extras}}

    def test_confirmation_survives_restart_and_only_replaces_target_day(self):
        with TemporaryDirectory() as directory:
            settings = Settings(db_path=str(Path(directory) / "trip.sqlite3"))
            with TestClient(create_app(settings)) as client:
                path, original = self.make_plan(client)
                paused = self.start_replan(client, path)
                self.assertEqual(paused["run"]["status"], "awaiting_confirmation")
                self.assertEqual(paused["trip"], original["trip"])
                self.assertEqual(paused["run"]["proposal"]["removed_must_visit_ids"], [MUSEUM])
                self.assertIn("search_nearby", [step["tool_name"] for step in paused["run"]["trace"]])
                self.assertIn(SIX_DYNASTIES, {stop["poi_id"] for stop in paused["run"]["proposal"]["after_day"]["stops"]})
                wrong = client.post(path + "/resume", json=self.reply_body(paused, "answer", text="好的"))
                self.assertEqual(wrong.status_code, 422)
            with TestClient(create_app(settings)) as client:
                self.assertEqual(client.get(path + "/state").json(), paused)
                body = self.reply_body(paused, "approve")
                approved = client.post(path + "/resume", json=body).json()
                self.assertEqual(approved["version"], 2)
                self.assertEqual(approved["run"]["status"], "completed")
                self.assertIsNone(approved["run"]["pending"])
                self.assertNotIn(MUSEUM, approved["trip"]["intent"]["must_visit_poi_ids"])
                self.assertNotIn(MUSEUM, {stop["poi_id"] for stop in approved["trip"]["days"][1]["stops"]})
                for index in (0, 2):
                    self.assertEqual(approved["trip"]["days"][index], original["trip"]["days"][index])
                body["expected_version"] = 2
                self.assertEqual(client.post(path + "/resume", json=body).status_code, 409)
                stale = client.post(path + "/replan", json={"message": CLOSURE, "expected_version": 1})
                self.assertEqual(stale.status_code, 409)
                second = self.start_replan(client, path, "第1天的瞻园临时闭馆", 2)
                self.assertEqual(second["run"]["status"], "completed")
                self.assertEqual(second["version"], 3)
                self.assertEqual(second["run"]["proposal"]["before_day"], approved["trip"]["days"][0])
                self.assertEqual(second["trip"]["days"][1:], approved["trip"]["days"][1:])

    def test_reject_keeps_old_trip_and_visible_disruption(self):
        with TestClient(create_app(Settings(db_path=":memory:"))) as client:
            path, original = self.make_plan(client)
            paused = self.start_replan(client, path)
            rejected = client.post(path + "/resume", json=self.reply_body(paused, "reject")).json()
            self.assertEqual(rejected["run"]["status"], "cancelled")
            self.assertEqual(rejected["run"]["disruption"]["target_poi_id"], MUSEUM)
            self.assertEqual(rejected["version"], 1)
            self.assertEqual(rejected["trip"], original["trip"])

    def test_rain_reuses_verified_candidate_and_cached_driving(self):
        with TestClient(create_app(Settings(db_path=":memory:"))) as client:
            path, original = self.make_plan(client)
            result = self.start_replan(client, path, "第2天下雨，换成室内")
            self.assertEqual(result["run"]["status"], "completed")
            self.assertNotIn("search_nearby", [step["tool_name"] for step in result["run"]["trace"]])
            commute = next(step for step in result["run"]["trace"] if step["tool_name"] == "get_travel_times")
            self.assertEqual(commute["status"], "reused")
            self.assertEqual(result["trip"]["days"][0], original["trip"]["days"][0])
            self.assertIn(MUSEUM, {stop["poi_id"] for stop in result["trip"]["days"][1]["stops"]})

    def test_return_time_clarification_preserves_scope_on_resume(self):
        with TestClient(create_app(Settings(db_path=":memory:"))) as client:
            path, original = self.make_plan(client)
            paused = self.start_replan(client, path, "第2天下雨，想早点回酒店")
            self.assertEqual(paused["run"]["status"], "needs_clarification")
            self.assertEqual(paused["run"]["issues"][0]["code"], "missing_return_time")
            self.assertEqual(paused["trip"], original["trip"])
            reply = client.post(path + "/resume", json=self.reply_body(paused, "answer", text="15:00前回来"))
            result = reply.json()
            self.assertEqual(result["run"]["status"], "completed")
            self.assertEqual(result["run"]["run_id"], paused["run"]["run_id"])
            self.assertEqual(result["trip"]["days"][1]["constraints"]["return_by"], "15:00")
            self.assertLessEqual(result["trip"]["days"][1]["return_time"], "15:00")

    def test_clarifications_have_new_ids_and_can_be_cancelled(self):
        with TestClient(create_app(Settings(db_path=":memory:"))) as client:
            path, original = self.make_plan(client)
            paused = self.start_replan(client, path, "下雨，想早点回酒店")
            still_pending = client.post(path + "/resume", json=self.reply_body(paused, "answer", text="第2天")).json()
            self.assertEqual(still_pending["run"]["issues"][0]["code"], "missing_return_time")
            self.assertNotEqual(still_pending["run"]["pending"]["request_id"], paused["run"]["pending"]["request_id"])
            result = client.post(path + "/resume", json=self.reply_body(still_pending, "cancel")).json()
            self.assertEqual(result["run"]["status"], "cancelled")
            self.assertEqual(result["trip"], original["trip"])

    def test_initial_clarification_merges_the_first_message(self):
        with TestClient(create_app(Settings(db_path=":memory:"))) as client:
            first = client.post("/api/trips", json={"message": "去南京，住新街口演示酒店，南京博物院必去"}).json()
            self.assertEqual(first["run"]["status"], "needs_clarification")
            self.assertEqual(first["version"], 0)
            path = "/api/trips/" + first["thread_id"]
            body = self.reply_body(first, "answer", text="2027年1月16日出发，玩三天")
            result = client.post(path + "/resume", json=body).json()
            self.assertEqual(result["run"]["status"], "completed")
            self.assertEqual(result["trip"]["intent"]["must_visit_poi_ids"], [MUSEUM])

    def test_invalid_requests_and_missing_threads(self):
        with TestClient(create_app(Settings(db_path=":memory:"))) as client:
            path, original = self.make_plan(client)
            self.assertEqual(client.get("/api/trips/no-thread/state").status_code, 404)
            for message in ("第99天下雨", "第1天的南京博物院临时闭馆了"):
                invalid = client.post(path + "/replan", json={"message": message, "expected_version": 1})
                self.assertEqual(invalid.status_code, 422)
                self.assertEqual(invalid.json()["error"]["code"], "VALIDATION_ERROR")
            invalid = client.post(path + "/replan", json={"message": "", "expected_version": "1"})
            self.assertEqual(invalid.status_code, 422)
            self.assertEqual(client.get(path + "/state").json()["trip"], original["trip"])

    def test_quota_and_repeated_search_end_without_mutation(self):
        class RepeatSearch(ScriptedReplanner):
            async def decide(self, context):
                return Decision(action="search_nearby", keywords="博物馆")

        settings = Settings(db_path=":memory:", step_limit=3)
        with TestClient(create_app(settings, replan_model=RepeatSearch())) as client:
            path, original = self.make_plan(client)
            result = self.start_replan(client, path)
            self.assertEqual(result["run"]["status"], "no_feasible_plan")
            self.assertEqual(result["run"]["issues"][0]["code"], "step_limit")
            calls = [step["status"] for step in result["run"]["trace"] if step["tool_name"] == "search_nearby"]
            self.assertEqual(calls, ["ok"])
            self.assertEqual(sum(step["kind"] == "decision" and step["status"] == "ok" for step in result["run"]["trace"]), 3)
            self.assertEqual(result["trip"], original["trip"])

    def test_search_failure_is_a_structured_result(self):
        class FailingSearch:
            def __init__(self):
                self.tools = fixture_tools()

            def __getattr__(self, name):
                return getattr(self.tools, name)

            async def search_nearby(self, center, keywords, radius):
                raise MapToolError("upstream_unavailable", "固定样例模拟查询超时。")

        @asynccontextmanager
        async def tools():
            yield FailingSearch()

        with TestClient(create_app(Settings(db_path=":memory:"), open_tools=tools)) as client:
            path, original = self.make_plan(client)
            result = self.start_replan(client, path)
            self.assertEqual(result["run"]["status"], "upstream_unavailable")
            self.assertEqual(result["run"]["trace"][-1]["tool_name"], "search_nearby")
            self.assertEqual(result["trip"], original["trip"])

    def test_revalidation_failure_consumes_the_approval_and_keeps_original(self):
        class ObsoleteData(ReplanData):
            def __init__(self, fixture):
                super().__init__(fixture)
                self.catalog.pop(SIX_DYNASTIES)

        with TemporaryDirectory() as directory:
            settings = Settings(db_path=str(Path(directory) / "trip.sqlite3"))
            with TestClient(create_app(settings)) as client:
                path, original = self.make_plan(client)
                paused = self.start_replan(client, path)
            with patch("backend.app.graph.ReplanData", ObsoleteData):
                with TestClient(create_app(settings)) as client:
                    body = self.reply_body(paused, "approve")
                    result = client.post(path + "/resume", json=body).json()
                    self.assertEqual(result["run"]["status"], "no_feasible_plan")
                    self.assertEqual(result["version"], 1)
                    self.assertEqual(result["trip"], original["trip"])
                    self.assertIsNone(result["run"]["pending"])
                    self.assertEqual(client.post(path + "/resume", json=body).status_code, 409)

    def test_new_candidate_with_missing_facts_waits_for_verified_venue_info(self):
        class UnknownVenueMaps:
            def __init__(self):
                self.tools = fixture_tools()

            def __getattr__(self, name):
                return getattr(self.tools, name)

            async def search_nearby(self, center, keywords, radius):
                return [PoiHit("extra", "东城体验馆", "南京", "fixture")]

            async def get_poi_details(self, poi_id):
                if poi_id == "extra":
                    return PoiDetails("extra", "东城体验馆", "南京", "南京市",
                                      Coordinate(118.827, 32.041), "09:00-17:00", "fixture")
                return await self.tools.get_poi_details(poi_id)

            async def get_travel_times(self, origins, destination):
                if "extra" in origins or destination == Coordinate(118.827, 32.041):
                    return {pid: TravelTime(1000, 300, "fixture") for pid in origins}
                return await self.tools.get_travel_times(origins, destination)

        class VenueAnswer(ScriptedReplanner):
            async def parse(self, message, current, day_summary):
                if message == "核实了东城体验馆":
                    return ChangePatch(confirmed_indoor_pois=["东城体验馆"], confirmed_openings=[{
                        "poi_name": "东城体验馆", "date": "2027-01-17", "opens": "09:00", "closes": "17:00",
                    }])
                return await super().parse(message, current, day_summary)

        @asynccontextmanager
        async def open_tools():
            yield UnknownVenueMaps()

        with TestClient(create_app(Settings(db_path=":memory:"), open_tools=open_tools,
                                   replan_model=VenueAnswer())) as client:
            path, original = self.make_plan(client)
            pending = self.start_replan(client, path)
            self.assertEqual(pending["run"]["status"], "needs_clarification")
            self.assertEqual(pending["trip"], original["trip"])
            self.assertIn("get_poi_details", [step["tool_name"] for step in pending["run"]["trace"]])
            response = client.post(path + "/resume", json=self.reply_body(pending, "answer", text="核实了东城体验馆"))
            proposed = response.json()
            self.assertEqual(proposed["run"]["status"], "awaiting_confirmation")
            selected = next(stop for stop in proposed["run"]["proposal"]["after_day"]["stops"]
                            if stop["poi_id"] == "extra")
            self.assertEqual(selected["sources"]["opening"], "user_confirmed")
            confirmed = client.post(path + "/resume", json=self.reply_body(proposed, "approve")).json()
            self.assertEqual(confirmed["version"], 2)

    def test_invalid_model_action_can_retry_within_budget(self):
        class FormatThenPlan(ScriptedReplanner):
            async def decide(self, context):
                if not context["usage"]["steps"]:
                    raise IntentExtractionError("invalid_model_output", "固定样例模拟格式错误。")
                return await super().decide(context)

        with TestClient(create_app(Settings(db_path=":memory:"), replan_model=FormatThenPlan())) as client:
            path, original = self.make_plan(client)
            result = self.start_replan(client, path)
            self.assertEqual(result["run"]["status"], "awaiting_confirmation")
            self.assertEqual(result["trip"], original["trip"])
            self.assertIn("rejected", [step["status"] for step in result["run"]["trace"]])

    def test_concurrent_write_is_rejected(self):
        entered, release = Event(), Event()

        class SlowPolicy(ScriptedReplanner):
            async def decide(self, context):
                entered.set()
                if not await asyncio.to_thread(release.wait, 5):
                    raise RuntimeError("test write not released")
                return await super().decide(context)

        with TestClient(create_app(Settings(db_path=":memory:"), replan_model=SlowPolicy())) as client:
            path, _ = self.make_plan(client)
            body = {"message": CLOSURE, "expected_version": 1}
            with ThreadPoolExecutor(max_workers=1) as pool:
                writer = pool.submit(client.post, path + "/replan", json=body)
                try:
                    self.assertTrue(entered.wait(5))
                    self.assertEqual(client.post(path + "/replan", json=body).status_code, 409)
                finally:
                    release.set()
                self.assertEqual(writer.result(timeout=5).json()["run"]["status"], "awaiting_confirmation")
