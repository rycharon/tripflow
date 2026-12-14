"""Local tools, context compaction, preferences and model-boundary contracts."""

import unittest

from fastapi.testclient import TestClient

from backend.app.context.builder import ContextBuilder
from backend.tests.support.runtime import create_app
from backend.app.memory.store import PreferenceStore
from backend.app.tools.local import build_local_tools, invoke_local_tool, tools_to_openai
from backend.tests.pg_test import clean_test_db


class AiNativeCapabilitiesTests(unittest.IsolatedAsyncioTestCase):
    async def test_local_tools_registry_schema_and_error_shape(self):
        settings = clean_test_db()
        tool_map = build_local_tools(settings)
        schemas = tools_to_openai(tool_map)
        names = {item["function"]["name"] for item in schemas}
        self.assertTrue(
            {
                "search_local_pois",
                "get_local_poi_details",
                "get_lodging_catalog",
                "get_weather_forecast",
                "validate_day_itinerary",
                "check_trip_budget",
            }
            <= names
        )
        from unittest.mock import AsyncMock, patch
        with patch("backend.app.tools.local.amap_forecast", new=AsyncMock(return_value=("test", {
            "2027-01-16": ("多云", "晴"), "2027-01-17": ("小雨", "阴")
        }))):
            weather = await invoke_local_tool(
                tool_map,
                "get_weather_forecast",
                {"city": "南京", "dates": ["2027-01-16", "2027-01-17"]},
            )
        self.assertEqual(weather["city"], "南京")
        self.assertEqual(len(weather["days"]), 2)
        self.assertTrue(weather["days"][1]["needs_indoor_attention"])

        bad = await invoke_local_tool(tool_map, "search_local_pois", {"city": "不存在的城市", "limit": 3})
        self.assertEqual(bad["error"], "UNSUPPORTED_CITY")

    def test_context_builder_sliding_window_compacts_older_observations(self):
        builder = ContextBuilder(window_size=2, budget_tokens=4000)
        observations = [
            {
                "kind": "search",
                "city": "南京",
                "pois": [
                    {
                        "poi_id": f"p{i}",
                        "name": f"景点{i}",
                        "address": f"南京市玄武区长途示例街道第 {i} 号综合文化旅游景区",
                        "exposure": "indoor",
                        "opening": {"windows": [{"opens": "09:00", "closes": "17:00"}]},
                        "aliases": [f"别名{i}-A", f"别名{i}-B"],
                    }
                    for i in range(6)
                ],
            }
            for _ in range(5)
        ]
        pack = builder.build(
            role="attractions",
            instruction="请筛选景点。",
            draft={"destination": "南京", "days": 2},
            observations=observations,
            emit=False,
        )
        self.assertNotIn("aliases", pack.layers["observations"][0]["pois"][0])
        self.assertIn("aliases", pack.layers["observations"][-1]["pois"][0])

    async def test_preferences_are_explicit_and_isolated_by_user(self):
        store = PreferenceStore(clean_test_db())
        store.set("a", "pace", "relaxed", source_thread_id="thread-a", source_quote="我平时喜欢轻松游")
        self.assertEqual(store.get("a")["pace"]["value"], "relaxed")
        self.assertEqual(store.get("b"), {})
        store.delete("a", "pace")
        store.delete("a", "pace")
        self.assertEqual(store.get("a"), {})

    def test_ordered_research_reaches_durable_lodging_selection(self):
        settings = clean_test_db()
        with TestClient(create_app(settings)) as client:
            message = client.get("/api/examples").json()["lodging_examples"]["南京"]
            pending = client.post("/api/trips", json={"message": message}).json()
            self.assertEqual(pending["run"]["status"], "awaiting_selection")
            self.assertFalse(any(step.get("parallel_group") for step in pending["run"]["trace"]))
            self.assertEqual([task["role"] for task in pending["run"]["tasks"]], ["attractions", "lodging"])

    async def test_chat_json_client_uses_chat_openai_for_structured_and_tool_calls(self):
        from unittest.mock import AsyncMock, MagicMock, patch
        from langchain_core.messages import AIMessage
        from langchain_openai import ChatOpenAI
        from pydantic import BaseModel
        from backend.app.integrations.llm import ChatJsonClient

        class EchoOut(BaseModel):
            city: str

        client = ChatJsonClient("https://example.com/v1", "test-key", "test-model")
        self.assertIsInstance(client.llm, ChatOpenAI)

        bound_json = MagicMock()
        bound_json.ainvoke = AsyncMock(return_value=AIMessage(content='{"city": "南京"}'))
        with patch.object(ChatOpenAI, "bind", return_value=bound_json):
            out = await client.request("sys", {"k": "v"}, EchoOut)
        self.assertEqual(out.city, "南京")

        bound_tools = MagicMock()
        bound_tools.ainvoke = AsyncMock(return_value=AIMessage(
            content="",
            tool_calls=[{"id": "c1", "name": "search_local_pois", "args": {"city": "南京"}, "type": "tool_call"}],
            invalid_tool_calls=[{"id": "c2", "name": "get_local_poi_details", "args": "{bad", "error": "Invalid JSON", "type": "invalid_tool_call"}],
            usage_metadata={"input_tokens": 12, "output_tokens": 8, "total_tokens": 20},
        ))
        with patch.object(ChatOpenAI, "bind_tools", return_value=bound_tools):
            res = await client.chat_with_tools(
                [{"role": "user", "content": "hi"}],
                [{"type": "function", "function": {"name": "search_local_pois"}}],
            )
        self.assertEqual(res.total_tokens, 20)
        self.assertEqual(len(res.tool_calls), 2)
        self.assertEqual(res.tool_calls[0].arguments, {"city": "南京"})
        self.assertEqual(res.tool_calls[1].parse_error, "Invalid JSON")
        self.assertEqual(res.raw_message["role"], "assistant")
        self.assertEqual(len(res.raw_message["tool_calls"]), 2)
