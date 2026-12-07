from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from fastapi.testclient import TestClient

from backend.app.main import Settings, create_app
from backend.app.tools.amap import MapToolError, PoiHit, TravelTime


PREFIX = "/api/travel-services"
BOOKINGS = PREFIX + "/sandbox/bookings"


class TravelLookupsTests(TestCase):
    def test_offline_queries_show_date_semantics_and_source_limits(self):
        with TestClient(create_app(Settings(db_path=":memory:"))) as client:
            stay = client.get(PREFIX + "/lodging", params={"city": "苏州市", "area": "观前街"}).json()
            self.assertEqual(stay["status"], "ok")
            self.assertEqual(stay["data_mode"], "fixture")
            self.assertTrue(stay["options"])
            for option in stay["options"]:
                self.assertEqual(option["price"]["status"], "unknown")
                self.assertIsNone(option["price"]["amount_fen"])
                self.assertEqual(option["availability"]["status"], "unknown")
                self.assertIn("huazhu.com", option["links"][0]["url"])

            route = client.get(PREFIX + "/transport", params={"origin": "苏州", "destination": "南京"}).json()
            self.assertIn("苏州站 → 南京站", route["options"][0]["name"])
            self.assertIn("12306.cn", route["options"][0]["links"][0]["url"])
            self.assertIsNone(route["options"][0]["duration_min"])
            self.assertIn("uri.amap.com/navigation", route["options"][-1]["links"][0]["url"])

            result = client.get(PREFIX + "/attractions", params={
                "city": "苏州", "query": "苏州博物馆", "date": "2027-01-18",
            }).json()
            venue = result["options"][0]
            self.assertFalse(venue["regular_open_on_date"])
            self.assertEqual(venue["opening_status"], "official_schedule")
            self.assertEqual(venue["price"]["status"], "published")
            self.assertEqual(venue["price"]["amount_fen"], 0)
            self.assertEqual(venue["availability"]["status"], "unknown")

            garden = client.get(PREFIX + "/attractions", params={
                "city": "苏州", "query": "拙政园", "date": "2027-03-18",
            }).json()["options"][0]
            self.assertIn("17:30", garden["opening_hours"])
            self.assertEqual(garden["price"]["amount_fen"], 7000)
            self.assertEqual(garden["price"]["range_fen"], [7000, 8000])

            unmatched = client.get(PREFIX + "/attractions", params={"query": "不存在的景点"}).json()
            self.assertEqual(unmatched["status"], "no_results")
            self.assertEqual(unmatched["options"], [])
            self.assertIn("uri.amap.com", unmatched["links"][0]["url"])
            self.assertEqual(client.get(PREFIX + "/transport", params={"destination": "南京"}).status_code, 422)

    def test_live_map_results_and_failure_remain_identifiable(self):
        class ExampleMap:
            async def lookup_poi(self, keywords, city):
                if keywords == "故障测试酒店":
                    raise MapToolError("upstream_unavailable", "模拟故障")
                self.search = (keywords, city)
                return [PoiHit("sample-hotel", "测试酒店", "滨河路", "test")]

            async def get_travel_times(self, origins, destination):
                return {pid: TravelTime(182_600, 7921, "test") for pid in origins}

        maps = ExampleMap()

        @asynccontextmanager
        async def open_tools():
            yield maps

        settings = Settings(data_mode="live", amap_key="test-placeholder", db_path=":memory:")
        app = create_app(settings, open_tools=open_tools)
        app.state.travel_services_tools = open_tools
        with TestClient(app) as client:
            result = client.get(PREFIX + "/lodging", params={"city": "苏州", "area": "滨河路"}).json()
            self.assertEqual(maps.search, ("滨河路酒店", "苏州"))
            self.assertEqual(result["options"][0]["sources"][0]["kind"], "live_map")
            unavailable = client.get(PREFIX + "/lodging", params={"area": "故障测试"}).json()
            self.assertEqual(unavailable["status"], "upstream_unavailable")
            self.assertEqual(unavailable["options"], [])
            self.assertTrue(unavailable["links"])
            route = client.get(PREFIX + "/transport").json()["options"][-1]
            self.assertEqual(route["duration_min"], 133)
            self.assertEqual(route["distance_km"], 182.6)
            self.assertIsNone(route["price"]["amount_fen"])


class SandboxBookingTests(TestCase):
    @staticmethod
    def order(product="demo-hotel", quantity=2, key="booking-test-1"):
        return {"product_id": product, "date": "2027-01-17", "quantity": quantity, "idempotency_key": key}

    @staticmethod
    def booking_path(booking):
        return f"{BOOKINGS}/{booking['id']}"

    def create_quote(self, client, **kwargs):
        response = client.post(BOOKINGS, json=self.order(**kwargs))
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    def test_quote_confirmation_payment_and_refund_survive_restart(self):
        with TemporaryDirectory() as directory:
            settings = Settings(db_path=str(Path(directory) / "trip.sqlite3"))
            with TestClient(create_app(settings)) as client:
                catalog = client.get(PREFIX + "/sandbox/catalog").json()
                self.assertEqual(catalog["mode"], "sandbox")
                self.assertEqual({product["kind"] for product in catalog["products"]},
                                 {"lodging", "transport", "attraction"})
                quote = self.create_quote(client)
                path = self.booking_path(quote)
                self.assertEqual(quote["mode"], "sandbox")
                self.assertEqual(quote["status"], "awaiting_confirmation")
                self.assertEqual(quote, self.create_quote(client))
                reused_key = client.post(BOOKINGS, json=self.order(quantity=1))
                self.assertEqual(reused_key.json()["error"]["code"], "SANDBOX_KEY_CONFLICT")
                amount = {"confirmed_total_fen": quote["total_fen"]}
                self.assertEqual(client.post(path + "/pay", json=amount).status_code, 409)
                changed = client.post(path + "/confirm", json={"confirmed_total_fen": quote["total_fen"] - 1})
                self.assertEqual(changed.json()["error"]["code"], "SANDBOX_AMOUNT_MISMATCH")
                reserved = client.post(path + "/confirm", json=amount).json()
                self.assertEqual(reserved["status"], "reserved")
                self.assertIsNone(reserved["payment_id"])
                self.assertEqual(reserved, client.post(path + "/confirm", json=amount).json())

            with TestClient(create_app(settings)) as client:
                self.assertEqual(client.get(path).json(), reserved)
                paid = client.post(path + "/pay", json=amount).json()
                self.assertEqual(paid["status"], "paid")
                self.assertTrue(paid["payment_id"].startswith("sandbox-pay-"))
                self.assertEqual(paid, client.post(path + "/pay", json=amount).json())
                refunded = client.post(path + "/cancel").json()
                self.assertEqual(refunded["status"], "refunded")
                self.assertTrue(refunded["refund_id"].startswith("sandbox-refund-"))
                self.assertEqual(refunded, client.post(path + "/cancel").json())
                self.assertEqual(refunded, client.post(path + "/pay", json=amount).json())
                self.assertEqual([event["action"] for event in refunded["events"]],
                                 ["create", "confirm", "pay", "cancel"])

    def test_overlapping_confirmations_reserve_capacity_once(self):
        with TestClient(create_app(Settings(db_path=":memory:"))) as client:
            quotes = [self.create_quote(client, quantity=3, key=f"capacity-{index}") for index in range(2)]

            def confirm(quote):
                return client.post(self.booking_path(quote) + "/confirm", json={"confirmed_total_fen": quote["total_fen"]})

            with ThreadPoolExecutor(max_workers=2) as executor:
                responses = list(executor.map(confirm, quotes))
            self.assertEqual(sorted(response.status_code for response in responses), [200, 409])
            winner, loser = (0, 1) if responses[0].status_code == 200 else (1, 0)
            self.assertEqual(responses[loser].json()["error"]["code"], "SANDBOX_NO_AVAILABILITY")
            cancelled = client.post(self.booking_path(quotes[winner]) + "/cancel").json()
            self.assertEqual(cancelled["status"], "cancelled")
            self.assertIsNone(cancelled["refund_id"])
            self.assertEqual(confirm(quotes[loser]).json()["status"], "reserved")
