import re
import unittest

from fastapi.testclient import TestClient

from backend.tests.support.runtime import create_app
from backend.tests.pg_test import clean_test_db


class DemoPageTests(unittest.TestCase):
    def test_page_serves_assets_and_can_create_the_advertised_example(self):
        with TestClient(create_app(clean_test_db())) as client:
            page = client.get("/")
            self.assertEqual(page.status_code, 200)
            self.assertIn('id="root"', page.text)
            assets = re.findall(r'(?:src|href)="(/assets/[^\"]+)"', page.text)
            self.assertTrue(any(path.endswith(".js") for path in assets))
            self.assertTrue(any(path.endswith(".css") for path in assets))
            for path in assets:
                self.assertEqual(client.get(path).status_code, 200)
            redirected = client.get("/copilot?trip=existing-thread", follow_redirects=False)
            self.assertEqual(redirected.status_code, 307)
            self.assertEqual(redirected.headers["location"], "/?trip=existing-thread")
            demo = client.get("/api/examples").json()
            self.assertIsNone(demo["map"])
            self.assertEqual(len(demo["places"]), 11)
            result = client.post("/api/trips", json={"message": demo["example_message"]})
            self.assertEqual(result.status_code, 201)
            self.assertEqual(result.json()["run"]["status"], "completed")

    def test_demo_payload_omits_server_secrets_and_legacy_map_proxy(self):
        settings = clean_test_db(
            amap_key="server-only-map-token",
            model_key="server-only-model-token",
            embedding_key="server-only-embed-token",
        )
        with TestClient(create_app(settings)) as client:
            response = client.get("/api/examples")
            self.assertEqual(response.status_code, 200)
            self.assertIsNone(response.json()["map"])
            self.assertNotIn("server-only-map-token", response.text)
            self.assertNotIn("server-only-model-token", response.text)
            self.assertNotIn("server-only-embed-token", response.text)
