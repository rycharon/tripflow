"""Human replies and revalidated, versioned proposal commits."""

from time import perf_counter

from langgraph.graph import END
from langgraph.types import Command, interrupt

from backend.app.services.scheduling import solve_day
from backend.app.services.planning import _label
from backend.app.services.replanning import budget_after
from backend.app.schemas.trips import Issue, TripDraft
from backend.app.services.travel_times import cached_matrix
from backend.app.schemas.workflow import ChangePatch, Run, WorkflowState


from backend.app.workflows.steps import _run, _end, _selected_points, _route_options, _moving_ids, _move_required

class ApprovalNodes:
    def __init__(self, data):
        self.data = data

    def wait(self, state: WorkflowState):
        run = Run.model_validate(state["run"])
        assert run.pending is not None
        response = interrupt(run.pending.model_dump(mode="json"))
        start = perf_counter()
        if response["action"] in ("reject", "cancel"):
            updated = _run(state, "resume", start, "用户取消或拒绝本次方案。", pending=None, status="cancelled")
            return Command(update={"run": updated}, goto=END)
        updated = _run(state, "resume", start, "收到用户回复。", pending=None, status="running")
        if run.pending.type == "selection":
            chosen = next((item for item in run.pending.candidates if item.poi_id == response.get("candidate_id")), None)
            draft = TripDraft.model_validate(state["draft"])
            if chosen is None or run.pending.city != draft.destination:
                return _end(state, start, "resume", "no_feasible_plan", Issue(code="selection_conflict", message="住宿候选与当前请求不匹配，请重新查询。"))
            selected = {**chosen.model_dump(mode="json"), "source": chosen.evidence[0].source if chosen.evidence else "amap"}
            draft = draft.model_copy(update={"lodging": chosen.name, "lodging_address": chosen.address})
            updated = _run({**state, "run": updated}, "selection", start, f"已选择住宿「{chosen.name}」，继续排程。", agent="planner")
            return Command(update={"run": updated, "draft": draft.model_dump(mode="json"), "selected_lodging": selected}, goto="schedule")
        if run.pending.type == "confirmation":
            return Command(update={"run": updated, "approved_request": run.pending.request_id}, goto="commit")
        node = "plan" if run.kind == "plan" else "parse_replan"
        return Command(update={"run": updated, "message": response["text"]}, goto=node)

    def commit(self, state: WorkflowState):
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

        scopes = [self.data.scope(state, day) for day in expected_days]
        trip = scopes[0].trip
        cache = state.get("travel_cache", {})
        catalog = self.data.catalog_for(trip.intent.destination)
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
