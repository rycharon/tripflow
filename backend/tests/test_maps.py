import unittest
from datetime import date, timedelta

from backend.app.tools.amap import MapToolError, MapTools, decode_tool_result
from backend.app.tools.fixture import fixture_tools, load_data

MUSEUM = "B001907TGR"
SIX_DYNASTIES = "B0019135C5"


class MapToolTests(unittest.IsolatedAsyncioTestCase):
    async def test_search_and_details_have_distinct_shapes(self):
        tools = fixture_tools()
        results = await tools.lookup_poi("南京博物院")
        hit, = results
        self.assertEqual(hit.poi_id, MUSEUM)
        self.assertFalse(hasattr(hit, "coordinate"))
        detail = await tools.get_poi_details(hit.poi_id)
        self.assertEqual(detail.city, "南京市")
        self.assertEqual(detail.opening_hours_text, "09:00-17:00")
        self.assertEqual(detail.source, "fixture")

    async def test_missing_hours_remain_unknown(self):
        detail = await fixture_tools("missing_hours").get_poi_details(MUSEUM)
        self.assertIsNone(detail.opening_hours_text)

    async def test_nearby_supplies_indoor_alternatives(self):
        tools = fixture_tools()
        detail = await tools.get_poi_details(MUSEUM)
        nearby = await tools.search_nearby(detail.coordinate, "博物馆")
        self.assertIn(SIX_DYNASTIES, {hit.poi_id for hit in nearby})
        self.assertNotIn(MUSEUM, {hit.poi_id for hit in nearby})

    async def test_travel_edges_preserve_direction_and_seconds(self):
        tools = fixture_tools()
        museum = await tools.get_poi_details(MUSEUM)
        six = await tools.get_poi_details(SIX_DYNASTIES)
        forward = await tools.get_travel_times({MUSEUM: museum.coordinate}, six.coordinate)
        reverse = await tools.get_travel_times({SIX_DYNASTIES: six.coordinate}, museum.coordinate)
        sample = load_data("nanjing_fixture.json")["driving_edges"]
        self.assertEqual(forward[MUSEUM].duration_s, sample[MUSEUM][SIX_DYNASTIES]["duration_s"])
        self.assertEqual(reverse[SIX_DYNASTIES].duration_s, sample[SIX_DYNASTIES][MUSEUM]["duration_s"])
        self.assertNotEqual(forward[MUSEUM].duration_s, reverse[SIX_DYNASTIES].duration_s)

    async def test_upstream_error_is_explicit(self):
        tools = fixture_tools("upstream_error")
        museum = await tools.get_poi_details(MUSEUM)
        six = await tools.get_poi_details(SIX_DYNASTIES)
        with self.assertRaises(MapToolError) as error:
            await tools.get_travel_times({MUSEUM: museum.coordinate}, six.coordinate)
        self.assertEqual(error.exception.code, "upstream_unavailable")

    async def test_partial_distance_results_are_never_treated_as_complete(self):
        async def fake_call(name, arguments):
            return {"results": []}

        tools = fixture_tools()
        museum = await tools.get_poi_details(MUSEUM)
        six = await tools.get_poi_details(SIX_DYNASTIES)
        with self.assertRaises(MapToolError) as error:
            await MapTools(fake_call, "test").get_travel_times({MUSEUM: museum.coordinate}, six.coordinate)
        self.assertEqual(error.exception.code, "route_unavailable")


class PhaseZeroDataTests(unittest.TestCase):
    def test_raw_mcp_tool_error_is_explicit(self):
        with self.assertRaises(MapToolError) as error:
            decode_tool_result("maps_distance", {"isError": True})
        self.assertEqual(error.exception.code, "tool_error")

    def test_live_rate_limit_has_a_distinct_code(self):
        payload = {
            "isError": True,
            "content": [{"type": "text", "text": "CUQPS_HAS_EXCEEDED_THE_LIMIT"}],
        }
        with self.assertRaises(MapToolError) as error:
            decode_tool_result("maps_distance", payload)
        self.assertEqual(error.exception.code, "rate_limited")

    def test_json_text_is_decoded(self):
        payload = {"content": [{"type": "text", "text": '{"pois": []}'}]}
        self.assertEqual(decode_tool_result("maps_text_search", payload), {"pois": []})

    def test_three_day_example_locks_the_required_poi_to_day_two(self):
        fixture = load_data("nanjing_fixture.json")
        catalog = {poi["poi_id"]: poi for poi in load_data("nanjing_pois.json")["pois"]}
        self.assertEqual(len(catalog), 11)
        start = date.fromisoformat(fixture["start_date"])
        poi_id = fixture["must_visit_poi_id"]
        days = []
        for index in range(fixture["days"]):
            today = start + timedelta(days=index)
            override = fixture["opening_overrides"].get(today.isoformat(), {}).get(poi_id)
            open_regularly = any(
                today.isoweekday() in window["days"]
                for window in catalog[poi_id]["opening"]["windows"]
            )
            if override != "closed" and open_regularly:
                days.append(index + 1)
        self.assertEqual(days, [fixture["expected_must_visit_day"]])
        self.assertEqual(fixture["closure_example"]["affected_day"], days[0])

    def test_catalog_sources_and_fixture_matrix_are_complete(self):
        pois = load_data("nanjing_pois.json")["pois"]
        self.assertTrue(all(poi["opening"]["source_url"].startswith("https://") for poi in pois))
        sample = load_data("nanjing_fixture.json")
        node_ids = set(sample["candidate_ids"]) | {sample["lodging"]["poi_id"]}
        self.assertEqual(set(sample["driving_edges"]), node_ids)
        for origin_id, row in sample["driving_edges"].items():
            self.assertEqual(set(row), node_ids)
            self.assertEqual(row[origin_id]["duration_s"], 0)
