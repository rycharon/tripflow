"""Resolve verified travel facts for the live main-Agent workflow.

初次规划业务服务：负责合并用户多轮补充的需求草稿、核对住宿与必去景点、
构建按日开放窗口与有向通勤矩阵，供主 Agent 生成草案并执行事实校验。
"""

import unicodedata
from datetime import date, timedelta
from dataclasses import dataclass
from decimal import Decimal

from backend.app.agents.planner.intent import IntentExtractor, IntentExtractionError
from backend.app.services.scheduling import MAX_STOPS_PER_DAY, DayProblem, Visit
from backend.app.schemas.trips import (
    SUPPORTED_CITIES, BudgetSummary, CatalogPoi, City, DayConstraints, Issue, PlanResult,
    ResolvedLodging, TransportMode, TripDraft, TripIntent, TripPlan, normalize_city,
)
from backend.app.integrations.amap import Coordinate, MapToolError, MapTools, PoiDetails
from backend.app.storage.catalog import load_city_catalog
from backend.app.services.travel_times import TravelCache, travel_matrix

ACTIVE_LIMITS = {"relaxed": 360, "moderate": 480, "intensive": 540}
LOCAL_EXPENSES = ("tickets", "local_transport", "meals")
TRIP_EXPENSES = (*LOCAL_EXPENSES, "lodging", "intercity")


def _label(value: str) -> str:
    return unicodedata.normalize("NFKC", value).casefold().strip()


def merge_draft(previous: TripDraft, patch: TripDraft) -> TripDraft:
    """将本轮提取的需求补丁合并到已有草稿；若更换住宿名称则清除旧住宿地址以便重新解析。"""
    values = previous.model_dump()
    if patch.lodging is not None and _label(patch.lodging) != _label(previous.lodging or ""):
        values["lodging_address"] = None
    values.update(patch.model_dump(exclude_none=True))
    return TripDraft.model_validate(values)


def summarize_budget(draft: TripDraft) -> BudgetSummary:
    """按 local / trip 预算口径分别汇总已知花费、估算花费和待补充费用项。"""
    scope = LOCAL_EXPENSES if draft.budget_scope == "local" else TRIP_EXPENSES
    expenses = [expense for expense in draft.expenses or [] if expense.category in scope]
    known = sum((item.amount for item in expenses if not item.estimated), Decimal("0"))
    estimated = sum((item.amount for item in expenses if item.estimated), Decimal("0"))
    missing = [category for category in scope if all(item.category != category for item in expenses)]
    return BudgetSummary(
        limit=draft.budget_limit, items=expenses, known_total=known, estimated_total=estimated, missing_items=missing,
        known_over_limit=draft.budget_limit is not None and draft.budget_scope is not None
        and known > draft.budget_limit,
        needs_confirmation=bool(missing or any(item.estimated for item in expenses)
                                or draft.budget_scope is None),
    )


class ClarificationNeeded(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass
class PreparedTrip:
    intent: TripIntent
    problems: list[DayProblem]
    candidates: list[CatalogPoi]


class PlanningFacts:
    """Resolve verified planning facts; the main Agent owns day allocation and stop order."""

    def __init__(self, tools: MapTools, travel_cache: TravelCache | None = None, settings=None, *, city: City | None = None):
        self.tools = tools
        self.travel_cache = {} if travel_cache is None else travel_cache
        cities = (city,) if city else SUPPORTED_CITIES
        self.catalogs = {
            city: [CatalogPoi.model_validate(item) for item in load_city_catalog(city, settings)["pois"]]
            for city in cities
        }
    @staticmethod
    def _missing_inputs(draft: TripDraft) -> list[Issue]:
        issues = []
        city = normalize_city(draft.destination)
        if city is None:
            issues.append(Issue(code="destination", message="请选择南京或苏州作为目的地。"))
        if draft.start_date is None:
            issues.append(Issue(code="start_date", message="哪一天出发？请给出包含年份的日期。"))
        if draft.days not in (2, 3):
            issues.append(Issue(code="days", message="计划玩两天还是三天？"))
        if draft.lodging is None:
            issues.append(Issue(code="lodging", message="请提供目的地的酒店名称或明确的住宿位置。"))
        return issues

    async def _resolve_place(self, name: str, kind: str, city: City, address: str | None = None) -> PoiDetails:
        hits = await self.tools.lookup_poi(name) if city == "南京" else await self.tools.lookup_poi(name, city=city)
        exact = [hit for hit in hits if _label(hit.name) == _label(name)]
        if address:
            exact = [hit for hit in exact if _label(address) in _label(hit.address)]
        unique = {hit.poi_id: hit for hit in exact}
        if len(unique) == 1:
            place = await self.tools.get_poi_details(next(iter(unique)))
            if normalize_city(place.city) == city:
                return place
        suggested = "、".join(
            f"{hit.name}（{hit.address}）" if hit.address else hit.name for hit in hits[:3]
        )
        hint = f"可参考：{suggested}。" if suggested else ""
        raise ClarificationNeeded(
            "ambiguous_place", f"无法确认{kind}「{name}」。请提供准确名称和地址。{hint}"
        )

    async def _resolve_required(
        self, draft: TripDraft, dates: list[date], city: City,
    ) -> tuple[list[CatalogPoi], list[str]]:
        catalog = self.catalogs[city]
        candidates = {poi.poi_id: poi for poi in catalog}
        required = {}
        for name in draft.must_visit_names or []:
            key = _label(name)
            matches = [poi for poi in catalog if key in {_label(item) for item in (poi.name, *poi.aliases)}]
            if len(matches) > 1:
                raise ClarificationNeeded("ambiguous_poi", f"「{name}」对应多个景点，请提供完整名称。")
            if matches:
                poi = matches[0]
            else:
                detail = await self._resolve_place(name, "必去景点", city)
                poi = candidates.get(detail.poi_id)
                if poi is None:
                    poi = CatalogPoi(
                        poi_id=detail.poi_id, name=detail.name, address=detail.address,
                        aliases=[name], coordinate=detail.coordinate, exposure="unknown",
                        visit_duration_min=60, duration_source="default_estimate",
                        location_source=detail.source, reported_hours=detail.opening_hours_text,
                    )
            if poi.opening is None and not any(
                item.date in dates and _label(item.poi_name) in {
                    _label(alias) for alias in (poi.name, *poi.aliases, name)
                }
                for item in draft.confirmed_openings or []
            ):
                hint = (
                    f"高德返回的原始时间为「{poi.reported_hours}」，仍需核对具体日期。"
                    if poi.reported_hours else "地图详情没有提供营业时间。"
                )
                raise ClarificationNeeded(
                    "unverified_opening",
                    f"「{poi.name}」的营业时间待核实。{hint}请明确可用日期、开放和闭馆时间，或调整必去要求。"
                )
            candidates[poi.poi_id] = poi
            required[poi.poi_id] = None
        return list(candidates.values()), list(required)

    def _day_problems(
        self, dates: list[date], candidates: list[CatalogPoi], draft: TripDraft, city: City
    ) -> list[DayProblem]:
        constraints = DayConstraints(active_limit_min=ACTIVE_LIMITS[draft.pace or "moderate"])
        problems = []
        for index, today in enumerate(dates, start=1):
            visits = {}
            for poi in candidates:
                if poi.opening is None:
                    names = {_label(name) for name in (poi.name, *poi.aliases)}
                    windows = tuple(window for window in draft.confirmed_openings or []
                                    if window.date == today and _label(window.poi_name) in names)
                    source = "user_confirmed"
                else:
                    if today.isoweekday() in poi.opening.closed_weekdays:
                        continue
                    windows = tuple(window for window in poi.opening.windows if window.applies(today))
                    source = poi.opening.source_url
                if windows:
                    visits[poi.poi_id] = Visit(poi, windows, source)
            problems.append(DayProblem(index, today, constraints, visits))
        return problems

    async def _matrix(self, candidates: list[CatalogPoi], lodging: PoiDetails, city: City, mode: TransportMode):
        points: dict[str, Coordinate] = {lodging.poi_id: lodging.coordinate}
        points.update({poi.poi_id: poi.coordinate for poi in candidates})
        matrix, _ = await travel_matrix(self.tools, points, self.travel_cache, city=city, mode=mode)
        return matrix

    async def prepare(self, draft: TripDraft, *, candidate_ids=None, lodging_candidate=None) -> PreparedTrip | PlanResult:
        """Resolve constraints and verified POIs without generating an itinerary."""
        missing = self._missing_inputs(draft)
        if missing:
            return PlanResult(status="needs_clarification", draft=draft, issues=missing)
        city = normalize_city(draft.destination)
        assert city and draft.start_date and draft.days
        dates = [draft.start_date + timedelta(days=i) for i in range(draft.days)]
        try:
            lodging = lodging_candidate or await self._resolve_place(draft.lodging, "住宿位置", city, draft.lodging_address)
            candidates, must_ids = await self._resolve_required(draft, dates, city)
            if candidate_ids is not None:
                allowed = {*candidate_ids, *must_ids}
                candidates = [poi for poi in candidates if poi.poi_id in allowed]
            if len(must_ids) > draft.days * MAX_STOPS_PER_DAY:
                return PlanResult(status="no_feasible_plan", draft=draft,
                    issues=[Issue(code="required_capacity", message="必去景点数量超过每日容量，请减少必去要求。")])
            problems = self._day_problems(dates, candidates, draft, city)
            available = {pid for day in problems for pid in day.visits}
            if missing_required := [poi.name for poi in candidates if poi.poi_id in must_ids and poi.poi_id not in available]:
                return PlanResult(status="no_feasible_plan", draft=draft,
                    issues=[Issue(code="required_closed", message=f"必去景点「{'、'.join(missing_required)}」在所选日期没有可用开放窗口。")])
        except ClarificationNeeded as error:
            return PlanResult(status="needs_clarification", draft=draft,
                issues=[Issue(code=error.code, message=str(error))])
        except MapToolError as error:
            return PlanResult(status="upstream_unavailable", draft=draft,
                issues=[Issue(code=error.code, message=f"地点或通勤数据暂不可用。{error}")])
        intent = TripIntent(destination=city, start_date=draft.start_date, days=draft.days,
            transport_mode=draft.transport_mode or "driving",
            lodging=ResolvedLodging(poi_id=lodging.poi_id, name=lodging.name,
                lng=lodging.coordinate.lng, lat=lodging.coordinate.lat, source=lodging.source),
            must_visit_poi_ids=must_ids, preferences=draft.preferences or [],
            pace=draft.pace or "moderate", budget_limit=draft.budget_limit, budget_scope=draft.budget_scope)
        return PreparedTrip(intent, problems, [poi for poi in candidates if poi.poi_id in available])
