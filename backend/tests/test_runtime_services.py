import asyncio
import unittest
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from unittest.mock import patch

import httpx2
from fastapi.testclient import TestClient

from backend.app.intent import ScriptedExtractor
from backend.app.main import Settings, create_app
from backend.app.replan_model import ScriptedReplanner
from backend.app.state import TripDraft
from backend.app.tools.fixture import fixture_tools, load_city_fixture
from backend.app.weather import LOCAL_TZ
from backend.tests.test_sessions import CLOSURE, PLAN


@asynccontextmanager
async def fixed_maps():
    yield fixture_tools()


def mock_http(handler):
    real_client = httpx2.AsyncClient
    transport = httpx2.MockTransport(handler)
    return patch.object(httpx2, "AsyncClient", side_effect=lambda **options: real_client(transport=transport, **options))


def add_trip(client):
    response = client.post("/api/trips", json={"message": PLAN})
    response.raise_for_status()
    result = response.json()
    if result["run"]["status"] != "completed":
        raise AssertionError(result["run"])
    return f"/api/trips/{result['thread_id']}", result


def future_draft():
    fixture = load_city_fixture("南京")
    return TripDraft(destination="南京", start_date=datetime.now(LOCAL_TZ).date() + timedelta(days=1),
                     days=3, lodging=fixture["lodging"]["name"], pace="relaxed")


def forecast(casts, published="2027-01-15 08:00:00"):
    return httpx2.Response(200, json={
        "status": "1",
        "forecasts": [{"reporttime": published, "casts": casts}],
    })


def cast(day, weather):
    return {"date": day.isoformat(), "dayweather": weather, "nightweather": "多云"}


class WeatherWatchTests(unittest.TestCase):
    def test_periodic_refresh_and_disabled_state_survive_restart(self):
        draft = future_draft()
        clock = [100.0]
        calls = []

        def upstream(request):
            calls.append(request)
            condition = "多云" if len(calls) == 1 else "中雨"
            return forecast([cast(draft.start_date, condition)])

        with (TemporaryDirectory() as directory, mock_http(upstream),
              patch("backend.app.weather.time", side_effect=lambda: clock[0])):
            settings = Settings(db_path=str(Path(directory) / "trip.sqlite3"), data_mode="live",
                                amap_key="weather-test-key", weather_interval=0.05)
            app_options = {"open_tools": fixed_maps, "initial_model": ScriptedExtractor([draft])}
            with TestClient(create_app(settings, **app_options)) as client:
                path, original = add_trip(client)
                initial = client.get(path + "/weather").json()
                self.assertEqual((initial["enabled"], initial["status"], len(calls)), (False, "idle", 0))
                enabled = client.put(path + "/weather", json={"enabled": True}).json()
                self.assertTrue(enabled["enabled"])
                self.assertEqual(enabled["days"][0]["condition"], "多云")
                self.assertEqual(len(calls), 1)
                clock[0] += 1
                deadline = monotonic() + 3
                while monotonic() < deadline:
                    refreshed = client.get(path + "/weather").json()
                    if refreshed["days"][0]["condition"] == "中雨":
                        break
                    sleep(0.02)
                else:
                    self.fail("The background monitor did not save the next forecast")
                self.assertTrue(refreshed["days"][0]["needs_attention"])
                self.assertEqual(len(calls), 2)
                self.assertEqual(client.get(path + "/state").json(), original)
            with TestClient(create_app(settings, **app_options)) as client:
                self.assertEqual(client.get(path + "/weather").json(), refreshed)
                disabled = client.put(path + "/weather", json={"enabled": False}).json()
                self.assertEqual(disabled, {**refreshed, "enabled": False})
            clock[0] += 1
            with TestClient(create_app(settings, **app_options)) as client:
                self.assertEqual(client.get(path + "/weather").json(), disabled)
                sleep(0.15)
                self.assertEqual(client.get(path + "/weather").json(), disabled)
                self.assertEqual(len(calls), 2)
                self.assertEqual(client.get(path + "/state").json(), original)
        self.assertTrue(all(request.url.host == "restapi.amap.com" for request in calls))
        self.assertTrue(all(request.url.params["city"] == "320100" for request in calls))

    def test_date_coverage_and_provider_error_preserve_last_forecast_and_trip(self):
        draft = future_draft()
        before = draft.start_date - timedelta(days=1)
        second = draft.start_date + timedelta(days=1)
        responses = iter([
            forecast([cast(before, "暴雨")]),
            forecast([cast(before, "暴雨"), cast(second, "小雨")]),
            httpx2.Response(503, json={"status": "0"}),
        ])
        settings = Settings(db_path=":memory:", data_mode="live", amap_key="weather-test-key")
        initial = ScriptedExtractor([draft])
        with mock_http(lambda request: next(responses)):
            with TestClient(create_app(settings, open_tools=fixed_maps, initial_model=initial)) as client:
                path, original = add_trip(client)
                uncovered = client.post(path + "/weather/check").json()
                self.assertEqual(uncovered["status"], "outside_forecast")
                self.assertTrue(all(day["condition"] is None and not day["needs_attention"]
                                    for day in uncovered["days"]))
                ready = client.post(path + "/weather/check").json()
                self.assertEqual(ready["status"], "ready")
                self.assertEqual([day["needs_attention"] for day in ready["days"]], [False, True, False])
                self.assertEqual(ready["days"][1]["date"], second.isoformat())
                self.assertIsNone(ready["days"][0]["condition"])
                failed = client.post(path + "/weather/check").json()
                self.assertEqual(failed["status"], "upstream_unavailable")
                self.assertEqual((failed["days"], failed["published_at"]), (ready["days"], ready["published_at"]))
                self.assertEqual(client.get(path + "/weather").json(), failed)
                self.assertEqual(client.get(path + "/state").json(), original)


class WorkflowTimeoutTests(unittest.TestCase):
    def test_slow_replan_ends_with_original_committed_version_and_can_retry(self):
        class SlowOnce(ScriptedReplanner):
            started = False
            cancelled = False

            async def decide(self, context):
                if not self.started:
                    self.started = True
                    try:
                        await asyncio.Event().wait()
                    finally:
                        self.cancelled = True
                return await super().decide(context)

        policy = SlowOnce()
        settings = Settings(db_path=":memory:", workflow_timeout=0.5)
        with TestClient(create_app(settings, replan_model=policy)) as client:
            path, initial = add_trip(client)
            body = {"message": CLOSURE, "expected_version": 1}
            reply = client.post(path + "/replan", json=body)
            self.assertEqual(reply.status_code, 200, reply.text)
            timed_out = reply.json()
            self.assertTrue(policy.cancelled)
            self.assertEqual(timed_out["run"]["status"], "upstream_unavailable")
            self.assertEqual(timed_out["run"]["issues"][0]["code"], "workflow_timeout")
            self.assertIsNone(timed_out["run"]["pending"])
            self.assertEqual((timed_out["version"], timed_out["trip"]), (initial["version"], initial["trip"]))
            self.assertEqual(client.get(path + "/state").json(), timed_out)
            restarted = client.post(path + "/replan", json=body).json()
            self.assertEqual(restarted["run"]["status"], "awaiting_confirmation")
            self.assertNotEqual(restarted["run"]["run_id"], timed_out["run"]["run_id"])


class AmapBrowserProxyTests(unittest.TestCase):
    key = "public-sdk-key-for-tests"
    security_code = "private-sdk-code-for-tests"

    def settings(self):
        return Settings(db_path=":memory:", amap_js_key=self.key, amap_js_security_code=self.security_code)

    def test_browser_key_and_server_code_are_only_forwarded_to_official_hosts(self):
        calls = []

        def upstream(request):
            calls.append(request)
            return httpx2.Response(200, content=b"map payload", headers={"content-type": "application/octet-stream"})

        with mock_http(upstream):
            with TestClient(create_app(self.settings())) as client:
                demo = client.get("/api/demo")
                self.assertEqual(demo.json()["map"], {"key": self.key, "service_host": "/_AMapService"})
                self.assertNotIn(self.security_code, demo.text)
                denied = client.get("/_AMapService/v3/config/district", params={"key": "wrong"})
                self.assertEqual(denied.status_code, 403)
                self.assertEqual(calls, [])
                ordinary = client.get("/_AMapService/v3/config/district", params={
                    "key": self.key, "jscode": "browser-override", "keywords": "南京",
                })
                self.assertEqual(ordinary.status_code, 200)
                self.assertEqual(ordinary.content, b"map payload")
                self.assertEqual(ordinary.headers["cache-control"], "no-store")
                self.assertNotIn(self.security_code, ordinary.text)
                style = client.get("/_AMapService/v4/map/styles", params={"key": self.key})
                self.assertEqual(style.status_code, 200)
        self.assertEqual([(request.url.scheme, request.url.host, request.url.path) for request in calls], [
            ("https", "restapi.amap.com", "/v3/config/district"),
            ("https", "webapi.amap.com", "/v4/map/styles"),
        ])
        self.assertEqual(calls[0].url.params["keywords"], "南京")
        for request in calls:
            self.assertEqual(request.url.params.get_list("key"), [self.key])
            self.assertEqual(request.url.params.get_list("jscode"), [self.security_code])

    def test_proxy_rejects_redirects_and_code_echoes_and_handles_connection_errors(self):
        calls = []

        def upstream(request):
            calls.append(request)
            if len(calls) == 1:
                return httpx2.Response(302, headers={"location": "https://example.test/redirected"})
            if len(calls) == 2:
                return httpx2.Response(200, json={"unexpected": self.security_code})
            raise httpx2.ConnectError("mock connection failure", request=request)

        with mock_http(upstream):
            with TestClient(create_app(self.settings())) as client:
                for _ in range(3):
                    response = client.get("/_AMapService/v3/config/district", params={"key": self.key})
                    self.assertEqual(response.status_code, 502, response.text)
                    self.assertNotIn(self.security_code, response.text)
                    self.assertNotIn("location", response.headers)
        self.assertEqual([request.url.host for request in calls], ["restapi.amap.com"] * 3)

    def test_proxy_is_inactive_without_server_configuration(self):
        def unexpected_request(request):
            self.fail(f"An unconfigured map proxy tried to contact {request.url.host}")

        with mock_http(unexpected_request):
            with TestClient(create_app(Settings(db_path=":memory:", amap_js_key=self.key))) as client:
                self.assertIsNone(client.get("/api/demo").json()["map"])
                response = client.get("/_AMapService/v3/config/district", params={"key": self.key})
                self.assertEqual(response.status_code, 404)
