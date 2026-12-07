import unittest

from fastapi.testclient import TestClient

from backend.app.main import Settings, create_app


class DemoPageTests(unittest.TestCase):
    def test_page_serves_assets_and_can_create_the_advertised_example(self):
        with TestClient(create_app(Settings(db_path=":memory:"))) as client:
            page = client.get("/")
            self.assertEqual(page.status_code, 200)
            self.assertIn("南京行程工作台", page.text)
            for name in ("styles.css", "app.js", "route-map.js"):
                self.assertEqual(client.get(f"/assets/{name}").status_code, 200)
            demo = client.get("/api/demo").json()
            self.assertIsNone(demo["map"])
            self.assertEqual(len(demo["places"]), 11)
            result = client.post("/api/trips", json={"message": demo["example_message"]})
            self.assertEqual(result.status_code, 201)
            self.assertEqual(result.json()["run"]["status"], "completed")

    def test_map_config_includes_only_browser_settings(self):
        settings = Settings(
            db_path=":memory:", amap_key="server-only-map-token", model_key="server-only-model-token",
            amap_js_key="browser-map-key", amap_js_service_host="http://127.0.0.1:8090/_AMapService/",
        )
        with TestClient(create_app(settings)) as client:
            response = client.get("/api/demo")
            self.assertEqual(response.json()["map"], {
                "key": "browser-map-key", "service_host": "http://127.0.0.1:8090/_AMapService",
            })
            self.assertNotIn("server-only-map-token", response.text)
            self.assertNotIn("server-only-model-token", response.text)
