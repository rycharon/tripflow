"""Initial planning orchestration shared by live and offline callers."""

import unicodedata
from datetime import date, timedelta
from decimal import Decimal

from backend.app.agents.planner.intent import IntentExtractor, IntentExtractionError
from backend.app.services.scheduling import MAX_STOPS_PER_DAY, DayProblem, Visit, allocate_days, solve_day
from backend.app.schemas.trips import (
    SUPPORTED_CITIES, BudgetSummary, CatalogPoi, City, DayConstraints, Issue, PlanResult,
    ResolvedLodging, TransportMode, TripDraft, TripIntent, TripPlan, normalize_city,
)
from backend.app.integrations.amap import Coordinate, MapToolError, MapTools, PoiDetails
from backend.app.integrations.fixture import load_city_catalog, load_city_fixture
from backend.app.services.travel_times import TravelCache, travel_matrix

ACTIVE_LIMITS = {"relaxed": 360, "moderate": 480, "intensive": 540}
LOCAL_EXPENSES = ("tickets", "local_transport", "meals")
TRIP_EXPENSES = (*LOCAL_EXPENSES, "lodging", "intercity")


def _label(value: str) -> str:
    return unicodedata.normalize("NFKC", value).casefold().strip()


def merge_draft(previous: TripDraft, patch: TripDraft) -> TripDraft:
    values = previous.model_dump()
    if patch.lodging is not None and _label(patch.lodging) != _label(previous.lodging or ""):
        values["lodging_address"] = None
    values.update(patch.model_dump(exclude_none=True))
    return TripDraft.model_validate(values)


def summarize_budget(draft: TripDraft) -> BudgetSummary:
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


class TripPlanner:
    def __init__(self, tools: MapTools, travel_cache: TravelCache | None = None):
        self.tools = tools
        self.travel_cache = {} if travel_cache is None else travel_cache
        self.catalogs = {
            city: [CatalogPoi.model_validate(item) for item in load_city_catalog(city)["pois"]]
            for city in SUPPORTED_CITIES
        }
        fixtures = {
            city: load_city_fixture(city) if tools.source == "fixture" else {}
            for city in SUPPORTED_CITIES
        }
        self.city_overrides = {city: sample.get("opening_overrides", {}) for city, sample in fixtures.items()}
        self.replan_only = {city: set(sample.get("replan_only_candidate_ids", [])) for city, sample in fixtures.items()}
        self.overrides = self.city_overrides["南京"]

    async def from_message(
        self, message: str, extractor: IntentExtractor, draft: TripDraft | None = None
    ) -> PlanResult:
        current = draft or TripDraft()
        try:
            patch = await extractor.extract(message, current)
        except IntentExtractionError as error:
            return PlanResult(status="upstream_unavailable", draft=current,
                              issues=[Issue(code=error.code, message=str(error))])
        return await self.plan(merge_draft(current, patch))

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
        candidates = {poi.poi_id: poi for poi in catalog if poi.poi_id not in self.replan_only[city]}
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
        overrides = self.city_overrides[city]
        for index, today in enumerate(dates, start=1):
            visits = {}
            for poi in candidates:
                if overrides.get(today.isoformat(), {}).get(poi.poi_id) == "closed":
                    continue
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

    async def plan(self, draft: TripDraft, *, candidate_ids=None, lodging_candidate=None) -> PlanResult:
        missing = self._missing_inputs(draft)
        if missing:
            return PlanResult(status="needs_clarification", draft=draft, issues=missing)

        city = normalize_city(draft.destination)
        mode = draft.transport_mode or "driving"
        assert city and draft.start_date and draft.lodging and draft.days in (2, 3)
        dates = [draft.start_date + timedelta(days=offset) for offset in range(draft.days)]
        try:
            lodging = lodging_candidate or await self._resolve_place(draft.lodging, "住宿位置", city, draft.lodging_address)
            candidates, must_ids = await self._resolve_required(draft, dates, city)
            if candidate_ids is not None:
                allowed = {*candidate_ids, *must_ids}
                candidates = [poi for poi in candidates if poi.poi_id in allowed]
            capacity = draft.days * MAX_STOPS_PER_DAY
            if len(must_ids) > capacity:
                return PlanResult(
                    status="no_feasible_plan", draft=draft,
                    issues=[Issue(code="required_capacity",
                                  message=f"{draft.days} 天最多安排 {capacity} 个景点。请减少必去景点。")],
                )
            problems = self._day_problems(dates, candidates, draft, city)
            available = {poi_id for day in problems for poi_id in day.visits}
            missing_required = [poi.name for poi in candidates
                                if poi.poi_id in must_ids and poi.poi_id not in available]
            if missing_required:
                return PlanResult(
                    status="no_feasible_plan", draft=draft,
                    issues=[Issue(code="required_closed",
                                  message=f"必去景点「{'、'.join(missing_required)}」在所选日期没有可用开放窗口。")],
                )
            candidates = [poi for poi in candidates if poi.poi_id in available]
            matrix = await self._matrix(candidates, lodging, city, mode)
        except ClarificationNeeded as error:
            return PlanResult(status="needs_clarification", draft=draft,
                              issues=[Issue(code=error.code, message=str(error))])
        except MapToolError as error:
            return PlanResult(status="upstream_unavailable", draft=draft,
                              issues=[Issue(code=error.code, message=f"地点或通勤数据暂不可用。{error}")])

        days = allocate_days(problems, candidates, must_ids, draft.preferences or [], lodging.poi_id, matrix)
        if days is None or not any(day.stops for day in days):
            candidates_by_id = {poi.poi_id: poi for poi in candidates}
            blockers = []
            for poi_id in must_ids:
                outcomes = [solve_day(day, [poi_id], lodging.poi_id, matrix)
                            for day in problems if poi_id in day.visits]
                if outcomes and all(outcome.plan is None for outcome in outcomes):
                    codes = {"opening_window_conflict": "完整停留无法放入开放窗口",
                             "return_time_conflict": "返程超过当天时限",
                             "missing_travel_time": "当前出行方式没有可用的往返路线",
                             "active_limit_conflict": "停留和通勤超过每日活动上限"}
                    reason = "、".join(sorted({codes.get(outcome.reason, "时间或通勤约束冲突")
                                              for outcome in outcomes}))
                    blockers.append(f"{candidates_by_id[poi_id].name}：{reason}")
            description = "。".join(blockers) if blockers else "当前景点无法共同满足营业时段、往返交通或每日时长约束。"
            return PlanResult(status="no_feasible_plan", draft=draft,
                              issues=[Issue(code="schedule_conflict", message=description)])

        budget = summarize_budget(draft)
        issues = [Issue(code="check_date_exceptions", message="开放时间依据常规资料，节假日及临时调整需另行核实。")]
        if budget.known_over_limit:
            issues.append(Issue(code="known_over_budget", message="已知费用已超过所选范围的预算上限。"))
        if any(not day.stops for day in days):
            issues.append(Issue(code="empty_day", message="部分日期缺少符合营业时间和通勤约束的景点。"))
        intent = TripIntent(
            destination=city, start_date=draft.start_date, days=draft.days, transport_mode=mode,
            lodging=ResolvedLodging(poi_id=lodging.poi_id, name=lodging.name, lng=lodging.coordinate.lng,
                                    lat=lodging.coordinate.lat, source=lodging.source),
            must_visit_poi_ids=must_ids, preferences=draft.preferences or [],
            pace=draft.pace or "moderate", budget_limit=draft.budget_limit, budget_scope=draft.budget_scope,
        )
        return PlanResult(status="completed", draft=draft, trip=TripPlan(intent=intent, days=days, budget=budget),
                          issues=issues)
