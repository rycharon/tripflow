import unittest

from backend.tests.support.models import ScriptedExtractor
from backend.tests.support.baseline_planning import TripPlanner
from backend.app.schemas.trips import TripDraft, TripIntent
from backend.app.integrations.amap import Coordinate, MapTools
from backend.tests.support.fixtures import fixture_tools, load_city_catalog, load_city_fixture
from backend.app.services.travel_times import cached_matrix, edge_key, travel_matrix


class CityPlanningTests(unittest.IsolatedAsyncioTestCase):
    async def test_suzhou_fixed_sample_completes_with_each_transport_mode(self):
        planner = TripPlanner(fixture_tools())
        sample = load_city_fixture("苏州")
        suzhou_pois = {poi["poi_id"] for poi in load_city_catalog("苏州")["pois"]}
        trip_commutes = set()
        for mode in ("driving", "walking", "transit"):
            with self.subTest(mode=mode):
                draft = TripDraft(destination="苏州市", start_date=sample["start_date"], days=sample["days"],
                                  lodging=sample["lodging"]["name"], must_visit_names=["苏州博物馆"],
                                  transport_mode=mode)
                result = await planner.from_message("计划苏州三日游", ScriptedExtractor([draft]))
                self.assertEqual(result.status, "completed")
                trip = result.trip
                self.assertEqual((trip.intent.destination, trip.intent.transport_mode), ("苏州", mode))
                self.assertEqual(trip.intent.must_visit_poi_ids, [sample["must_visit_poi_id"]])
                self.assertIn(sample["must_visit_poi_id"], {stop.poi_id for stop in trip.days[1].stops})
                planned = {stop.poi_id for day in trip.days for stop in day.stops}
                self.assertLessEqual(planned, suzhou_pois)
                self.assertTrue(planned.isdisjoint(sample["replan_only_candidate_ids"]))
                trip_commutes.add(sum(day.total_commute_s for day in trip.days))
        self.assertEqual(len(trip_commutes), 3)

    async def test_nanjing_plan_resumes_with_the_legacy_driving_default(self):
        sample = load_city_fixture("南京")
        result = await TripPlanner(fixture_tools()).plan(TripDraft(
            destination="南京市", start_date=sample["start_date"], days=sample["days"],
            lodging=sample["lodging"]["name"], must_visit_names=["南京博物院"],
        ))
        legacy_intent = result.trip.intent.model_dump(mode="json", exclude={"transport_mode"})
        self.assertEqual(TripIntent.model_validate(legacy_intent).transport_mode, "driving")


class TransportCacheTests(unittest.IsolatedAsyncioTestCase):
    async def test_suzhou_transit_unavailable_leg_is_cached_without_using_walking(self):
        points = {"museum": Coordinate(120.627856, 31.322948), "garden": Coordinate(120.629211, 31.324194)}
        calls = []

        async def fake_call(name, arguments):
            calls.append((name, arguments))
            if name == "maps_direction_transit_integrated":
                self.assertEqual((arguments["city"], arguments["cityd"]), ("苏州", "苏州"))
                options = [] if arguments["origin"] == points["museum"].to_amap() else [{"duration": "770"}]
                return {"distance": "500", "transits": options}
            self.assertEqual(name, "maps_direction_walking")
            return {"route": {"paths": [{"distance": 560, "duration": 450}]}}

        tools = MapTools(fake_call, "test")
        cache = {}
        transit, count = await travel_matrix(tools, points, cache, mode="transit", city="苏州")
        self.assertEqual(count, 2)
        self.assertNotIn(("museum", "garden"), transit)
        self.assertEqual(transit["garden", "museum"].duration_s, 770)
        self.assertIn(edge_key(points["museum"], points["garden"], mode="transit", city="苏州"), cache)
        self.assertEqual(await travel_matrix(tools, points, cache, mode="transit", city="苏州"), (transit, 0))
        self.assertEqual(cached_matrix(points, cache, mode="transit", city="南京"), {})
        self.assertEqual(cached_matrix(points, cache, mode="walking", city="苏州"), {})

        walking, count = await travel_matrix(tools, points, cache, mode="walking", city="苏州")
        self.assertEqual(count, 2)
        self.assertEqual(walking["museum", "garden"].duration_s, 450)
        self.assertEqual(cached_matrix(points, cache, mode="transit", city="苏州"), transit)
        self.assertEqual(len(calls), 4)
