"""Direct in-process LangChain tools (replacing in-process MCP server overhead).

外部服务（高德地图 `backend/app/integrations/amap.py`）继续使用标准 MCP 客户端；
同进程内的本地能力（PostgreSQL 景点/住宿检索、天气预报、单日排程校验、预算核算）直接作为原生 Python Tools 注册与调用。
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

from langchain_core.tools import StructuredTool, tool
from langchain_core.utils.function_calling import convert_to_openai_tool
from pydantic import ValidationError

from backend.app.core.config import Settings
from backend.app.integrations.amap import Coordinate
from backend.app.integrations.weather import amap_forecast
from backend.app.schemas.trips import DayConstraints, Expense, TripDraft, normalize_city
from backend.app.services.planning import summarize_budget
from backend.app.services.scheduling import DayProblem, Visit
from backend.app.services.validation import validate_day
from backend.app.schemas.itineraries import DraftDay
from backend.app.services.travel_times import travel_matrix
from backend.app.storage.catalog import CatalogStore


async def fetch_weather_forecast(
    city: str,
    dates: list[str],
    *,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Direct helper + underlying implementation for get_weather_forecast tool."""
    active = settings or Settings.from_env()
    normalized = normalize_city(city)
    if normalized is None:
        return {"error": "UNSUPPORTED_CITY", "message": f"暂不支持城市「{city}」，请使用南京或苏州。"}
    if not active.amap_key:
        return {"error": "WEATHER_UNAVAILABLE", "message": "未配置 AMAP_API_KEY，无法查询真实天气。"}
    try:
        published, table = await amap_forecast(normalized, active.amap_key, active.direct)
    except Exception as error:
        return {"error": "WEATHER_UNAVAILABLE", "message": f"天气预报查询失败：{type(error).__name__}"}
    days = []
    for d in dates:
        day_w, night_w = table.get(d, (None, None))
        days.append({
            "date": d,
            "day_weather": day_w,
            "night_weather": night_w,
            "needs_indoor_attention": any(m in (day_w or "") for m in ("雨", "雷", "雪", "冰雹", "台风")),
        })
    return {"city": normalized, "source": "amap", "published_at": published, "days": days}


def build_local_tools(settings: Settings | None = None) -> dict[str, StructuredTool]:
    """Build direct local StructuredTools backed by PostgreSQL CatalogStore and deterministic services."""
    active = settings or Settings.from_env()
    store = CatalogStore(active)

    @tool
    def search_local_pois(city: str, query: str = "", exposure: str = "", limit: int = 12) -> dict[str, Any]:
        """按城市（南京/苏州）、关键词和室内外属性检索本地 PostgreSQL 景点目录。"""
        normalized = normalize_city(city)
        if normalized is None:
            return {"error": "UNSUPPORTED_CITY", "message": f"暂不支持城市「{city}」，请使用南京或苏州。"}
        exp = exposure.strip() or None
        if exp and exp not in ("indoor", "outdoor", "mixed", "unknown"):
            return {"error": "INVALID_EXPOSURE", "message": "exposure 仅支持 indoor、outdoor、mixed。"}
        hits = store.search_pois(normalized, query, exposure=exp, limit=max(1, min(limit, 20)))
        return {"city": normalized, "count": len(hits), "pois": hits}

    @tool
    def get_local_poi_details(poi_id: str) -> dict[str, Any]:
        """根据 poi_id 从本地 PostgreSQL 景点库读取名称、坐标、室内外属性与核实过的开放窗口。"""
        poi = store.get_poi(poi_id.strip())
        if poi is None:
            return {"error": "POI_NOT_FOUND", "message": f"找不到 poi_id={poi_id}，请先调用搜索工具确认 ID。"}
        return poi

    @tool
    def get_lodging_catalog(city: str, area: str = "") -> dict[str, Any]:
        """查询指定城市（南京/苏州）的参考住宿目录与商圈说明（可按商圈关键词过滤）。"""
        normalized = normalize_city(city)
        if normalized is None:
            return {"error": "UNSUPPORTED_CITY", "message": f"暂不支持城市「{city}」，请使用南京或苏州。"}
        options = store.city_lodging_options(normalized, area)
        return {"city": normalized, "count": len(options), "lodging": options}

    @tool
    async def get_weather_forecast(city: str, dates: list[str]) -> dict[str, Any]:
        """按需获取指定城市在行程日期内的天气预报及降雨/恶劣天气提示。"""
        return await fetch_weather_forecast(city, dates, settings=active)

    @tool
    async def validate_day_itinerary(
        city: str,
        date_str: str,
        proposed_day: dict[str, Any],
        lodging_id: str,
        start_at: str = "09:00",
        return_by: str = "18:00",
        indoor_only: bool = False,
        transport_mode: str = "driving",
    ) -> dict[str, Any]:
        """只校验 Agent 提出的访问顺序，推演到离时刻并返回冲突，不重新排序或选择景点。"""
        proposal = DraftDay.model_validate(proposed_day)
        poi_ids = list(proposal.stops)
        normalized = normalize_city(city)
        if normalized is None:
            return {"error": "UNSUPPORTED_CITY", "message": f"暂不支持城市「{city}」。"}
        try:
            today = date.fromisoformat(date_str)
        except ValueError:
            return {"error": "INVALID_DATE", "message": "date_str 必须为 YYYY-MM-DD 格式。"}
        catalog = {poi.poi_id: poi for poi in store.city_catalog(normalized)}
        visits: dict[str, Visit] = {}
        for pid in poi_ids:
            poi = catalog.get(pid)
            if poi is None or poi.opening is None:
                return {"error": "UNVERIFIED_POI", "message": f"景点 {pid} 缺少核实过的开放窗口。"}
            if today.isoweekday() in poi.opening.closed_weekdays:
                return {"feasible": False, "reason": "closed_on_date", "message": f"{poi.name} 在 {date_str} 闭馆。"}
            windows = tuple(w for w in poi.opening.windows if w.applies(today))
            if not windows:
                return {"feasible": False, "reason": "no_opening_window", "message": f"{poi.name} 在 {date_str} 无可用窗口。"}
            visits[pid] = Visit(poi, windows, poi.opening.source_url)
        from backend.app.integrations.maps import maps_for
        async with maps_for(active)() as tools:
            lodging = await tools.get_poi_details(lodging_id)
            if normalize_city(lodging.city) != normalized:
                return {"error": "WRONG_LODGING_CITY", "message": "住宿地点不在目标城市。"}
            points = {lodging_id: lodging.coordinate, **{pid: visits[pid].poi.coordinate for pid in poi_ids}}
            matrix, _ = await travel_matrix(tools, points, {}, city=normalized, mode=transport_mode)
        home_id = lodging_id
        constraints = DayConstraints(
            start_at=start_at, return_by=return_by, indoor_only=indoor_only, active_limit_min=480
        )
        problem = DayProblem(proposal.day_index, today, constraints, visits)
        checked = validate_day(problem, proposal, home_id, matrix)
        return {"feasible": checked.valid, "conflicts": [c.model_dump(mode="json") for c in checked.conflicts],
            "plan": checked.days[0].model_dump(mode="json") if checked.valid else None}

    @tool
    def check_trip_budget(
        expenses: list[dict[str, Any]],
        budget_limit: float | None = None,
        budget_scope: str | None = None,
    ) -> dict[str, Any]:
        """根据费用明细与预算上限核算已知费用、估算费用、缺失类目和是否超限。"""
        try:
            parsed = [Expense.model_validate(item) for item in expenses]
            draft = TripDraft(
                expenses=parsed,
                budget_limit=Decimal(str(budget_limit)) if budget_limit is not None else None,
                budget_scope=budget_scope,
            )
            return summarize_budget(draft).model_dump(mode="json")
        except Exception as error:
            return {"error": "INVALID_BUDGET_INPUT", "message": str(error)}

    all_tools = (
        search_local_pois,
        get_local_poi_details,
        get_lodging_catalog,
        get_weather_forecast,
        validate_day_itinerary,
        check_trip_budget,
    )
    return {t.name: t for t in all_tools}


def tools_to_openai(
    tool_map: dict[str, StructuredTool],
    *,
    allowed_names: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Convert selected local StructuredTools into OpenAI function-calling schemas."""
    schemas: list[dict[str, Any]] = []
    for name, item in tool_map.items():
        if allowed_names is not None and name not in allowed_names:
            continue
        schemas.append(convert_to_openai_tool(item))
    return schemas


async def invoke_local_tool(
    tool_map: dict[str, StructuredTool],
    name: str,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    """Execute one local StructuredTool directly, normalizing errors for LLM self-correction."""
    target = tool_map.get(name)
    if target is None:
        return {"error": "UNKNOWN_TOOL", "message": f"未知工具：{name}"}
    try:
        result = await target.ainvoke(arguments)
    except ValidationError as error:
        return {"error": "INVALID_ARGUMENTS", "message": f"参数校验失败：{error}"}
    except Exception as error:
        return {"error": "TOOL_EXECUTION_ERROR", "message": str(error)}
    return result if isinstance(result, dict) else {"result": result}
