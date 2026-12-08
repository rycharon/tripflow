"""LangGraph nodes for initial planning, bounded replanning and approval."""

from itertools import combinations
from time import perf_counter
from uuid import uuid4

from langgraph.graph import END
from langgraph.types import Command

from backend.app.services.scheduling import MAX_STOPS_PER_DAY, DaySolution, solve_day
from backend.app.schemas.trips import Issue
from backend.app.schemas.workflow import Decision, Pending, Run, TraceStep


def _run(state, kind, start, summary, *, step_status="ok", tool_name=None, agent=None, task_id=None, **changes):
    run = Run.model_validate(state["run"])
    step = TraceStep(
        step=len(run.trace) + 1, kind=kind, status=step_status, summary=summary, tool_name=tool_name,
        duration_ms=round((perf_counter() - start) * 1000), agent=agent, task_id=task_id,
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
