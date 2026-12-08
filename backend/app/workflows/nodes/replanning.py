"""Bounded replanning decisions, tool calls and schedule proposals."""

from dataclasses import asdict
from time import perf_counter

from langgraph.graph import END
from langgraph.types import Command

from backend.app.agents.planner.intent import IntentExtractionError
from backend.app.services.scheduling import solve_day
from backend.app.services.replanning import budget_after, resolve_change, resolve_constraints
from backend.app.schemas.trips import Issue, TripDraft, TripPlan
from backend.app.integrations.amap import MapToolError
from backend.app.services.travel_times import cached_matrix, travel_matrix
from backend.app.schemas.workflow import ChangePatch, DayChange, Decision, Proposal, Run, WorkflowState


from backend.app.workflows.steps import (
    _discovery_next,
    _end,
    _feedback,
    _move_required,
    _moving_ids,
    _pause,
    _route_options,
    _run,
    _selected_points,
    _solve_move,
)

class ReplanningNodes:
    def __init__(self, data, open_tools, replan_model, step_limit, coordinator=None):
        self.data = data
        self.open_tools = open_tools
        self.replan_model = replan_model
        self.step_limit = step_limit
        self.coordinator = coordinator

    async def load_travel(self, scope, ids, cache):
        points = _selected_points(scope, ids)
        options = _route_options(scope)
        matrix = cached_matrix(points, cache, **options)
        requests = 0
        if len(matrix) != len(points) * (len(points) - 1):
            async with self.open_tools() as tools:
                matrix, requests = await travel_matrix(tools, points, cache, **options)
        return matrix, requests

    async def parse_replan(self, state: WorkflowState):
        start = perf_counter()
        multi_agent = state.get("workflow_version") == "2" and self.coordinator is not None
        if multi_agent and self.coordinator.exhausted(state):
            return _end(state, start, "decision", "no_feasible_plan", Issue(code="agent_step_limit", message="本轮 Agent 调查预算已用完。"))
        trip = TripPlan.model_validate(state["trip"])
        current = state.get("change", {})
        summary = [
            {"day": day.day_index, "date": day.date.isoformat(),
             "stops": [{"poi_id": stop.poi_id, "name": stop.name} for stop in day.stops]}
            for day in trip.days
        ]
        try:
            patch = await self.replan_model.parse(state["message"], current, summary)
        except IntentExtractionError as error:
            return _end(state, start, "parse", "upstream_unavailable",
                        Issue(code=error.code, message=str(error)))
        merged = {**current, **patch.model_dump(mode="json", exclude_none=True)}
        change = ChangePatch.model_validate(merged)
        event = resolve_change(change, trip)
        changes = {"change": merged}
        if multi_agent:
            changes["agent_steps"] = state.get("agent_steps", 0) + 1
        if isinstance(event, Issue):
            if event.code in ("invalid_day", "poi_not_in_day"):
                return _end(state, start, "parse", "no_feasible_plan", event)
            if event.code == "same_destination_day":
                merged.pop("destination_day", None)
            return Command(update={**changes, "run": _pause(state, start, event)}, goto="wait")

        previous = Run.model_validate(state["run"]).disruption
        if previous is not None and previous != event:
            issue = Issue(code="different_disruption", message="请先取消本次重排，再为新的日期或事件发起请求。")
            return Command(update={"run": _pause(state, start, issue)}, goto="wait")
        day = trip.days[event.affected_day - 1]
        if event.type == "closure":
            closures = dict(state.get("closures", {}))
            date_key = day.date.isoformat()
            closures[date_key] = sorted({*closures.get(date_key, []), event.target_poi_id})
            changes["closures"] = closures
        requested = resolve_constraints(change, day)
        if isinstance(requested, Issue):
            return Command(update={**changes, "run": _pause(state, start, requested, disruption=event)},
                           goto="wait")
        return Command(update={**changes, "run": _run(
            state, "parse", start, f"定位到第 {event.affected_day} 天。", disruption=event,
            requested_constraints=requested, issues=[],
        )}, goto="move" if event.type == "move" else "decide")

    async def decide(self, state: WorkflowState):
        start = perf_counter()
        steps = state.get("decision_steps", 0)
        scope = self.data.scope(state)
        if issue := scope.impossibility():
            return _end(state, start, "validate", "no_feasible_plan", issue)
        multi_agent = state.get("workflow_version") == "2" and self.coordinator is not None
        if multi_agent and self.coordinator.exhausted(state):
            return _end(state, start, "decision", "no_feasible_plan", Issue(code="agent_step_limit", message="本轮 Agent 调查预算已用完。请调整条件后重试。"))
        next_step = _discovery_next(scope, state)
        if isinstance(next_step, Issue):
            if next_step.code == "candidate_details_needed":
                return Command(update={"run": _pause(state, start, next_step)}, goto="wait")
            return _end(state, start, "decision", "no_feasible_plan", next_step)
        if steps >= self.step_limit:
            previous = Run.model_validate(state["run"]).issues
            reason = f"{previous[0].message}" if previous else "请补充信息或调整条件后再试。"
            return _end(state, start, "decision", "no_feasible_plan", Issue(
                code="step_limit", message=f"用完 {self.step_limit} 步重排预算。{reason}",
            ))
        policy = "decision"
        try:
            if isinstance(next_step, Decision):
                decision = next_step
                policy = "recovery"
            else:
                context = scope.decision_context(state, self.step_limit)
                if multi_agent:
                    context["multi_agent"] = True
                decision = await self.replan_model.decide(context)
        except IntentExtractionError as error:
            if error.code == "invalid_model_output" and steps + 1 < self.step_limit:
                issue = Issue(code=error.code, message="上一步格式不符，请只返回定义中的 JSON 动作字段。")
                return Command(update={
                    "decision_steps": steps + 1,
                    "run": _run(state, "decision", start, issue.message, step_status="rejected", issues=[issue]),
                }, goto="decide")
            return _end(state, start, "decision", "upstream_unavailable",
                        Issue(code=error.code, message=str(error)))
        changes = {"decision": decision.model_dump(mode="json"), "decision_steps": steps + 1}
        if multi_agent:
            changes["agent_steps"] = state.get("agent_steps", 0) + 1
        if decision.action == "ask":
            issue = Issue(code="agent_question", message=decision.message or "请补充替代景点的可用信息。")
            return Command(update={**changes, "run": _pause(state, start, issue)}, goto="wait")
        if decision.action == "finish":
            result = _end(state, start, "decision", "no_feasible_plan", Issue(
                code="no_replacement", message=decision.message or "找不到满足条件的当天替代方案。",
            ))
            return Command(update={**changes, **result.update}, goto=END)
        summary = f"选择 {decision.action}。" if policy == "decision" else f"基于补搜结果继续 {decision.action}。"
        run = _run(state, policy, start, summary, agent="planner" if multi_agent else None)
        target = "solve" if decision.action == "submit" else "tool"
        if multi_agent and decision.action in ("search_nearby", "get_poi_details", "delegate_attractions"):
            target = "research"
        return Command(update={**changes, "run": run},
                       goto=target)

    async def research(self, state):
        start = perf_counter()
        if self.coordinator.exhausted(state):
            return _end(state, start, "decision", "no_feasible_plan", Issue(code="agent_step_limit", message="本轮 Agent 调查预算已用完。"))
        scope = self.data.scope(state)
        context = scope.decision_context(state, self.step_limit)
        context.update(purpose="replan", date=scope.before.date, center={"lng": scope.center.lng, "lat": scope.center.lat},
                       searches=state.get("searches", {}), details=state.get("details", {}),
                       requirements=[state["message"]],
                       excluded_ids=[stop.poi_id for day in scope.trip.days if day.day_index != scope.before.day_index for stop in day.stops]
                           + state.get("closures", {}).get(str(scope.before.date), []))
        result, changes = await self.coordinator.investigate(state, "attractions", "replan", context)
        changes.update(searches=result.searches, details=result.details)
        current = {**state, **changes}
        if result.status == "completed":
            return Command(update=changes, goto="decide")
        issue = Issue(code="candidate_details_needed" if result.status == "needs_clarification" else "no_replacement",
                      message=" ".join(result.issues) or "景点调查未找到符合条件的替代候选。")
        if result.status == "needs_clarification":
            return Command(update={**changes, "run": _pause(current, start, issue)}, goto="wait")
        status = "upstream_unavailable" if result.status == "upstream_unavailable" else "no_feasible_plan"
        tool = next((step.tool_name for step in reversed(result.trace) if step.tool_name), None)
        ended = _end(current, start, "specialist_result", status, issue, tool_name=tool)
        return Command(update={**changes, **ended.update}, goto=END)

    async def call_tool(self, state: WorkflowState):
        start = perf_counter()
        decision = Decision.model_validate(state["decision"])
        searches = dict(state.get("searches", {}))
        details = dict(state.get("details", {}))
        name = decision.action
        scope = self.data.scope(state)
        city = scope.trip.intent.destination
        feedback = []
        try:
            if name == "search_nearby":
                if not decision.keywords:
                    return _feedback(state, start, "tool", "missing_keywords", "请给出周边搜索关键词。")
                key = f"{scope.center.to_amap()}:{decision.keywords.casefold()}"
                reused = key in searches
                if not reused:
                    async with self.open_tools() as tools:
                        options = {} if city == "南京" else {"city": city}
                        hits = await tools.search_nearby(scope.center, decision.keywords, 3500, **options)
                    searches[key] = [asdict(hit) for hit in hits[:12]]
                summary = f"周边搜索返回 {len(searches[key])} 个候选。"
                if reused:
                    message = f"已复用「{decision.keywords}」的搜索结果。请使用现有候选或换用不同关键词。"
                    feedback.append(Issue(code="repeated_search", message=message))
                    summary = message
            else:
                found = {hit["poi_id"] for hits in searches.values() for hit in hits}
                if decision.poi_id not in found:
                    return _feedback(state, start, "tool", "unknown_tool_target", "只可查询搜索结果中的 POI ID。")
                reused = decision.poi_id in details
                if not reused:
                    async with self.open_tools() as tools:
                        result = await tools.get_poi_details(decision.poi_id)
                    if result.city.removesuffix("市") != city:
                        details[decision.poi_id] = {"name": result.name, "unavailable": True}
                    else:
                        details[decision.poi_id] = asdict(result)
                summary = f"读取 {details[decision.poi_id]['name']} 的地点详情。"
                if details[decision.poi_id].get("unavailable"):
                    summary = f"已排除不在{city}的候选「{details[decision.poi_id]['name']}」。"
                elif reused:
                    feedback.append(Issue(code="repeated_details", message=f"{summary}现有详情已核对，请选择其他动作。"))
        except MapToolError as error:
            return _end(state, start, "tool", "upstream_unavailable",
                        Issue(code=error.code, message=f"{name} 暂不可用。{error}"), tool_name=name)
        return Command(update={
            "searches": searches, "details": details,
            "run": _run(state, "tool", start, summary, tool_name=name, step_status="reused" if reused else "ok",
                        issues=feedback),
        }, goto="decide")

    async def move(self, state: WorkflowState):
        start = perf_counter()
        run = Run.model_validate(state["run"])
        event = run.disruption
        scopes = [self.data.scope(state), self.data.scope(state, event.destination_day)]
        cache = dict(state.get("travel_cache", {}))
        changes = []
        requests = 0
        for scope in scopes:
            ids = _moving_ids(event, scope.before)
            required = _move_required(event, scope, ids)
            unavailable = required - scope.problem.visits.keys()
            if unavailable:
                name = next(stop.name for item in scopes for stop in item.before.stops if stop.poi_id in unavailable)
                return _end(state, start, "validate", "no_feasible_plan", Issue(
                    code="move_poi_unavailable", message=f"第 {scope.before.day_index} 天无法安排「{name}」，请核对开放时间或调整日期。",
                ))
            try:
                available = [pid for pid in ids if pid in scope.problem.visits]
                matrix, count = await self.load_travel(scope, available, cache)
            except MapToolError as error:
                return _end(state, start, "tool", "upstream_unavailable", Issue(
                    code=error.code, message=f"无法查询第 {scope.before.day_index} 天的通勤耗时。{error}",
                ), tool_name="get_travel_times")
            requests += count
            solution = _solve_move(scope, available, required, matrix)
            if solution.plan is None:
                code = solution.reason or "schedule_conflict"
                status = "upstream_unavailable" if code == "missing_travel_time" else "no_feasible_plan"
                return _end(state, start, "validate", status, Issue(
                    code=code, message=f"第 {scope.before.day_index} 天无法同时满足停靠、开放窗口、通勤和返程限制。",
                ))
            changes.append(DayChange(before_day=scope.before, after_day=solution.plan))
        draft = TripDraft.model_validate(state.get("draft", {}))
        _, budget = budget_after(draft, [(change.before_day, change.after_day) for change in changes], scopes[0].trip.budget)
        proposal = Proposal(before_day=changes[0].before_day, after_day=changes[0].after_day,
                            budget_after=budget, removed_must_visit_ids=[], additional_days=changes[1:])
        state = {**state, "run": _run(state, "tool", start, f"补查 {requests} 列有向耗时。",
                                      tool_name="get_travel_times", step_status="ok" if requests else "reused")}
        target = changes[1]
        remaining = {stop.poi_id for stop in target.after_day.stops}
        dropped = "、".join(stop.name for stop in target.before_day.stops if stop.poi_id not in remaining)
        extra = f"目标日需要移除可选停靠点「{dropped}」。" if dropped else ""
        message = (f"方案会同时调整第 {event.affected_day} 天和第 {event.destination_day} 天。"
                   f"{extra}是否接受本次跨日移动？")
        issue = Issue(code="confirm_cross_day_move", message=message)
        paused = _pause(state, perf_counter(), issue, "confirmation", proposal=proposal)
        return Command(update={"travel_cache": cache, "run": paused}, goto="wait")

    async def solve(self, state: WorkflowState):
        start = perf_counter()
        scope = self.data.scope(state)
        ids = Decision.model_validate(state["decision"]).poi_ids
        selected = set(ids)
        if not ids or len(ids) != len(selected) or not selected <= scope.problem.visits.keys():
            return _feedback(state, start, "validate", "invalid_candidate", "所选候选必须有已核实的开放时间且当天可用。")
        if not set(scope.preserve_required) <= selected:
            return _feedback(state, start, "validate", "must_preserve", "方案需要保留当天仍可访问的必去景点。")
        old_ids = {stop.poi_id for stop in scope.before.stops}
        if scope.affected_ids and not selected - old_ids:
            return _feedback(state, start, "validate", "no_replacement", "请为受影响的停靠点加入至少一个替代景点。")
        valid_ids = sorted(ids)
        submitted = state.get("submitted", [])
        if valid_ids in submitted:
            return _feedback(state, start, "validate", "repeated_plan", "这组候选已经试排过，请更换组合。")
        submitted = [*submitted, valid_ids]
        cache = dict(state.get("travel_cache", {}))
        try:
            matrix, requests = await self.load_travel(scope, ids, cache)
        except MapToolError as error:
            return _end(state, start, "validate", "upstream_unavailable",
                        Issue(code=error.code, message=f"无法完成重排所需的通勤查询。{error}"), tool_name="get_travel_times")
        solution = solve_day(scope.problem, ids, scope.trip.intent.lodging.poi_id, matrix)
        updates = {"travel_cache": cache, "submitted": submitted}
        matrix_run = _run(state, "tool", start, f"补查 {requests} 列有向耗时。",
                          step_status="ok" if requests else "reused", tool_name="get_travel_times")
        state = {**state, "run": matrix_run}
        start = perf_counter()
        if solution.plan is None:
            explanations = {
                "missing_travel_time": "缺少该组合的可用通勤耗时，请调整停靠点。",
                "opening_window_conflict": "该组合无法在场馆开放时段内完成停留。",
                "return_time_conflict": "该组合无法在当天返程时限前回到住宿地点。",
                "active_limit_conflict": "该组合的停留和通勤时间超过当天活动上限。",
            }
            code = solution.reason or "schedule_conflict"
            issue = Issue(code=code, message=explanations.get(code, "该组合无法通过当天排程校验。"))
            run = _run(state, "validate", start, issue.message, step_status="rejected", issues=[issue])
            return Command(update={**updates, "run": run}, goto="decide")
        removed = sorted((old_ids & set(scope.trip.intent.must_visit_poi_ids)) - selected)
        draft = TripDraft.model_validate(state.get("draft", {}))
        _, budget = budget_after(draft, [(scope.before, solution.plan)], scope.trip.budget)
        proposal = Proposal(before_day=scope.before, after_day=solution.plan, budget_after=budget,
                            removed_must_visit_ids=removed)
        state = {**state, "run": _run(state, "validate", start, "目标日草案通过排程校验。",
                                      proposal=proposal, issues=[])}
        if removed:
            names = "、".join(stop.name for stop in scope.before.stops if stop.poi_id in removed)
            message = f"需要替换必去景点「{names}」。是否接受本次草案？"
            issue = Issue(code="confirm_required_replacement", message=message)
            return Command(update={**updates, "run": _pause(state, perf_counter(), issue, "confirmation")}, goto="wait")
        return Command(update={**updates, "run": state["run"]}, goto="commit")
