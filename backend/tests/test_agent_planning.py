"""Authority, factual validation and bounded correction of Agent-authored proposals."""

from copy import deepcopy
from datetime import date
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend.tests.support.planner import ScriptedPlanner
from backend.app.agents.planner.agent import PlannerAgent
from backend.app.integrations.amap import Coordinate, TravelTime
from backend.tests.support.runtime import create_app
from backend.app.schemas.itineraries import DraftDay, ItineraryDraft, PlannerDecision
from backend.app.schemas.trips import CatalogPoi, DayConstraints, OpenHours
from backend.app.services.itineraries import PlanningProblem
from backend.app.services.scheduling import DayProblem, Visit
from backend.app.services.validation import validate_day
from backend.tests.pg_test import clean_test_db
from backend.tests.test_sessions import PLAN


class ProposalValidationTests(unittest.TestCase):
    def setUp(self):
        self.day = DayProblem(1, date(2027, 1, 16), DayConstraints(active_limit_min=480), {
            pid: Visit(CatalogPoi(poi_id=pid, name=pid, address="南京", coordinate=Coordinate(118.8 + i / 100, 32),
                exposure="indoor", visit_duration_min=10), (OpenHours(opens="09:00", closes="18:00"),), "verified")
            for i, pid in enumerate(("A", "B"))})
        self.matrix = {edge: TravelTime(100, minutes * 60, "verified") for edge, minutes in {
            ("home", "B"): 20, ("B", "A"): 30, ("A", "home"): 40,
            ("home", "A"): 5, ("A", "B"): 5, ("B", "home"): 5,
        }.items()}
        self.draft = DraftDay(day_index=1, date="2027-01-16", stops=["B", "A"])

    def test_valid_nonoptimal_order_and_times_are_preserved(self):
        checked = validate_day(self.day, self.draft, "home", self.matrix)
        self.assertTrue(checked.valid)
        self.assertEqual([s.poi_id for s in checked.days[0].stops], ["B", "A"])
        self.assertEqual(
            [(s.arrival_time, s.visit_start_time, s.departure_time) for s in checked.days[0].stops],
            [("09:20", "09:20", "09:30"), ("10:00", "10:00", "10:10")],
        )
        self.assertEqual(checked.days[0].return_time, "10:50")
        self.assertEqual(checked.days[0].total_commute_min, 90)

    def test_constraint_violation_is_reported_without_reordering_input(self):
        draft = self.draft.model_copy(deep=True)
        before = draft.model_dump(mode="json")
        tight = DayProblem(1, self.day.date, DayConstraints(active_limit_min=60), self.day.visits)
        checked = validate_day(tight, draft, "home", self.matrix)
        conflict = next(c for c in checked.conflicts if c.code == "active_limit_conflict")
        self.assertEqual((conflict.expected, conflict.actual), ("60", "110"))
        self.assertEqual(checked.days, [])
        self.assertEqual(draft.model_dump(mode="json"), before)

    def test_missing_route_is_never_replaced_by_zero_or_an_estimate(self):
        matrix = dict(self.matrix)
        del matrix["B", "A"]
        checked = validate_day(self.day, self.draft, "home", matrix)
        self.assertIn("missing_travel_time", [c.code for c in checked.conflicts])
        self.assertFalse(checked.valid)

    def test_unverified_poi_and_wrong_date_are_rejected(self):
        draft = self.draft.model_copy(deep=True)
        draft.date = date(2027, 1, 17)
        draft.stops[0] = "invented"
        checked = validate_day(self.day, draft, "home", self.matrix)
        self.assertTrue({"wrong_target_day", "closed_or_unverified"} <= {c.code for c in checked.conflicts})

    def test_last_entry_and_visit_duration_are_checked(self):
        self.day.visits["B"].poi.visit_duration_min = 30
        day = DayProblem(1, self.day.date, self.day.constraints, {
            **self.day.visits, "B": Visit(self.day.visits["B"].poi,
                (OpenHours(opens="09:00", closes="18:00", last_entry="09:15"),), "verified")})
        checked = validate_day(day, self.draft, "home", self.matrix)
        self.assertIn("opening_window_conflict", [c.code for c in checked.conflicts])
        short_day = DayProblem(1, self.day.date, self.day.constraints, {
            **self.day.visits, "B": Visit(self.day.visits["B"].poi,
                (OpenHours(opens="09:00", closes="09:40", last_entry="09:30"),), "verified")})
        checked_short = validate_day(short_day, self.draft, "home", self.matrix)
        self.assertIn("opening_window_conflict", [c.code for c in checked_short.conflicts])


class MainAgentWorkflowTests(unittest.TestCase):
    def test_main_agent_receives_feedback_and_supplies_the_repaired_draft(self):
        class BadThenGood(ScriptedPlanner):
            def __init__(self):
                self.submissions = []
                self.feedback = []

            async def decide(self, context):
                decision = await super().decide(context)
                if decision.action == "submit":
                    self.feedback.append(deepcopy(context["validation_feedback"]))
                    if not self.submissions:
                        decision.itinerary.days[0].stops = ["invented"]
                    self.submissions.append(decision.itinerary.model_dump(mode="json"))
                return decision

        model = BadThenGood()
        with TestClient(create_app(clean_test_db(), planner_model=model)) as client, \
             patch("backend.tests.support.baseline_scheduling.solve_day", side_effect=AssertionError("reference scheduler called")), \
             patch("backend.tests.support.baseline_scheduling.allocate_days", side_effect=AssertionError("reference allocator called")):
            response = client.post("/api/trips", json={"message": PLAN})
            self.assertEqual(response.status_code, 201, response.text)
            result = response.json()
        self.assertEqual(result["run"]["status"], "completed")
        self.assertEqual(len(model.submissions), 2)
        self.assertIn("closed_or_unverified", [c["code"] for c in model.feedback[1]])
        self.assertEqual([s["poi_id"] for s in result["trip"]["days"][0]["stops"]],
            model.submissions[1]["days"][0]["stops"])
        self.assertTrue(any(s["kind"] == "validate" and s["status"] == "rejected" for s in result["run"]["trace"]))

    def test_repeated_invalid_drafts_pause_without_committing(self):
        class AlwaysWrong(ScriptedPlanner):
            def __init__(self):
                self.submissions = 0

            async def decide(self, context):
                decision = await super().decide(context)
                if decision.action == "submit":
                    decision.itinerary.days[0].stops = ["invented"]
                    self.submissions += 1
                return decision

        model = AlwaysWrong()
        with TestClient(create_app(clean_test_db(), planner_model=model)) as client:
            result = client.post("/api/trips", json={"message": PLAN}).json()
        self.assertEqual(model.submissions, 3)
        self.assertEqual(result["run"]["status"], "needs_clarification")
        self.assertEqual(result["run"]["issues"][0]["code"], "repair_limit")
        self.assertEqual(result["version"], 0)
        self.assertIsNone(result["trip"])

    def test_lodging_expert_receives_attractions_and_results_are_not_duplicated(self):
        from backend.app.agents.lodging.agent import LodgingAgent
        captured = []
        original = LodgingAgent.recommend

        async def observe(agent, task, context):
            captured.append(deepcopy(context))
            return await original(agent, task, context)

        with patch.object(LodgingAgent, "recommend", observe), TestClient(create_app(clean_test_db())) as client:
            message = client.get("/api/examples").json()["lodging_examples"]["南京"]
            result = client.post("/api/trips", json={"message": message}).json()
            self.assertEqual(result["run"]["status"], "awaiting_selection")
            sessions = client.app.state.sessions
            checkpoint = client.portal.call(sessions.graph.aget_state, sessions.config(result["thread_id"]))
        self.assertTrue(captured[0]["attraction_candidates"])
        self.assertEqual(checkpoint.values["run"]["tasks"], [])
        self.assertEqual(set(checkpoint.values["research_results"]), {"attractions", "lodging"})
        self.assertNotIn("parallel_results", checkpoint.values)
        self.assertNotIn("trace", checkpoint.values["research_results"]["attractions"])
        self.assertEqual([t["role"] for t in result["run"]["tasks"]], ["attractions", "lodging"])

    def test_routes_gate_and_travel_times_clears_stale_feedback(self):
        class GateCheckPlanner(ScriptedPlanner):
            def __init__(self):
                self.seen = []

            async def decide(self, context):
                self.seen.append({
                    "routes_ready": context["routes_ready"],
                    "allowed": list(context["allowed_actions"]),
                    "feedback": deepcopy(context["validation_feedback"]),
                })
                if context.get("attractions_ready") and not context.get("routes_ready") and len(self.seen) == 2:
                    days = [DraftDay(day_index=d["day_index"], date=d["date"], stops=[d["candidates"][0]["poi_id"]])
                        for d in context["problem"]["days"]]
                    return PlannerDecision(action="submit", itinerary=ItineraryDraft(days=days, reason="premature"))
                return await super().decide(context)

        model = GateCheckPlanner()
        with TestClient(create_app(clean_test_db(), planner_model=model)) as client:
            result = client.post("/api/trips", json={"message": PLAN}).json()
        self.assertEqual(result["run"]["status"], "completed")
        self.assertNotIn("submit", model.seen[1]["allowed"])
        self.assertIn("get_travel_times", model.seen[1]["allowed"])
        self.assertEqual([c["code"] for c in model.seen[2]["feedback"]], ["action_not_ready"])
        self.assertTrue(model.seen[3]["routes_ready"])
        self.assertNotIn("get_travel_times", model.seen[3]["allowed"])
        self.assertIn("submit", model.seen[3]["allowed"])
        self.assertEqual(model.seen[3]["feedback"], [])


class LivePlannerContractTests(unittest.IsolatedAsyncioTestCase):
    async def test_live_planner_uses_model_proposal_and_receives_weather_and_feedback(self):
        fixture = ProposalValidationTests()
        fixture.setUp()
        proposal = ItineraryDraft(days=[fixture.draft])

        class FakeModel:
            async def request(self, prompt, payload, output):
                self.payload = payload
                return output(action="submit", itinerary=proposal)

        client = FakeModel()
        context = {"kind": "plan", "draft": {"destination": "南京"}, "allowed_actions": ["submit"],
            "weather_summary": {"source": "fixture", "rain": True},
            "validation_feedback": [{"code": "opening_window_conflict", "message": "调整景点访问顺序。"}]}
        result = await PlannerAgent(client).decide(context)
        self.assertEqual(result.itinerary, proposal)
        self.assertEqual(client.payload["task"]["weather_summary"], context["weather_summary"])
        self.assertEqual(client.payload["task"]["validation_feedback"], context["validation_feedback"])
