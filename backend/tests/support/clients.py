"""Model-boundary doubles. No environment flag can activate these in the application."""

import json

from backend.app.integrations.llm import ChatToolResponse, ToolCallRequest
from backend.app.schemas.trips import TripDraft
from backend.app.schemas.workflow import ChangePatch
from backend.app.schemas.itineraries import PlannerDecision
from backend.app.memory.preferences import IntentExtraction, ChangeExtraction
from backend.app.memory.conversation import ConversationDigest
from backend.tests.support.fixtures import DATA
from backend.tests.support.models import DemoPlanningExtractor, ScriptedReplanner
from backend.tests.support.planner import ScriptedPlanner


class FakeModelClient:
    model = "test-model"

    async def request(self, prompt, payload, output):
        if output is ConversationDigest:
            previous = payload.get("previous_summary", "")
            text = "\n".join(m["role"] + ":" + m["content"] for m in payload["new_messages"])
            return output(summary=(previous + "\n" + text)[-3500:])
        payload = payload.get("task", payload)
        if output in (TripDraft, IntentExtraction):
            lodging = DATA["scenarios"]["南京"]["lodging"]
            parser = DemoPlanningExtractor(lodging["name"], [lodging["name"], *lodging["aliases"], "新街口酒店"],
                suzhou_lodging=DATA["scenarios"]["苏州"]["lodging"]["name"])
            parsed = await parser.extract(payload["user_message"], TripDraft.model_validate(payload["current_draft"]))
            return output.model_validate(parsed.model_dump())
        if output in (ChangePatch, ChangeExtraction):
            parsed = await ScriptedReplanner().parse(payload["user_message"], payload["current_change"], payload["days"])
            return output.model_validate(parsed.model_dump())
        if output is PlannerDecision:
            return await ScriptedPlanner().decide(payload)
        raise AssertionError(f"Unexpected model schema: {output.__name__}")

    @staticmethod
    def call(name, arguments, seq):
        call = ToolCallRequest(id=f"test-{seq}-{name}", name=name, arguments=arguments)
        return ChatToolResponse(content="", tool_calls=[call], raw_message={"role": "assistant", "content": "",
            "tool_calls": [{"id": call.id, "type": "function", "function": {"name": name,
                "arguments": json.dumps(arguments, ensure_ascii=False)}}]})

    async def chat_with_tools(self, messages, tools):
        payload = json.loads(messages[1]["content"])["task"]
        names = {tool["function"]["name"] for tool in tools}
        calls, outputs = {}, []
        for message in messages:
            for call in message.get("tool_calls", []):
                calls[call["id"]] = call["function"]["name"]
            if message["role"] == "tool":
                outputs.append((calls[message["tool_call_id"]], json.loads(message["content"])))
        if "search_lodging_pois" in names:
            task, context = payload["task"], payload["context"]
            searches = [out for name, out in outputs if name == "search_lodging_pois" and "error" not in out]
            details = {out["poi_id"]: out for name, out in outputs if name == "get_lodging_details" and "poi_id" in out}
            if not searches:
                query = f"{task.get('preferred_area') or context.get('preferred_area') or ''}酒店"
                return self.call("search_lodging_pois", {"query": query}, len(messages))
            hits = {hit["poi_id"]: hit for out in searches for hit in out.get("hits", [])}
            unchecked = [pid for pid in hits if pid not in details]
            if unchecked and len(details) < 3:
                return self.call("get_lodging_details", {"poi_id": unchecked[0]}, len(messages))
            return ChatToolResponse(content=json.dumps({"action": "finish", "poi_ids": list(details)[:3]}))

        task = payload["task"]
        ready = {p["poi_id"]: p for p in payload.get("ready_candidates", [])}
        original = set(payload.get("original_ids", []))
        excluded = set(payload.get("excluded_ids", []))
        found, details, attempted = {}, {}, set()
        for name, out in outputs:
            if name == "search_nearby" and "error" not in out:
                found.update({p["poi_id"]: p for p in out.get("hits", [])})
                attempted.add(out.get("keywords", "").casefold())
            if name == "get_poi_details" and "error" not in out and out.get("poi_id"):
                details[out["poi_id"]] = out
        catalog = {p["poi_id"]: p for p in DATA["catalogs"][task["city"]]["pois"]}
        for pid in found:
            if pid in catalog and catalog[pid].get("opening") and pid not in excluded:
                ready[pid] = catalog[pid]
        if payload.get("purpose") == "initial":
            allowed = set(DATA["scenarios"][task["city"]]["candidate_ids"]) - set(DATA["scenarios"][task["city"]].get("replan_only_candidate_ids", []))
            ready = {pid: p for pid, p in ready.items() if pid in allowed}
        if ready and (payload.get("purpose") == "initial" or not payload.get("affected_ids") or set(ready) - original):
            return ChatToolResponse(content=json.dumps({"action": "finish", "poi_ids": list(ready)[:12]}))
        unchecked = [pid for pid in found if pid not in catalog and pid not in details]
        if unchecked:
            return self.call("get_poi_details", {"poi_id": unchecked[0]}, len(messages))
        if any(pid not in catalog for pid in details):
            return ChatToolResponse(content=json.dumps({"action": "ask", "message": "请核实候选的开放日期和时间，以及室内外属性。"}))
        terms = [*payload.get("suggested_search_terms", []), "博物馆", "室内景点"]
        keyword = next((term for term in terms if term.casefold() not in attempted), None)
        if keyword and len(attempted) < 2:
            return self.call("search_nearby", {"keywords": keyword}, len(messages))
        return ChatToolResponse(content=json.dumps({"action": "finish", "poi_ids": list(ready), "message": "没有找到更多已核实的替代候选。"}))
