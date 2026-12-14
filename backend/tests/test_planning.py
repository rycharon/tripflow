from datetime import date
from decimal import Decimal
import unittest

from backend.tests.support.models import ScriptedExtractor
from backend.tests.support.baseline_scheduling import DayProblem, Visit, solve_day
from backend.tests.support.baseline_planning import TripPlanner
from backend.app.services.planning import merge_draft, summarize_budget
from backend.app.schemas.trips import CatalogPoi, DayConstraints, OpenHours, TripDraft
from backend.app.integrations.amap import Coordinate, PoiDetails, PoiHit, TravelTime
from backend.tests.support.fixtures import fixture_tools, load_city_catalog


DAY = date(2027, 1, 17)
HOME = "lodging"
AMAP_MUSEUM_ID = "B001907TGR"


def visit(poi_id, opens="09:00", closes="18:00", duration=60, last_entry=None):
    poi = CatalogPoi(
        poi_id=poi_id, name=poi_id, address="南京", coordinate=Coordinate(118.8, 32.0),
        exposure="indoor", visit_duration_min=duration,
    )
    return Visit(poi, (OpenHours(opens=opens, closes=closes, last_entry=last_entry),), "test")


def matrix_for(minutes):
    return {edge: TravelTime(100, duration * 60, "test") for edge, duration in minutes.items()}


def request(**changes):
    return TripDraft.model_validate({
        "destination": "南京", "start_date": "2027-01-16", "days": 3,
        "lodging": "新街口演示酒店", "pace": "relaxed",
        "must_visit_names": ["南京博物院"], "preferences": ["历史"], **changes,
    })


class DaySolverTests(unittest.TestCase):
    def test_early_arrival_waits_without_inflating_active_time(self):
        place = visit("A", opens="10:00")
        day = DayProblem(1, DAY, DayConstraints(active_limit_min=360), {"A": place})
        plan = solve_day(day, ["A"], HOME, matrix_for({(HOME, "A"): 10, ("A", HOME): 12})).plan
        stop, = plan.stops
        self.assertEqual((stop.arrival_time, stop.visit_start_time, stop.departure_time),
                         ("09:10", "10:00", "11:00"))
        self.assertEqual(plan.return_time, "11:12")
        self.assertEqual((plan.active_min, plan.total_commute_min), (82, 22))

    def test_arrival_before_closing_is_insufficient(self):
        place = visit("A", closes="16:30", duration=90)
        day = DayProblem(1, DAY, DayConstraints(start_at="15:30", active_limit_min=360), {"A": place})
        result = solve_day(day, ["A"], HOME, matrix_for({(HOME, "A"): 30, ("A", HOME): 10}))
        self.assertIsNone(result.plan)
        self.assertEqual(result.reason, "opening_window_conflict")

    def test_latest_entry_is_checked(self):
        place = visit("A", last_entry="16:00", duration=20)
        day = DayProblem(1, DAY, DayConstraints(start_at="16:00", active_limit_min=360), {"A": place})
        result = solve_day(day, ["A"], HOME, matrix_for({(HOME, "A"): 1, ("A", HOME): 1}))
        self.assertEqual(result.reason, "opening_window_conflict")

    def test_return_trip_must_finish_before_day_end(self):
        place = visit("A", duration=30)
        day = DayProblem(1, DAY, DayConstraints(start_at="16:00", active_limit_min=360), {"A": place})
        result = solve_day(day, ["A"], HOME, matrix_for({(HOME, "A"): 30, ("A", HOME): 61}))
        self.assertEqual(result.reason, "return_time_conflict")

    def test_active_time_uses_visits_and_both_driving_legs(self):
        place = visit("A", duration=60)
        day = DayProblem(1, DAY, DayConstraints(active_limit_min=75), {"A": place})
        result = solve_day(day, ["A"], HOME, matrix_for({(HOME, "A"): 8, ("A", HOME): 8}))
        self.assertEqual(result.reason, "active_limit_conflict")

    def test_minimum_feasible_order_uses_directional_cost(self):
        day = DayProblem(1, DAY, DayConstraints(active_limit_min=360),
                         {poi_id: visit(poi_id) for poi_id in ("A", "B")})
        duration = {(HOME, "A"): 2, ("A", "B"): 3, ("B", HOME): 4,
                    (HOME, "B"): 12, ("B", "A"): 14, ("A", HOME): 16}
        result = solve_day(day, ["B", "A"], HOME, matrix_for(duration))
        self.assertEqual([stop.poi_id for stop in result.plan.stops], ["A", "B"])
        self.assertEqual(result.plan.total_commute_min, 9)


class BudgetTests(unittest.TestCase):
    def test_known_over_limit_and_missing_can_both_be_true(self):
        draft = request(budget_limit=100, budget_scope="local", expenses=[
            {"category": "tickets", "amount": "120.50", "estimated": False},
            {"category": "local_transport", "amount": "20", "estimated": True},
            {"category": "lodging", "amount": "700", "estimated": False},
        ])
        result = summarize_budget(draft)
        self.assertEqual(result.known_total, Decimal("120.50"))
        self.assertEqual(result.estimated_total, Decimal(20))
        self.assertEqual(result.missing_items, ["meals"])
        self.assertEqual([item.category for item in result.items], ["tickets", "local_transport"])
        self.assertTrue(result.known_over_limit)
        self.assertTrue(result.needs_confirmation)

    def test_estimate_and_unknown_scope_do_not_trigger_known_over_limit(self):
        result = summarize_budget(request(budget_limit=100, expenses=[
            {"category": "local_transport", "amount": 200, "estimated": True},
        ]))
        self.assertFalse(result.known_over_limit)
        self.assertTrue(result.needs_confirmation)

    def test_patch_preserves_existing_fields_and_accepts_explicit_empty_lists(self):
        draft = request()
        merged = merge_draft(draft, TripDraft(preferences=[]))
        self.assertEqual(merged.lodging, draft.lodging)
        self.assertEqual(merged.must_visit_names, draft.must_visit_names)
        self.assertEqual(merged.preferences, [])


    def test_new_lodging_clears_previous_address(self):
        draft = request(lodging_address="原酒店地址")
        result = merge_draft(draft, TripDraft(lodging="另一家酒店"))
        self.assertIsNone(result.lodging_address)


class PlannerTests(unittest.IsolatedAsyncioTestCase):
    async def test_fixture_generates_three_days_and_keeps_must_visit_on_second_day(self):
        planner = TripPlanner(fixture_tools())
        result = await planner.from_message("2027 年 1 月去南京", ScriptedExtractor([request()]))
        self.assertEqual(result.status, "completed")
        days = result.trip.days
        self.assertEqual(len(days), 3)
        self.assertTrue(all(day.stops for day in days))
        all_ids = [stop.poi_id for day in days for stop in day.stops]
        self.assertEqual(len(all_ids), len(set(all_ids)))
        self.assertIn(AMAP_MUSEUM_ID, {stop.poi_id for stop in days[1].stops})
        self.assertTrue(result.trip.budget.needs_confirmation)

    async def test_weekly_closure_excludes_monday(self):
        planner = TripPlanner(fixture_tools())
        result = await planner.plan(request(start_date="2027-01-25", days=2))
        self.assertEqual(result.status, "completed")
        monday, tuesday = result.trip.days
        self.assertNotIn(AMAP_MUSEUM_ID, {stop.poi_id for stop in monday.stops})
        self.assertIn(AMAP_MUSEUM_ID, {stop.poi_id for stop in tuesday.stops})

    async def test_must_visit_closed_every_day_is_reported(self):
        planner = TripPlanner(fixture_tools())
        planner.overrides["2027-01-17"] = {AMAP_MUSEUM_ID: "closed"}
        result = await planner.plan(request(days=2))
        self.assertEqual(result.status, "no_feasible_plan")
        self.assertEqual(result.issues[0].code, "required_closed")
        self.assertIn("南京博物院", result.issues[0].message)

    async def test_required_stops_exceeding_daily_capacity_report_no_solution(self):
        planner = TripPlanner(fixture_tools())
        names = [poi["name"] for poi in load_city_catalog("南京")["pois"]]
        result = await planner.plan(request(days=2, must_visit_names=names))
        self.assertEqual(result.status, "no_feasible_plan")
        self.assertEqual(result.issues[0].code, "required_capacity")

    async def test_followup_fills_date_without_losing_prior_requirements(self):
        planner = TripPlanner(fixture_tools())
        initial = request(start_date=None, days=None)
        extractor = ScriptedExtractor([initial, TripDraft(start_date="2027-01-16", days=3)])
        pending = await planner.from_message("南京，住新街口演示酒店，南京博物院必去", extractor)
        self.assertEqual(pending.status, "needs_clarification")
        self.assertEqual({issue.code for issue in pending.issues}, {"start_date", "days"})
        result = await planner.from_message("2027年1月16日去，玩三天", extractor, pending.draft)
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.draft.must_visit_names, ["南京博物院"])
        self.assertEqual(result.draft.lodging, "新街口演示酒店")

    async def test_missing_map_hours_can_use_curated_hours(self):
        result = await TripPlanner(fixture_tools("missing_hours")).plan(request())
        self.assertEqual(result.status, "completed")
        museum = next(stop for stop in result.trip.days[1].stops if stop.poi_id == AMAP_MUSEUM_ID)
        self.assertTrue(museum.sources["opening"].startswith("https://"))

    async def test_upstream_route_failure_has_no_unverified_itinerary(self):
        result = await TripPlanner(fixture_tools("upstream_error")).plan(request())
        self.assertEqual(result.status, "upstream_unavailable")
        self.assertIsNone(result.trip)

    async def test_unverified_required_poi_waits_for_user_supplied_time(self):
        fixture = fixture_tools()

        class ExtraPlaceTools:
            source = "fixture"

            async def lookup_poi(self, name):
                if name == "库外场馆":
                    return [PoiHit("outside", name, "南京", "fixture")]
                return await fixture.lookup_poi(name)

            async def get_poi_details(self, poi_id):
                if poi_id == "outside":
                    return PoiDetails(poi_id, "库外场馆", "南京", "南京市",
                                      Coordinate(118.79, 32.05), None, "fixture")
                return await fixture.get_poi_details(poi_id)

            async def get_travel_times(self, origins, destination):
                return {poi_id: TravelTime(1500, 300, "fixture") for poi_id in origins}

        planner = TripPlanner(ExtraPlaceTools())
        draft = request(must_visit_names=["库外场馆"])
        pending = await planner.plan(draft)
        self.assertEqual(pending.issues[0].code, "unverified_opening")
        supplied = merge_draft(pending.draft, TripDraft(confirmed_openings=[{
            "poi_name": "库外场馆", "date": "2027-01-17", "opens": "10:00", "closes": "16:00",
        }]))
        outcome = await planner.plan(supplied)
        self.assertEqual(outcome.status, "completed")
        stop = next(stop for stop in outcome.trip.days[1].stops if stop.poi_id == "outside")
        self.assertEqual(stop.sources["opening"], "user_confirmed")
