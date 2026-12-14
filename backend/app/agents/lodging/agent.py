"""Investigate lodging options using direct local tools + external map MCP."""

from __future__ import annotations

from dataclasses import asdict
import json
from math import cos, hypot, radians
from time import perf_counter
from typing import Any, Literal
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict, Field

from backend.app.agents.tool_loop import record_step, run_tool_loop
from backend.app.context.builder import ContextBuilder
from backend.app.core.config import Settings
from backend.app.integrations.amap import Coordinate, MapToolError
from backend.app.integrations.llm import IntentExtractionError, ToolCallRequest
from backend.app.schemas.agents import CandidateEvidence, Evidence, SpecialistResult, SpecialistTask
from backend.app.services.progress import emit_progress
from backend.app.tools.local import build_local_tools, invoke_local_tool, tools_to_openai

PROMPT = """你是 TripFlow 的住宿推荐 Agent。主 Agent 会交给你住宿调查任务。
你可以通过本地住宿目录工具（get_lodging_catalog）和地图地点工具（search_lodging_pois、get_lodging_details）查询酒店并核对位置。
支持单轮并行调用多个工具；若工具参数报错请自主修正后重试。
完成调查后只输出 JSON：{"action": "finish", "poi_ids": ["..."], "message": "..."}
或缺少必要住宿信息时输出：{"action": "ask", "message": "..."}。
不要编造房价、星级或可订状态，房价和房态统一标为待官方渠道核实。"""


class LodgingDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["search", "get_poi_details", "finish", "ask"]
    query: str | None = Field(default=None, min_length=1, max_length=80)
    poi_id: str | None = None
    poi_ids: list[str] = Field(default_factory=list, max_length=3)
    message: str | None = Field(default=None, max_length=300)


def _is_lodging(name: str) -> bool:
    return any(word in name for word in ("酒店", "宾馆", "旅馆", "民宿", "客栈", "青旅", "公寓", "度假村"))


def _distance_to_attractions(detail: dict, context: dict) -> float | None:
    origin = Coordinate(**detail["coordinate"])
    distances = []
    for attraction in context.get("attraction_candidates", []):
        try:
            target = Coordinate(attraction["lng"], attraction["lat"])
        except (KeyError, TypeError, ValueError):
            continue
        latitude = radians((origin.lat + target.lat) / 2)
        distances.append(111.195 * hypot((origin.lng - target.lng) * cos(latitude), origin.lat - target.lat))
    return sum(distances) / len(distances) if distances else None


class LodgingAgent:
    """Lodging researcher using the configured live model and map tools."""

    def __init__(self, open_tools, client, settings: Settings | None = None):
        self.open_tools = open_tools
        if client is None:
            raise ValueError("A live model client is required")
        self.client = client
        self.settings = settings
        self.context_builder = ContextBuilder.from_settings(settings)

    async def recommend(self, task: SpecialistTask, context: dict) -> SpecialistResult:
        if task.role != "lodging":
            raise ValueError("LodgingAgent requires a lodging task")
        emit_progress("agent_started", "住宿推荐 Agent 开始调查住宿位置与资料。",
                      agent="lodging", task_id=task.task_id, parent_task_id=task.parent_task_id)
        searches: dict[str, Any] = {}
        details: dict[str, Any] = {}
        observations: list[dict[str, Any]] = []
        trace: list[dict[str, Any]] = []
        steps = 0
        state_view: dict[str, Any] = {
            "task": task.model_dump(mode="json"),
            "context": context,
            "steps": 0,
            "searches": searches,
            "details": details,
            "trace": trace,
        }
        client = self.client
        pkg = self.context_builder.build(
            role="lodging",
            instruction=PROMPT,
            conversation=context.get("conversation"),
            requirement_sources=context.get("requirement_sources", {}),
            observations=observations,
            task_payload={"task": state_view["task"], "context": {k: v for k, v in context.items()
                if k not in ("conversation", "draft", "requirement_sources", "requirements")}},
            task_id=task.task_id,
        )
        messages: list[dict[str, Any]] = list(pkg.messages)
        result: SpecialistResult | None = None

        local_tools = build_local_tools(self.settings)
        openai_tools = tools_to_openai(local_tools, allowed_names={"get_lodging_catalog"})
        openai_tools.extend([
            {
                "type": "function",
                "function": {
                    "name": "search_lodging_pois",
                    "description": "按关键词搜索城市内的酒店或民宿 POI（live 模式调用高德外部 MCP）。",
                    "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "get_lodging_details",
                    "description": "查询已搜到的酒店 POI 坐标与城市详情（live 模式调用高德外部 MCP）。",
                    "parameters": {"type": "object", "properties": {"poi_id": {"type": "string"}}, "required": ["poi_id"]},
                },
            },
        ])

        async def run_one_call(call: ToolCallRequest) -> tuple[ToolCallRequest, str, dict[str, Any], bool]:
            if call.parse_error:
                return call, call.name, {"error": "INVALID_ARGUMENTS", "message": f"JSON 解析错误：{call.parse_error}"}, False
            if call.name == "get_lodging_catalog":
                return call, call.name, await invoke_local_tool(local_tools, "get_lodging_catalog", call.arguments), False
            if call.name == "search_lodging_pois":
                query = str(call.arguments.get("query") or "").strip()
                if not query:
                    return call, "lookup_poi", {"error": "MISSING_QUERY", "message": "query 不能为空，请传入如“酒店”。"}, False
                async with self.open_tools() as tools:
                    hits = await tools.lookup_poi(query, task.city)
                rows = [asdict(hit) for hit in hits if _is_lodging(hit.name)][:6]
                searches[query] = rows
                return call, "lookup_poi", {"query": query, "count": len(rows), "hits": rows}, False
            if call.name == "get_lodging_details":
                pid = str(call.arguments.get("poi_id") or "").strip()
                found = {item["poi_id"] for group in searches.values() for item in group}
                if pid not in found:
                    return call, "get_poi_details", {"error": "UNKNOWN_POI_ID", "message": "请先调用 search_lodging_pois 获取 poi_id。"}, False
                async with self.open_tools() as tools:
                    detail = await tools.get_poi_details(pid)
                unavailable = detail.city.removesuffix("市") != task.city or not _is_lodging(detail.name)
                details[pid] = {**asdict(detail), "unavailable": unavailable}
                return call, "get_poi_details", details[pid], False
            return call, call.name, {"error": "UNKNOWN_TOOL", "message": f"未知工具：{call.name}"}, False

        loop = await run_tool_loop(client, messages, openai_tools, run_one_call, state_view, task.step_limit, agent="lodging",
            context_builder=self.context_builder, context_args={"role": "lodging",
                "instruction": PROMPT, "task_payload": pkg.layers["task"],
                "draft": context.get("draft"), "feedback": context.get("feedback"),
                "conversation": context.get("conversation"), "requirement_sources": context.get("requirement_sources", {}),
                "task_id": task.task_id})
        if loop.error:
            result = SpecialistResult.model_validate(self._build_result(state_view, "upstream_unavailable", [str(loop.error)]))
        else:
            verified = self.verified(state_view)
            selected = None
            status = "completed" if verified else "no_results"
            issues = [] if verified else ["本轮没有查到可核实的住宿，请补充区域或酒店名称。"]
            if loop.content is not None:
                raw_json = loop.content.strip()
                if raw_json.startswith("```"):
                    raw_json = raw_json.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
                try:
                    parsed = LodgingDecision.model_validate_json(raw_json)
                    if parsed.action == "ask":
                        status, issues = "needs_clarification", [parsed.message or "请补充住宿要求。"]
                    elif parsed.action == "finish":
                        selected = [pid for pid in parsed.poi_ids if pid in verified]
                        status = "completed" if selected else "no_results"
                except ValueError:
                    if not verified:
                        status, issues = "needs_clarification", ["住宿专家返回格式无效，请重试调查。"]
            result = SpecialistResult.model_validate(self._build_result(state_view, status, issues, selected))

        emit_progress(
            "agent_finished",
            f"住宿推荐 Agent 返回 {len(result.candidates)} 个候选及核实结果。",
            agent="lodging",
            task_id=task.task_id,
            parent_task_id=task.parent_task_id,
            status="error" if result.status == "upstream_unavailable" else "ok",
            candidates=[candidate.model_dump(mode="json") for candidate in result.candidates],
        )
        return result


    @staticmethod
    def verified(state):
        return {poi_id: detail for poi_id, detail in state["details"].items() if not detail.get("unavailable")}

    def _build_result(self, state, status, issues=None, selected=None) -> dict:
        verified = self.verified(state)
        ids = list(verified)[:3] if selected is None else selected
        candidates = []
        for poi_id in ids:
            detail = verified[poi_id]
            point = detail["coordinate"]
            reason = f"已核对{state['task']['city']}的住宿地点与坐标。"
            distance = _distance_to_attractions(detail, state["context"])
            if distance is not None:
                reason += f"距本轮候选景点的平均直线距离约 {distance:.1f} 公里，实际通勤由排程器核算。"
            reason += "房价、房型与余量待官方渠道核实。"
            source = f"https://www.amap.com/place/{quote(poi_id, safe='')}" if detail["source"] == "amap" else detail["source"]
            candidates.append(CandidateEvidence(
                poi_id=poi_id, name=detail["name"], lng=point["lng"], lat=point["lat"], address=detail["address"],
                reason=reason, evidence=[Evidence(source=source, fields=["name", "address", "city", "coordinate"])],
                missing_fields=["price", "availability"],
            ))
        return SpecialistResult(
            task_id=state["task"]["task_id"], role="lodging", purpose=state["context"].get("purpose", "initial"),
            status=status, candidates=candidates, issues=issues or [],
            steps_used=state["steps"], trace=state["trace"], searches=state["searches"], details=state["details"],
        ).model_dump(mode="json")
