"""Memory invariants tested at real parser/planner/expert boundaries with model doubles."""

from copy import deepcopy
from dataclasses import replace
import json
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend.app.agents.tool_loop import run_tool_loop
from backend.app.context.builder import ContextBuilder, estimate_tokens, tool_groups
from backend.app.integrations.llm import ChatToolResponse, IntentExtractionError, ToolCallRequest
from backend.app.memory.conversation import ConversationDigest, load_conversation, summary_update
from backend.app.memory.preferences import IntentExtraction, ChangeExtraction, effective_requirements, validated_operations
from backend.app.memory.store import PreferenceStore
from backend.app.storage.messages import MessageStore
from backend.app.storage.pg import connect_pg, jsonb
from backend.tests.pg_test import clean_test_db, reset_runtime_tables, test_settings
from backend.tests.support.clients import FakeModelClient
from backend.tests.support.runtime import create_app


BASE = "2027年1月16日起南京玩三天，住新街口演示酒店"


class MemoryClient(FakeModelClient):
    def __init__(self):
        self.calls, self.tool_inputs, self.overrides = [], [], {}

    async def request(self, prompt, payload, output):
        self.calls.append((output.__name__, deepcopy(payload)))
        if output is ConversationDigest:
            text = payload.get("previous_summary", "") + json.dumps(payload["new_messages"], ensure_ascii=False)
            important = [s for s in ("同行的人不太能走，避免爬坡", "住宿备选A (ID=hotel-A)", "本次轻松") if s in text]
            return ConversationDigest(summary="用户要求与已展示信息：" + "；".join(important) + "。普通讨论已压缩。")
        result = await super().request(prompt, payload, output)
        message = payload.get("task", payload).get("user_message")
        if output in (IntentExtraction, ChangeExtraction) and message in self.overrides:
            result = output.model_validate({**result.model_dump(), **self.overrides[message]})
        return result

    async def chat_with_tools(self, messages, tools):
        self.tool_inputs.append(deepcopy(messages))
        return await super().chat_with_tools(messages, tools)


class PreferenceRuleTests(unittest.TestCase):
    def test_priority_and_explicit_empty_list(self):
        prefs = {"pace": {"value": "relaxed"}, "preferences": {"value": ["历史"]}}
        effective, source = effective_requirements({"pace": "intensive", "preferences": []}, prefs)
        self.assertEqual((effective["pace"], effective["preferences"]), ("intensive", []))
        self.assertEqual(source["pace"], "current")
        self.assertEqual(prefs["pace"]["value"], "relaxed")

    def test_confirmed_trip_wins_over_later_profile_and_defaults_do_not_become_explicit(self):
        explicit = {"destination": "南京"}
        effective, sources = effective_requirements(explicit, {"transport_mode": {"value": "walking"}},
            {"transport_mode": "transit", "pace": "relaxed"})
        self.assertEqual(effective["transport_mode"], "transit")
        self.assertEqual(sources["pace"], "confirmed")
        self.assertEqual(explicit, {"destination": "南京"})

    def test_confirmed_absence_of_lodging_preference_is_also_frozen(self):
        effective, sources = effective_requirements({}, {"lodging_preference": {"value": "安静民宿"}},
            {"lodging_preference": None})
        self.assertIsNone(effective["lodging_preference"])
        self.assertEqual(sources["lodging_preference"], "confirmed")

    def test_operations_require_current_quote_long_term_scope_and_valid_field_type(self):
        message = "我平时喜欢历史。喜欢轻松。不要记住我的交通偏好。忘记我的默认节奏。"
        raw = [
            {"field": "preferences", "operation": "set", "value": ["历史"], "source_quote": "我平时喜欢历史"},
            {"field": "pace", "operation": "set", "value": "relaxed", "source_quote": "喜欢轻松"},
            {"field": "transport_mode", "operation": "set", "value": "transit", "source_quote": "不要记住我的交通偏好"},
            {"field": "pace", "operation": "delete", "source_quote": "忘记我的默认节奏"},
            {"field": "budget_limit", "operation": "set", "value": 100, "source_quote": "我平时喜欢历史"},
            {"field": "pace", "operation": "set", "value": "fast", "source_quote": "我平时喜欢历史"},
            {"field": "pace", "operation": "set", "value": "relaxed", "source_quote": "以后轻松"},
        ]
        accepted, rejected = validated_operations(raw, message)
        self.assertEqual([(x.field, x.operation) for x in accepted], [("preferences", "set"), ("pace", "delete")])
        self.assertEqual(len(rejected), 5)

    def test_test_cleanup_refuses_production_database(self):
        with self.assertRaisesRegex(ValueError, "tripflow_test"):
            reset_runtime_tables(replace(test_settings(), pg_database="tripflow"))


class ContextBudgetTests(unittest.IsolatedAsyncioTestCase):
    def dialog(self, count=18):
        return {"summary": "", "through": 0, "messages": [
            {"id": f"thread:{i}", "seq": i, "role": "user" if i % 2 else "assistant",
                "content": ("同行的人不太能走，避免爬坡" if i == 1 else "普通讨论") + "内容" * 100}
            for i in range(1, count + 1)]}

    async def test_under_budget_does_not_summarize_and_current_message_is_not_duplicated(self):
        client = MemoryClient()
        dialog = {"summary": "", "through": 0, "messages": [{"id": "t:1", "seq": 1, "role": "user", "content": "南京游"}]}
        pack = await ContextBuilder(budget_tokens=3000, output_reserve=200).prepare(client=client,
            role="test", instruction="test", conversation=dialog, task_payload={"user_message": "南京游"})
        self.assertEqual(client.calls, [])
        self.assertEqual(pack.layers["conversation"]["messages"], [])
        self.assertEqual(pack.layers["task"]["user_message"], "南京游")

    async def test_summary_is_incremental_reused_and_old_messages_remain_in_ledger(self):
        client, dialog = MemoryClient(), self.dialog()
        original = deepcopy(dialog["messages"])
        builder = ContextBuilder(budget_tokens=1800, output_reserve=200, recent_messages=3)
        package = await builder.prepare(client=client, role="test", instruction="筛选", conversation=dialog)
        self.assertIn("避免爬坡", package.layers["conversation"]["summary"])
        self.assertGreater(dialog["through"], 0)
        calls = len(client.calls)
        restored = {"summary": dialog["summary"], "through": dialog["through"],
            "messages": [m for m in original if int(m["id"].split(":")[-1]) > dialog["through"]]}
        await builder.prepare(client=client, role="test", instruction="筛选", conversation=restored)
        self.assertEqual(len(client.calls), calls)
        self.assertEqual(len(original), 18)
        self.assertLessEqual(package.metrics.final_tokens + package.metrics.output_reserve, builder.budget_tokens)

    async def test_tool_result_compaction_preserves_facts_and_pairs(self):
        client = MemoryClient()
        tool = FakeModelClient.call("lookup", {}, 1).raw_message
        original = [{"role": "tool", "tool_call_id": "test-1-lookup", "content": json.dumps({
            "poi_id": "A", "opening": {"opens": "09:00", "closes": "17:00"}, "description": "冗长描述" * 1500}, ensure_ascii=False)}]
        pack = await ContextBuilder(budget_tokens=1200, output_reserve=100).prepare(client=client,
            role="test", instruction="核实", tool_messages=[tool, *original])
        self.assertEqual(len(tool_groups(pack.messages[2:])), 1)
        result = json.loads(pack.messages[-1]["content"])
        self.assertEqual(result["poi_id"], "A")
        self.assertEqual(result["opening"]["opens"], "09:00")
        self.assertIn("description", json.loads(original[0]["content"]))
        self.assertGreater(pack.metrics.compacted_items, 0)

    async def test_tool_definition_and_output_reserve_count_against_budget(self):
        with self.assertRaisesRegex(IntentExtractionError, "上下文预算"):
            await ContextBuilder(budget_tokens=1000, output_reserve=200).prepare(client=MemoryClient(),
                role="test", instruction="test", tools=[{"description": "工具定义" * 1000}])

    async def test_tool_history_must_be_complete(self):
        call = FakeModelClient.call("lookup", {}, 1).raw_message
        with self.assertRaisesRegex(IntentExtractionError, "配对"):
            await ContextBuilder().prepare(client=MemoryClient(), role="test", instruction="test", tool_messages=[call])

    async def test_every_tool_round_is_budgeted_and_larger_outputs_are_compacted(self):
        class LoopClient:
            def __init__(self):
                self.inputs = []

            async def chat_with_tools(self, messages, tools):
                self.inputs.append(deepcopy(messages))
                if len(self.inputs) <= 3:
                    return FakeModelClient.call("lookup", {}, len(self.inputs))
                return ChatToolResponse(content='{"action":"finish"}')

        async def execute(call):
            return call, call.name, {"poi_id": str(len(client.inputs)), "description": "很长的介绍" * 1000}, False

        client = LoopClient()
        builder = ContextBuilder(budget_tokens=1600, output_reserve=200)
        state = {"task": {"task_id": "a", "parent_task_id": "b"}, "trace": []}
        result = await run_tool_loop(client, [], [], execute, state, 4, agent="attractions",
            context_builder=builder, context_args={"role": "attractions", "instruction": "调查"})
        self.assertIsNone(result.error)
        self.assertEqual(len(client.inputs), 4)
        for messages in client.inputs:
            self.assertLessEqual(estimate_tokens(messages) + 200, 1600)
            tool_groups(messages[2:])


class MemoryIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.settings = clean_test_db()
        self.model = MemoryClient()
        self.store = PreferenceStore(self.settings)

    def state(self, client, snapshot):
        sessions = client.app.state.sessions
        return client.portal.call(sessions.graph.aget_state, sessions.config(snapshot["thread_id"])).values

    def plan(self, client, message=BASE):
        response = client.post("/api/trips", json={"message": message})
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    def test_profile_reaches_planner_experts_and_program_but_not_explicit_draft(self):
        self.store.set("default", "transport_mode", "transit", source_thread_id="old", source_quote="以后默认公交地铁")
        self.store.set("default", "pace", "relaxed", source_thread_id="old", source_quote="我平时喜欢轻松游")
        message = "2027年1月16日起南京玩三天，还没订酒店，同行的人不太能走，避免爬坡"
        with TestClient(create_app(self.settings, model_client=self.model)) as client:
            pending = self.plan(client, message)
            self.assertEqual(pending["run"]["status"], "awaiting_selection")
            saved = self.state(client, pending)
            self.assertIsNone(saved["draft"]["pace"])
            self.assertEqual(saved["effective_draft"]["transport_mode"], "transit")
            candidate = pending["run"]["pending"]["candidates"][0]
            reply = client.post(f"/api/trips/{pending['thread_id']}/resume", json={
                "run_id": pending["run"]["run_id"], "request_id": pending["run"]["pending"]["request_id"],
                "expected_version": 0, "response": {"action": "select", "candidate_id": candidate["poi_id"]}}).json()
            self.assertEqual(reply["run"]["status"], "completed")
            self.assertEqual(reply["trip"]["intent"]["transport_mode"], "transit")
            self.assertEqual(reply["trip"]["intent"]["pace"], "relaxed")
            self.assertTrue(all(d["constraints"]["active_limit_min"] == 360 for d in reply["trip"]["days"]))
            saved = self.state(client, reply)
            self.assertIsNone(saved["draft"]["pace"])
            self.assertEqual(saved["confirmed_requirements"]["pace"], "relaxed")
            ledger = MessageStore(self.settings).list(pending["thread_id"])
            self.assertIn(candidate["name"], ledger[1].content)
            self.assertIn(candidate["poi_id"], ledger[1].content)
        planner_inputs = [payload for schema, payload in self.model.calls if schema == "PlannerDecision"]
        self.assertTrue(planner_inputs)
        self.assertTrue(all(payload["state"]["draft"]["pace"] == "relaxed" for payload in planner_inputs))
        self.assertIn("避免爬坡", json.dumps(planner_inputs[0], ensure_ascii=False))
        attraction = next(m for m in self.model.tool_inputs if "ready_candidates" in json.loads(m[1]["content"])["task"])
        lodging = next(m for m in self.model.tool_inputs if "context" in json.loads(m[1]["content"])["task"])
        for messages in (attraction, lodging):
            data = json.loads(messages[1]["content"])
            self.assertEqual(data["state"]["draft"]["transport_mode"], "transit")
            self.assertIn("避免爬坡", json.dumps(data, ensure_ascii=False))
            self.assertFalse(any(m["role"] == "tool" for m in data["conversation"]["messages"]))

    def test_explicit_long_term_change_survives_cancel_and_temporary_override_is_separate(self):
        message = "2027年1月16日起南京玩三天，还没订酒店。以后紧凑一点，但这次轻松。"
        self.model.overrides[message] = {"pace": "relaxed", "preference_operations": [
            {"field": "pace", "operation": "set", "value": "intensive", "source_quote": "以后紧凑一点"}]}
        with TestClient(create_app(self.settings, model_client=self.model)) as client:
            pending = self.plan(client, message)
            self.assertEqual(pending["run"]["status"], "awaiting_selection")
            self.assertEqual(self.state(client, pending)["effective_draft"]["pace"], "relaxed")
            response = client.post(f"/api/trips/{pending['thread_id']}/resume", json={
                "run_id": pending["run"]["run_id"], "request_id": pending["run"]["pending"]["request_id"],
                "expected_version": 0, "response": {"action": "cancel"}}).json()
            self.assertEqual(response["run"]["status"], "cancelled")
            following = self.plan(client)
            self.assertEqual(self.state(client, following)["effective_draft"]["pace"], "intensive")
        self.assertEqual(self.store.get("default")["pace"]["value"], "intensive")

    def test_other_session_profile_change_does_not_rewrite_committed_trip(self):
        self.store.set("default", "pace", "relaxed", source_thread_id="old", source_quote="我平时轻松游")
        with TestClient(create_app(self.settings, model_client=self.model)) as client:
            first = self.plan(client)
            self.assertEqual(first["run"]["status"], "completed")
            self.store.set("default", "pace", "intensive", source_thread_id="other", source_quote="以后紧凑游")
            result = client.post(f"/api/trips/{first['thread_id']}/replan", json={
                "expected_version": 1, "message": "第2天下雨，当天只安排室内"}).json()
            self.assertEqual(self.state(client, result)["effective_draft"]["pace"], "relaxed")
            self.assertEqual(result["trip"]["days"][0], first["trip"]["days"][0])
            self.assertEqual(result["trip"]["days"][2], first["trip"]["days"][2])

    def test_delete_and_empty_list_do_not_resurrect_old_memories(self):
        self.store.set("default", "transport_mode", "transit", source_thread_id="old", source_quote="以后公交")
        self.store.set("default", "preferences", ["历史"], source_thread_id="old", source_quote="平时喜欢历史")
        message = BASE + "，忘记我的默认交通偏好，这次不要兴趣标签"
        self.model.overrides[message] = {"preferences": [], "preference_operations": [
            {"field": "transport_mode", "operation": "delete", "source_quote": "忘记我的默认交通偏好"}]}
        with TestClient(create_app(self.settings, model_client=self.model)) as client:
            result = self.plan(client, message)
            state = self.state(client, result)
            self.assertEqual(state["effective_draft"]["preferences"], [])
            self.assertEqual(state["effective_draft"]["transport_mode"], "driving")
        self.assertNotIn("transport_mode", self.store.get("default"))
        self.assertEqual(self.store.get("default")["preferences"]["value"], ["历史"])

    def test_invalid_operation_does_not_drop_current_requirements_or_claim_saved(self):
        message = BASE + "，这次步行"
        self.model.overrides[message] = {"transport_mode": "walking", "preference_operations": [
            {"field": "transport_mode", "operation": "set", "value": "walking", "source_quote": "这次步行"}]}
        with TestClient(create_app(self.settings, model_client=self.model)) as client:
            result = self.plan(client, message)
            self.assertEqual(self.state(client, result)["effective_draft"]["transport_mode"], "walking")
            self.assertEqual(result["run"]["preference_changes"], [])
            self.assertTrue(result["run"]["preference_errors"])
        self.assertEqual(self.store.get("default"), {})

    def test_ordinary_success_and_cancel_do_not_infer_profile(self):
        with TestClient(create_app(self.settings, model_client=self.model)) as client:
            self.plan(client, BASE + "，喜欢历史，轻松游")
        self.assertEqual(self.store.get("default"), {})

    def test_summary_progress_survives_restart_and_model_receives_past_constraints(self):
        with TestClient(create_app(self.settings, model_client=self.model)) as client:
            first = self.plan(client, BASE + "，同行的人不太能走，避免爬坡")
            ledger = MessageStore(self.settings)
            for i in range(60):
                ledger.append(first["thread_id"], "user" if i % 2 else "assistant", "普通讨论" * 200)
            ledger.append(first["thread_id"], "assistant", "住宿备选A (ID=hotel-A)")
            result = client.post(f"/api/trips/{first['thread_id']}/replan", json={
                "expected_version": 1, "message": "第2天下雨，按刚才的要求只安排室内"}).json()
            state = self.state(client, result)
            self.assertGreater(state["summary_through"], 0)
            self.assertIn("避免爬坡", state["conversation_summary"])
            self.assertEqual(len(ledger.list(first["thread_id"])), 65)
        with TestClient(create_app(self.settings, model_client=self.model)) as client:
            loaded = client.get(f"/api/trips/{first['thread_id']}/state").json()
            restored = self.state(client, loaded)
            self.assertEqual(restored["summary_through"], state["summary_through"])
            self.assertEqual(restored["conversation_summary"], state["conversation_summary"])
        parsed = [payload for schema, payload in self.model.calls if schema == "ChangeExtraction"][-1]
        self.assertIn("避免爬坡", json.dumps(parsed, ensure_ascii=False))

    def test_store_set_delete_are_idempotent_and_users_are_isolated(self):
        self.store.set("a", "preferences", [], source_thread_id="t", source_quote="以后不要默认兴趣")
        before = self.store.get("a")
        self.store.set("a", "preferences", [], source_thread_id="t", source_quote="以后不要默认兴趣")
        self.assertEqual(self.store.get("a"), before)
        self.assertEqual(self.store.get("b"), {})
        self.store.delete("a", "preferences")
        self.store.delete("a", "preferences")
        self.assertEqual(self.store.get("a"), {})

    def test_explicit_user_id_is_stable_across_server_created_sessions(self):
        from functools import partial
        self.store.set("a", "transport_mode", "walking", source_thread_id="old", source_quote="以后默认步行")
        with TestClient(create_app(self.settings, model_client=self.model)) as client:
            sessions = client.app.state.sessions
            a = client.portal.call(partial(sessions.create, BASE, user_id="a")).model_dump(mode="json")
            b = client.portal.call(partial(sessions.create, BASE, user_id="b")).model_dump(mode="json")
            self.assertEqual(self.state(client, a)["user_id"], "a")
            self.assertEqual(self.state(client, a)["effective_draft"]["transport_mode"], "walking")
            self.assertEqual(self.state(client, b)["effective_draft"]["transport_mode"], "driving")
            http_a = client.post("/api/trips", json={"message": BASE, "user_id": "a"}).json()
            http_b = client.post("/api/trips", json={"message": BASE, "user_id": "b"}).json()
            self.assertEqual(http_a["user_id"], "a")
            self.assertEqual(http_b["user_id"], "b")
            self.assertEqual(self.state(client, http_a)["effective_draft"]["transport_mode"], "walking")
            self.assertEqual(self.state(client, http_b)["effective_draft"]["transport_mode"], "driving")

    def test_write_failure_keeps_current_requirement_without_reporting_saved(self):
        message = BASE + "，以后默认坐公交，这次步行"
        self.model.overrides[message] = {"transport_mode": "walking", "preference_operations": [
            {"field": "transport_mode", "operation": "set", "value": "transit", "source_quote": "以后默认坐公交"}]}
        with patch.object(PreferenceStore, "set", side_effect=RuntimeError("test storage failure")), \
                self.assertLogs("backend.app.workflows.nodes.supervision", level="ERROR"), \
                TestClient(create_app(self.settings, model_client=self.model)) as client:
            result = self.plan(client, message)
            self.assertEqual(self.state(client, result)["effective_draft"]["transport_mode"], "walking")
            self.assertEqual(result["run"]["preference_changes"], [])
            self.assertTrue(result["run"]["preference_errors"])

    def test_legacy_memory_rows_are_preserved_and_never_applied(self):
        with connect_pg(self.settings, autocommit=True) as connection:
            connection.execute("INSERT INTO user_memories(memory_id,user_id,memory_type,content,structured) VALUES (%s,%s,%s,%s,%s)",
                ("old-row", "default", "semantic", "推断用户喜欢紧凑", jsonb({"pace": "intensive"})))
        with TestClient(create_app(self.settings, model_client=self.model)) as client:
            result = self.plan(client)
            self.assertEqual(self.state(client, result)["effective_draft"]["pace"], "moderate")
        with connect_pg(self.settings, autocommit=True) as connection:
            self.assertEqual(connection.execute("SELECT count(*) AS n FROM user_memories WHERE memory_id=%s", ("old-row",)).fetchone()["n"], 1)

    def test_clarification_keeps_dialog_and_applies_explicit_profile_before_plan_success(self):
        first_message = "去南京，住新街口演示酒店。我平时喜欢轻松游。"
        self.model.overrides[first_message] = {"pace": None, "preference_operations": [
            {"field": "pace", "operation": "set", "value": "relaxed", "source_quote": "我平时喜欢轻松游"}]}
        with TestClient(create_app(self.settings, model_client=self.model)) as client:
            pending = self.plan(client, first_message)
            self.assertEqual(pending["run"]["status"], "needs_clarification")
            self.assertEqual(self.store.get("default")["pace"]["value"], "relaxed")
            result = client.post(f"/api/trips/{pending['thread_id']}/resume", json={
                "run_id": pending["run"]["run_id"], "request_id": pending["run"]["pending"]["request_id"],
                "expected_version": 0, "response": {"action": "answer", "text": "2027年1月16日起玩三天"}}).json()
            self.assertEqual(result["run"]["status"], "completed")
            state = self.state(client, result)
            self.assertIsNone(state["draft"]["pace"])
            self.assertEqual(state["effective_draft"]["pace"], "relaxed")
        inputs = [payload for schema, payload in self.model.calls if schema == "IntentExtraction"]
        self.assertIn(first_message, json.dumps(inputs[-1], ensure_ascii=False))

    def test_replan_explicit_requirements_reach_queries_and_validation_without_changing_profile(self):
        self.store.set("default", "transport_mode", "transit", source_thread_id="old", source_quote="以后公交")
        self.store.set("default", "pace", "relaxed", source_thread_id="old", source_quote="平时轻松")
        message = "第2天下雨，当天只安排室内，这次紧凑一点并步行"
        self.model.overrides[message] = {"trip_requirements": {"pace": "intensive", "transport_mode": "walking"}}
        with TestClient(create_app(self.settings, model_client=self.model)) as client:
            first = self.plan(client)
            result = client.post(f"/api/trips/{first['thread_id']}/replan", json={
                "expected_version": 1, "message": message}).json()
            state = self.state(client, result)
            self.assertEqual(state["effective_draft"]["transport_mode"], "walking")
            self.assertEqual(state["effective_draft"]["pace"], "intensive")
            contexts = [p for name, p in self.model.calls if name == "PlannerDecision" and p["task"]["kind"] == "replan"]
            self.assertTrue(contexts)
            self.assertEqual(contexts[-1]["task"]["problem"]["days"][0]["constraints"]["active_limit_min"], 540)
            self.assertEqual(result["trip"]["days"][0], first["trip"]["days"][0])
            self.assertTrue(any('walking' in key for key in state["travel_cache"]))
        self.assertEqual(self.store.get("default")["transport_mode"]["value"], "transit")
        self.assertEqual(self.store.get("default")["pace"]["value"], "relaxed")

    def test_deleting_profile_does_not_change_existing_trip_and_next_trip_uses_defaults(self):
        self.store.set("default", "transport_mode", "transit", source_thread_id="old", source_quote="以后公交")
        message = "第2天下雨，当天只安排室内；忘记我的默认交通偏好"
        self.model.overrides[message] = {"preference_operations": [
            {"field": "transport_mode", "operation": "delete", "source_quote": "忘记我的默认交通偏好"}]}
        with TestClient(create_app(self.settings, model_client=self.model)) as client:
            first = self.plan(client)
            changed = client.post(f"/api/trips/{first['thread_id']}/replan", json={
                "expected_version": 1, "message": message}).json()
            self.assertEqual(self.state(client, changed)["effective_draft"]["transport_mode"], "transit")
            self.assertNotIn("transport_mode", self.store.get("default"))
            following = self.plan(client)
            self.assertEqual(self.state(client, following)["effective_draft"]["transport_mode"], "driving")
