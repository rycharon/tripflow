"""LangGraph nodes for initial planning, bounded replanning and approval."""

from dataclasses import asdict
from itertools import combinations
from time import perf_counter
from uuid import uuid4

from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from .intent import IntentExtractionError
from .planner import MAX_STOPS_PER_DAY, DaySolution, solve_day
from .planning import TripPlanner, _label
from .replanning import ReplanData, budget_after, resolve_change, resolve_constraints
from .state import Issue, TripDraft, TripPlan
from .tools.amap import MapToolError
from .tools.routes import cached_matrix, travel_matrix
from .workflow_state import (
    ChangePatch, DayChange, Decision, Pending, Proposal, Run, TraceStep, WorkflowState,
)


def _run(state, kind, start, summary, *, step_status="ok", tool_name=None, **changes):
    run = Run.model_validate(state["run"])
    step = TraceStep(
        step=len(run.trace) + 1, kind=kind, status=step_status, summary=summary, tool_name=tool_name,
        duration_ms=round((perf_counter() - start) * 1000),
    )
    updated = run.model_copy(update={**changes, "trace": [*run.trace, step]})
    return updated.model_dump(mode="json")


def _end(state, start, kind, status, issue, *, tool_name=None):
    return Command(update={
        "run": _run(state, kind, start, issue.message, step_status="error", tool_name=tool_name,
                    issues=[issue], pending=None, status=status),
    }, goto=END)


def _pause(state, start, issue, kind="clarification", **changes):
    status = "needs_clarification" if kind == "clarification" else "awaiting_confirmation"
    pending = Pending(request_id=uuid4().hex, type=kind, message=issue.message)
    return _run(state, kind, start, issue.message, pending=pending, issues=[issue], status=status, **changes)


def _feedback(state, start, kind, code, message):
    return Command(update={"run": _run(state, kind, start, message, step_status="rejected",
                                      issues=[Issue(code=code, message=message)])}, goto="decide")


def _selected_points(scope, ids):
    return {**scope.points, **{pid: scope.problem.visits[pid].poi.coordinate
                              for pid in ids if pid in scope.problem.visits}}


def _route_options(scope):
    return {"mode": scope.trip.intent.transport_mode, "city": scope.trip.intent.destination}


def _moving_ids(event, day):
    ids = [stop.poi_id for stop in day.stops if stop.poi_id != event.target_poi_id]
    if day.day_index == event.destination_day:
        ids.append(event.target_poi_id)
    return ids


def _move_required(event, scope, ids):
    if scope.before.day_index == event.affected_day:
        return set(ids)
    return {event.target_poi_id, *(set(ids) & set(scope.trip.intent.must_visit_poi_ids))}


def _solve_move(scope, available, required, matrix):
    optional = sorted(set(available) - required)
    lodging = scope.trip.intent.lodging.poi_id
    outcome = DaySolution(None, "invalid_stop_set")
    for count in range(min(len(optional), MAX_STOPS_PER_DAY - len(required)), -1, -1):
        feasible = []
        for retained in combinations(optional, count):
            outcome = solve_day(scope.problem, [*sorted(required), *retained], lodging, matrix)
            if outcome.plan is not None:
                feasible.append(outcome)
        if feasible:
            return min(feasible, key=lambda item: (item.plan.total_commute_s, item.plan.return_time))
    return outcome


def _discovery_next(scope, state):
    searches = state.get("searches", {})
    if not searches or not scope.affected_ids:
        return None
    original = {stop.poi_id for stop in scope.before.stops}
    replacements = [item for item in scope.candidates if item["poi_id"] not in original]
    if any(item["verified"] for item in replacements):
        return None
    if checked := next((item for item in replacements if item["detail_checked"]), None):
        missing = checked["missing"].removeprefix("需要核实")
        return Issue(code="candidate_details_needed", message=f"请核实「{checked['name']}」当天的{missing}。")
    if replacements:
        return Decision(action="get_poi_details", poi_id=replacements[0]["poi_id"])
    attempted = {key.partition(":")[2] for key in searches}
    targeted = next((name for name in scope.suggested_search_terms if name.casefold() not in attempted), None)
    if targeted is not None and len(searches) < 2:
        return Decision(action="search_nearby", keywords=targeted)
    return Issue(code="no_replacement", message="周边补搜未找到可核实、符合当天条件的替代候选。请另提供候选景点或放宽条件。")


def build_graph(checkpointer, open_tools, initial_model, replan_model, *, fixture: bool, step_limit: int):
    data = ReplanData(fixture)

    async def load_travel(scope, ids, cache):
        points = _selected_points(scope, ids)
        options = _route_options(scope)
        matrix = cached_matrix(points, cache, **options)
        requests = 0
        if len(matrix) != len(points) * (len(points) - 1):
            async with open_tools() as tools:
                matrix, requests = await travel_matrix(tools, points, cache, **options)
        return matrix, requests

    async def plan(state: WorkflowState):
        start = perf_counter()
        cache = dict(state.get("travel_cache", {}))
        draft = TripDraft.model_validate(state.get("draft", {}))
        try:
            async with open_tools() as tools:
                result = await TripPlanner(tools, cache).from_message(state["message"], initial_model, draft)
        except MapToolError as error:
            return _end(state, start, "plan", "upstream_unavailable", Issue(code=error.code, message=str(error)))
        changes = {"draft": result.draft.model_dump(mode="json"), "travel_cache": cache}
        if result.status == "needs_clarification":
            message = " ".join(issue.message for issue in result.issues)
            run = _pause(state, start, Issue(code=result.issues[0].code, message=message))
            run["issues"] = [issue.model_dump() for issue in result.issues]
            return Command(update={**changes, "run": run}, goto="wait")
        changes["run"] = _run(state, "plan", start, "初次行程规划结束。", issues=result.issues,
                              status=result.status)
        if result.trip is not None:
            changes["trip"] = result.trip.model_dump(mode="json")
            changes["version"] = state["version"] + 1
        return Command(update=changes, goto=END)

    async def parse_replan(state: WorkflowState):
        start = perf_counter()
        trip = TripPlan.model_validate(state["trip"])
        current = state.get("change", {})
        summary = [
            {"day": day.day_index, "date": day.date.isoformat(),
             "stops": [{"poi_id": stop.poi_id, "name": stop.name} for stop in day.stops]}
            for day in trip.days
        ]
        try:
            patch = await replan_model.parse(state["message"], current, summary)
        except IntentExtractionError as error:
            return _end(state, start, "parse", "upstream_unavailable",
                        Issue(code=error.code, message=str(error)))
        merged = {**current, **patch.model_dump(mode="json", exclude_none=True)}
        change = ChangePatch.model_validate(merged)
        event = resolve_change(change, trip)
        changes = {"change": merged}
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

    async def decide(state: WorkflowState):
        start = perf_counter()
        steps = state.get("decision_steps", 0)
        scope = data.scope(state)
        if issue := scope.impossibility():
            return _end(state, start, "validate", "no_feasible_plan", issue)
        next_step = _discovery_next(scope, state)
        if isinstance(next_step, Issue):
            if next_step.code == "candidate_details_needed":
                return Command(update={"run": _pause(state, start, next_step)}, goto="wait")
            return _end(state, start, "decision", "no_feasible_plan", next_step)
        if steps >= step_limit:
            previous = Run.model_validate(state["run"]).issues
            reason = f"{previous[0].message}" if previous else "请补充信息或调整条件后再试。"
            return _end(state, start, "decision", "no_feasible_plan", Issue(
                code="step_limit", message=f"用完 {step_limit} 步重排预算。{reason}",
            ))
        policy = "decision"
        try:
            if isinstance(next_step, Decision):
                decision = next_step
                policy = "recovery"
            else:
                decision = await replan_model.decide(scope.decision_context(state, step_limit))
        except IntentExtractionError as error:
            if error.code == "invalid_model_output" and steps + 1 < step_limit:
                issue = Issue(code=error.code, message="上一步格式不符，请只返回定义中的 JSON 动作字段。")
                return Command(update={
                    "decision_steps": steps + 1,
                    "run": _run(state, "decision", start, issue.message, step_status="rejected", issues=[issue]),
                }, goto="decide")
            return _end(state, start, "decision", "upstream_unavailable",
                        Issue(code=error.code, message=str(error)))
        changes = {"decision": decision.model_dump(mode="json"), "decision_steps": steps + 1}
        if decision.action == "ask":
            issue = Issue(code="agent_question", message=decision.message or "请补充替代景点的可用信息。")
            return Command(update={**changes, "run": _pause(state, start, issue)}, goto="wait")
        if decision.action == "finish":
            result = _end(state, start, "decision", "no_feasible_plan", Issue(
                code="no_replacement", message=decision.message or "找不到满足条件的当天替代方案。",
            ))
            return Command(update={**changes, **result.update}, goto=END)
        summary = f"选择 {decision.action}。" if policy == "decision" else f"基于补搜结果继续 {decision.action}。"
        run = _run(state, policy, start, summary)
        return Command(update={**changes, "run": run},
                       goto="solve" if decision.action == "submit" else "tool")

    async def call_tool(state: WorkflowState):
        start = perf_counter()
        decision = Decision.model_validate(state["decision"])
        searches = dict(state.get("searches", {}))
        details = dict(state.get("details", {}))
        name = decision.action
        scope = data.scope(state)
        city = scope.trip.intent.destination
        feedback = []
        try:
            if name == "search_nearby":
                if not decision.keywords:
                    return _feedback(state, start, "tool", "missing_keywords", "请给出周边搜索关键词。")
                key = f"{scope.center.to_amap()}:{decision.keywords.casefold()}"
                reused = key in searches
                if not reused:
                    async with open_tools() as tools:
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
                    async with open_tools() as tools:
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

    async def move(state: WorkflowState):
        start = perf_counter()
        run = Run.model_validate(state["run"])
        event = run.disruption
        scopes = [data.scope(state), data.scope(state, event.destination_day)]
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
                matrix, count = await load_travel(scope, available, cache)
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

    async def solve(state: WorkflowState):
        start = perf_counter()
        scope = data.scope(state)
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
            matrix, requests = await load_travel(scope, ids, cache)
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

    def wait(state: WorkflowState):
        run = Run.model_validate(state["run"])
        assert run.pending is not None
        response = interrupt(run.pending.model_dump(mode="json"))
        start = perf_counter()
        if response["action"] in ("reject", "cancel"):
            updated = _run(state, "resume", start, "用户取消或拒绝本次方案。", pending=None, status="cancelled")
            return Command(update={"run": updated}, goto=END)
        updated = _run(state, "resume", start, "收到用户回复。", pending=None, status="running")
        if run.pending.type == "confirmation":
            return Command(update={"run": updated, "approved_request": run.pending.request_id}, goto="commit")
        node = "plan" if run.kind == "plan" else "parse_replan"
        return Command(update={"run": updated, "message": response["text"]}, goto=node)

    def commit(state: WorkflowState):
        start = perf_counter()
        run = Run.model_validate(state["run"])
        proposal = run.proposal
        event = run.disruption
        conflict = Issue(code="proposal_conflict", message="草案与当前行程或确认范围不一致，已保留上一版行程。")
        if proposal is None or state["version"] != state["base_version"]:
            return _end(state, start, "commit", "no_feasible_plan", conflict)
        is_move = event.type == "move"
        if (is_move or proposal.removed_must_visit_ids) and not state.get("approved_request"):
            return _end(state, start, "commit", "no_feasible_plan", conflict)
        pairs = [proposal, *proposal.additional_days]
        expected_days = [event.affected_day, event.destination_day] if is_move else [event.affected_day]
        if [pair.before_day.day_index for pair in pairs] != expected_days:
            return _end(state, start, "commit", "no_feasible_plan", conflict)

        scopes = [data.scope(state, day) for day in expected_days]
        trip = scopes[0].trip
        cache = state.get("travel_cache", {})
        catalog = data.catalog_for(trip.intent.destination)
        indoor_verified = set(state.get("indoor_verified", []))
        removed = set()
        for pair, scope in zip(pairs, scopes, strict=True):
            ids = [stop.poi_id for stop in pair.after_day.stops]
            if pair.before_day != scope.before:
                return _end(state, start, "commit", "no_feasible_plan", conflict)
            if is_move:
                allowed = _moving_ids(event, scope.before)
                if not _move_required(event, scope, allowed) <= set(ids) <= set(allowed):
                    return _end(state, start, "commit", "no_feasible_plan", conflict)
            points = _selected_points(scope, ids)
            matrix = cached_matrix(points, cache, **_route_options(scope))
            checked = solve_day(scope.problem, ids, trip.intent.lodging.poi_id, matrix)
            if checked.plan != pair.after_day:
                status = "upstream_unavailable" if checked.reason == "missing_travel_time" else "no_feasible_plan"
                return _end(state, start, "commit", status, Issue(
                    code=checked.reason or "proposal_conflict", message="草案复核失败，已保留上一版行程。",
                ))
            if not is_move:
                original_ids = {stop.poi_id for stop in scope.before.stops}
                removed = (original_ids & set(trip.intent.must_visit_poi_ids)) - set(ids)
                if removed != set(proposal.removed_must_visit_ids) or removed & set(scope.preserve_required):
                    return _end(state, start, "commit", "no_feasible_plan", conflict)
            indoor_verified.update(pid for pid in ids if pid not in catalog
                                   and scope.problem.visits[pid].poi.exposure == "indoor")

        draft = TripDraft.model_validate(state.get("draft", {}))
        day_pairs = [(pair.before_day, pair.after_day) for pair in pairs]
        updated_draft, budget = budget_after(draft, day_pairs, trip.budget)
        trip_json = state["trip"].copy()
        days = list(trip_json["days"])
        for pair in pairs:
            days[pair.before_day.day_index - 1] = pair.after_day.model_dump(mode="json")
        intent_json = trip_json["intent"].copy()
        intent_json["must_visit_poi_ids"] = [pid for pid in intent_json["must_visit_poi_ids"] if pid not in removed]
        trip_json.update(days=days, intent=intent_json, budget=budget.model_dump(mode="json"))
        if removed:
            removed_names = {
                _label(name) for stop in pairs[0].before_day.stops if stop.poi_id in removed
                for name in (stop.name, *(catalog[stop.poi_id].aliases if stop.poi_id in catalog else []))
            }
            updated_draft = updated_draft.model_copy(update={
                "must_visit_names": [name for name in updated_draft.must_visit_names or []
                                     if _label(name) not in removed_names],
            })
        changes = ChangePatch.model_validate(state.get("change", {}))
        if changes.confirmed_openings:
            updated_draft = updated_draft.model_copy(update={
                "confirmed_openings": [*(updated_draft.confirmed_openings or []), *changes.confirmed_openings],
            })
        day_labels = "、".join(f"第 {day} 天" for day in expected_days)
        return Command(update={
            "trip": trip_json, "draft": updated_draft.model_dump(mode="json"), "version": state["version"] + 1,
            "indoor_verified": sorted(indoor_verified),
            "run": _run(state, "commit", start, f"已提交{day_labels}的更新。", pending=None,
                        issues=[], status="completed"),
        }, goto=END)

    graph = StateGraph(WorkflowState)
    for name, node in (("plan", plan), ("parse_replan", parse_replan), ("decide", decide),
                       ("tool", call_tool), ("solve", solve), ("move", move), ("wait", wait), ("commit", commit)):
        graph.add_node(name, node)
    graph.add_conditional_edges(START, lambda state: "plan" if state["run"]["kind"] == "plan" else "parse_replan",
                                ["plan", "parse_replan"])
    return graph.compile(checkpointer)
