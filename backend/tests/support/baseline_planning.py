"""Offline reference generator; never imported by the production workflow."""

from datetime import timedelta
from backend.app.agents.planner.intent import IntentExtractor, IntentExtractionError
from backend.app.integrations.amap import MapToolError
from backend.app.schemas.trips import PlanResult, TripDraft, Issue, TripIntent, TripPlan, ResolvedLodging, normalize_city
from backend.app.services.planning import PlanningFacts, ClarificationNeeded, merge_draft, summarize_budget
from backend.tests.support.baseline_scheduling import MAX_STOPS_PER_DAY, allocate_days, solve_day


class TripPlanner(PlanningFacts):
    def __init__(self, tools, travel_cache=None, settings=None):
        from backend.tests.pg_test import test_settings, ensure_test_catalog
        from backend.tests.support.fixtures import load_city_fixture
        from backend.app.schemas.trips import SUPPORTED_CITIES
        settings = settings or test_settings()
        ensure_test_catalog(settings)
        super().__init__(tools, travel_cache, settings)
        self.city_overrides = {city: load_city_fixture(city)["opening_overrides"] for city in SUPPORTED_CITIES}
        self.overrides = self.city_overrides["南京"]
        self.replan_only = {city: set(load_city_fixture(city).get("replan_only_candidate_ids", [])) for city in SUPPORTED_CITIES}

    async def _resolve_required(self, draft, dates, city):
        candidates, required = await super()._resolve_required(draft, dates, city)
        return [p for p in candidates if p.poi_id not in self.replan_only[city] or p.poi_id in required], required

    def _day_problems(self, dates, candidates, draft, city):
        from dataclasses import replace
        return [replace(day, visits={pid: visit for pid, visit in day.visits.items()
            if self.city_overrides[city].get(day.date.isoformat(), {}).get(pid) != "closed"})
            for day in super()._day_problems(dates, candidates, draft, city)]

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

    async def plan(self, draft: TripDraft, *, candidate_ids=None, lodging_candidate=None) -> PlanResult:
        """基于完整需求草稿执行解析、通勤加载与多天排程，支持传入多 Agent 预选候选与已选住宿。"""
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
