"""Investigate attraction candidates using direct local tools + external map MCP."""

from __future__ import annotations

from dataclasses import asdict
import json
from time import perf_counter
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from backend.app.agents.tool_loop import record_step, run_tool_loop
from backend.app.context.builder import ContextBuilder
from backend.app.core.config import Settings
from backend.app.integrations.amap import Coordinate, MapToolError
from backend.app.storage.catalog import load_city_catalog
from backend.app.integrations.llm import IntentExtractionError, ToolCallRequest
from backend.app.schemas.agents import CandidateEvidence, Evidence, SpecialistResult, SpecialistTask
from backend.app.schemas.trips import CatalogPoi
from backend.app.services.progress import emit_progress
from backend.app.tools.local import build_local_tools, invoke_local_tool, tools_to_openai

RESEARCH_PROMPT = """你是景点调查 Agent，接受行程规划 Agent 的单次调查任务。
你可以使用本地检索工具（search_local_pois、get_local_poi_details）和外部地图工具（search_nearby、get_poi_details）核对证据，支持单轮并行调用；若参数报错请自纠后重试。
首次规划时优先保留必去景点并筛选最贴合用户偏好的 5～6 个高价值候选传入 poi_ids，避免返回冗余景点拖慢后续交通查询。
收集到足够证据后只输出 JSON：{"action": "finish", "poi_ids": ["..."], "message": "..."}
或缺少必须由用户确认的营业时间时输出：{"action": "ask", "message": "具体追问内容"}。
不编造名称、坐标、开放时间、室内外属性和价格，只能引用工具返回的候选 ID。"""


class ResearchDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["finish", "search_nearby", "get_poi_details", "ask"]
    poi_ids: list[str] = Field(default_factory=list, max_length=12)
    keywords: str | None = Field(default=None, min_length=1, max_length=60)
    poi_id: str | None = None
    message: str | None = Field(default=None, max_length=300)


class AttractionAgent:
    """Attraction researcher using the configured live model and map tools."""

    def __init__(self, open_tools, client, settings: Settings | None = None):
        self.open_tools = open_tools
        if client is None:
            raise ValueError("A live model client is required")
        self.client = client
        self.settings = settings
        self.catalogs: dict[str, dict[str, CatalogPoi]] = {}
        self.context_builder = ContextBuilder.from_settings(settings)

    async def investigate(self, task: SpecialistTask, context: dict) -> SpecialistResult:
        emit_progress(
            "agent_started",
            "景点调查 Agent 开始核对候选和资料。",
            agent="attractions",
            task_id=task.task_id,
            parent_task_id=task.parent_task_id,
        )
        raw_searches = context.get("search_results", context.get("searches", {}))
        searches = dict(raw_searches) if isinstance(raw_searches, dict) else {}
        details = dict(context.get("details", {}))
        observations: list[dict[str, Any]] = []
        trace: list[dict[str, Any]] = []
        steps = 0
        state_view: dict[str, Any] = {
            "task": task.model_dump(mode="json"),
            "context": context,
            "searches": searches,
            "details": details,
            "observations": observations,
            "trace": trace,
            "steps": 0,
        }
        client = self.client
        pkg = self.context_builder.build(
            role="attractions",
            instruction=RESEARCH_PROMPT,
            conversation=context.get("conversation"),
            requirement_sources=context.get("requirement_sources", {}),
            draft=context.get("draft"),
            feedback=context.get("feedback"),
            observations=observations,
            task_payload={
                "task": state_view["task"],
                "purpose": context.get("purpose"),
                "preferences": context.get("preferences", []),
                "must_visit_names": context.get("must_visit_names", []),
                "excluded_ids": context.get("excluded_ids", []),
                "original_ids": context.get("original_ids", []),
                "affected_ids": context.get("affected_ids", []),
                "suggested_search_terms": context.get("suggested_search_terms", []),
                "ready_candidates": [c.model_dump(mode="json") for c in self.candidates(state_view) if not c.missing_fields],
            },
            task_id=task.task_id,
        )
        messages: list[dict[str, Any]] = list(pkg.messages)
        result: SpecialistResult | None = None

        local_tools = build_local_tools(self.settings)
        local_names = {"search_local_pois", "get_local_poi_details"}
        openai_tools = tools_to_openai(local_tools, allowed_names=local_names)
        openai_tools.extend([
            {
                "type": "function",
                "function": {
                    "name": "search_nearby",
                    "description": "按关键词搜索中心坐标周边或城市内的景点（live 模式调用高德外部 MCP）。",
                    "parameters": {"type": "object", "properties": {"keywords": {"type": "string"}}, "required": ["keywords"]},
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "get_poi_details",
                    "description": "查询已搜索到的候选景点详情（live 模式调用高德外部 MCP）。",
                    "parameters": {"type": "object", "properties": {"poi_id": {"type": "string"}}, "required": ["poi_id"]},
                },
            },
        ])

        async def run_one_call(call: ToolCallRequest) -> tuple[ToolCallRequest, str, dict[str, Any], bool]:
            if call.parse_error:
                return call, call.name, {"error": "INVALID_ARGUMENTS", "message": f"JSON 参数解析失败：{call.parse_error}"}, False
            if call.name in local_names:
                res = await invoke_local_tool(local_tools, call.name, call.arguments)
                if call.name == "search_local_pois" and "error" not in res:
                    key = f"{task.city}:{call.arguments.get('query', '')}"
                    searches[key] = [{"poi_id": p["poi_id"], "name": p["name"], "address": p.get("address", "")} for p in res.get("pois", [])]
                    observations.append(res)
                elif call.name == "get_local_poi_details" and "error" not in res and res.get("poi_id"):
                    details[res["poi_id"]] = {**res, "coordinate": {"lng": res["lng"], "lat": res["lat"]}, "source": "postgres"}
                    observations.append({"action": "get_local_poi_details", "summary": f"核对 {res['name']}"})
                return call, call.name, res, False
            if call.name == "search_nearby":
                keywords = str(call.arguments.get("keywords") or "").strip()
                if not keywords:
                    return call, call.name, {"error": "MISSING_KEYWORDS", "message": "请提供景点搜索关键词。"}, False
                raw_center = context.get("center")
                center = Coordinate(**raw_center) if raw_center else None
                tool_used = "search_nearby" if center else "lookup_poi"
                key = f"{center.to_amap() if center else task.city}:{keywords.casefold()}"
                reused = key in searches
                if not reused:
                    async with self.open_tools() as tools:
                        options = {} if task.city == "南京" else {"city": task.city}
                        hits = (
                            await tools.search_nearby(center, keywords, 3500, **options)
                            if center else await tools.lookup_poi(keywords, city=task.city)
                        )
                    searches[key] = [asdict(hit) for hit in hits[:12]]
                    observations.append({"action": tool_used, "summary": f"搜索 {keywords} 命中 {len(searches[key])} 条"})
                return call, tool_used, {"keywords": keywords, "count": len(searches[key]), "hits": searches[key]}, reused
            if call.name == "get_poi_details":
                pid = str(call.arguments.get("poi_id") or "").strip()
                found = {hit["poi_id"] for hits in searches.values() for hit in hits}
                if pid not in found:
                    return call, call.name, {"error": "UNKNOWN_POI_ID", "message": "景点详情只可查询本次搜索已发现的 ID。"}, False
                reused = pid in details
                if not reused:
                    async with self.open_tools() as tools:
                        detail = await tools.get_poi_details(pid)
                    details[pid] = asdict(detail) if detail.city.removesuffix("市") == task.city else {"name": detail.name, "unavailable": True}
                    observations.append({"action": "get_poi_details", "summary": f"读取 {details[pid]['name']}"})
                return call, "get_poi_details", details[pid], reused
            return call, call.name, {"error": "UNKNOWN_TOOL", "message": f"未知工具：{call.name}"}, False

        loop = await run_tool_loop(client, messages, openai_tools, run_one_call, state_view, task.step_limit, agent="attractions",
            context_builder=self.context_builder, context_args={"role": "attractions",
                "instruction": RESEARCH_PROMPT, "task_payload": pkg.layers["task"],
                "draft": context.get("draft"), "feedback": context.get("feedback"),
                "conversation": context.get("conversation"), "requirement_sources": context.get("requirement_sources", {}),
                "task_id": task.task_id})
        if loop.error:
            result = SpecialistResult.model_validate(self.result(state_view, status="upstream_unavailable", message=str(loop.error)))
        else:
            poi_ids, status_override, msg = None, None, (loop.content or "").strip()
            raw_json = msg.removeprefix("```json").removeprefix("```").removesuffix("```").strip() if msg.startswith("```") else msg
            try:
                parsed = ResearchDecision.model_validate_json(raw_json)
                if parsed.action == "ask":
                    status_override, msg = "needs_clarification", parsed.message or "请补充景点开放时间信息。"
                elif parsed.action == "finish":
                    poi_ids, msg = parsed.poi_ids or None, parsed.message or ""
            except ValueError:
                has_ready = any(not item.missing_fields for item in self.candidates(state_view))
                if loop.content is not None and not has_ready:
                    status_override, msg = "needs_clarification", "景点专家返回格式无效，请重试调查。"
            result = SpecialistResult.model_validate(self.result(state_view, status=status_override, message=msg or None, poi_ids=poi_ids))

        emit_progress(
            "agent_finished",
            f"景点调查 Agent 返回 {len(result.candidates)} 个候选及核实结果。",
            agent="attractions",
            task_id=task.task_id,
            parent_task_id=task.parent_task_id,
            status="error" if result.status == "upstream_unavailable" else "ok",
            candidates=[candidate.model_dump(mode="json") for candidate in result.candidates],
        )
        return result


    def catalog(self, city):
        if city not in self.catalogs:
            self.catalogs[city] = {item["poi_id"]: CatalogPoi.model_validate(item) for item in load_city_catalog(city, self.settings)["pois"]}
        return self.catalogs[city]

    def candidates(self, state):
        task = SpecialistTask.model_validate(state["task"])
        context = state["context"]
        supplied = {item["poi_id"]: item for item in context.get("candidates", [])}
        found = {hit["poi_id"]: hit for hits in state["searches"].values() for hit in hits}
        catalog = self.catalog(task.city)
        excluded = set(context.get("excluded_ids", [])) | set(context.get("affected_ids", []))
        rows = []
        for poi_id in dict.fromkeys([*supplied, *found]):
            detail = state["details"].get(poi_id, {})
            if poi_id in excluded or detail.get("unavailable"):
                continue
            offered = supplied.get(poi_id, {})
            poi = catalog.get(poi_id)
            if context.get("purpose") == "initial" and offered.get("coordinate"):
                poi = CatalogPoi.model_validate(offered)
            if poi is not None:
                verified = offered.get("verified", True) and poi.opening is not None
                if verified and task.dates:
                    verified = any(today.isoweekday() not in poi.opening.closed_weekdays and any(window.applies(today) for window in poi.opening.windows) for today in task.dates)
                indoors = context.get("requested_constraints", {})
                indoor_required = context.get("time_limits", {}).get("indoor_only") or indoors.get("indoor_only") or indoors.get("replacement_indoor_only")
                if indoor_required and poi_id not in context.get("original_ids", []) and poi.exposure != "indoor":
                    continue
                if (max_dur := context.get("max_duration_min")) and poi.visit_duration_min > max_dur and poi_id not in context.get("original_ids", []):
                    continue
                missing = [] if verified else ["开放日期和时间"]
                rows.append(CandidateEvidence(
                    poi_id=poi_id, name=poi.name, lng=poi.coordinate.lng, lat=poi.coordinate.lat, address=poi.address,
                    exposure=poi.exposure, opening=poi.opening.model_dump(mode="json") if verified else None,
                    visit_duration_min=poi.visit_duration_min, reason="依据已核对景点资料提供候选，具体访问时间交由排程校验。",
                    evidence=[Evidence(source=poi.opening.source_url, checked_on=poi.opening.checked_on, fields=["opening", "exposure", "location"])] if poi.opening else [],
                    missing_fields=missing,
                ))
            elif detail.get("coordinate"):
                point = detail["coordinate"]
                rows.append(CandidateEvidence(
                    poi_id=poi_id, name=detail["name"], address=detail.get("address", ""), lng=point["lng"], lat=point["lat"],
                    exposure="unknown", reason="地点已查到，开放日期和室内外属性仍需核实。",
                    evidence=[Evidence(source=detail.get("source", "mcp"), fields=["location", "address"])],
                    missing_fields=["开放日期和时间", "室内外属性"],
                ))
        return rows

    def result(self, state, *, status=None, message=None, poi_ids=None):
        candidates = self.candidates(state)
        context = state["context"]
        if poi_ids is not None:
            filtered = [item for item in candidates if item.poi_id in set(poi_ids)]
            if filtered:
                candidates = filtered
        elif context.get("purpose") == "initial" and len(candidates) > 6:
            must_names = [str(name).strip() for name in context.get("must_visit_names", []) if str(name).strip()]
            prefs = [str(pref).strip() for pref in context.get("preferences", []) if str(pref).strip()]
            catalog = self.catalog(state["task"]["city"])

            def priority(item: CandidateEvidence):
                poi = catalog.get(item.poi_id)
                is_must = any(name in item.name or item.name in name or (poi and any(name in a or a in name for a in poi.aliases)) for name in must_names)
                pref_hits = sum(1 for p in prefs if poi and any(p in tag or tag in p for tag in poi.interests))
                always_open = bool(poi and poi.opening and not poi.opening.closed_weekdays)
                return (0 if is_must else 1, 0 if not item.missing_fields else 1, 0 if always_open else 1, -pref_hits)

            candidates = sorted(candidates, key=priority)[:6]
        ready_ids = {item.poi_id for item in candidates if not item.missing_fields}
        if context.get("purpose") == "replan" and context.get("affected_ids"):
            ready_ids -= set(context.get("original_ids", []))
        missing = any(item.missing_fields for item in candidates)
        status = status or ("completed" if ready_ids else "needs_clarification" if missing else "no_results")
        return SpecialistResult(
            task_id=state["task"]["task_id"], role="attractions", purpose=context.get("purpose", ""),
            status=status, candidates=candidates, issues=[message] if message else [],
            searches=state["searches"], details=state["details"], trace=state["trace"], steps_used=state["steps"],
        ).model_dump(mode="json")
