"""Durable human replies and exact revalidation of Agent-authored proposals."""

from time import perf_counter
from langgraph.graph import END
from langgraph.types import Command, interrupt

from backend.app.schemas.itineraries import ItineraryDraft
from backend.app.schemas.trips import Issue, PlanResult, TripDraft, TripPlan
from backend.app.schemas.workflow import ChangePatch, Run, WorkflowState
from backend.app.services.planning import _label
from backend.app.memory.preferences import effective_requirements
from backend.app.services.replanning import budget_after
from backend.app.services.validation import draft_from_day
from backend.app.services.progress import emit_progress
from backend.app.workflows.steps import _run, _end


class ApprovalNodes:
    def __init__(self, service, *, settings=None, client=None):
        self.service = service
        self.settings = settings
        self.client = client

    async def wait(self, state):
        run = Run.model_validate(state["run"])
        response = interrupt(run.pending.model_dump(mode="json"))
        start = perf_counter()
        if response["action"] in ("reject", "cancel"):
            updated = _run(state, "resume", start, "用户取消或拒绝本次方案。", pending=None, status="cancelled")
            return Command(update={"run": updated}, goto=END)
        updated = _run(state, "resume", start, "收到用户回复。", pending=None, status="running")
        if run.pending.type == "selection":
            chosen = next((c for c in run.pending.candidates if c.poi_id == response.get("candidate_id")), None)
            draft = TripDraft.model_validate(state["draft"])
            if chosen is None or run.pending.city != draft.destination:
                return _end(state, start, "resume", "no_feasible_plan", Issue(code="selection_conflict", message="住宿候选与请求不匹配。"))
            selected = {**chosen.model_dump(mode="json"), "source": chosen.evidence[0].source if chosen.evidence else "amap"}
            draft = draft.model_copy(update={"lodging": chosen.name, "lodging_address": chosen.address})
            effective, sources = effective_requirements(draft.model_dump(mode="json"),
                state.get("preference_snapshot", {}), state.get("confirmed_requirements"))
            return Command(update={"run": updated, "draft": draft.model_dump(mode="json"),
                "effective_draft": effective, "requirement_sources": sources,
                "selected_lodging": selected, "routes_ready": False}, goto="planner")
        if run.pending.type == "confirmation":
            return Command(update={"run": updated, "approved_request": run.pending.request_id}, goto="commit")
        return Command(update={"run": updated, "message": response["text"]}, goto="collect")

    async def commit(self, state):
        start = perf_counter()
        run = Run.model_validate(state["run"])
        conflict = Issue(code="proposal_conflict", message="草案与当前事实、版本或授权范围不一致，已保留上一版行程。")
        if state["version"] != state.get("base_version", 0):
            return _end(state, start, "commit", "no_feasible_plan", conflict)
        problem = await self.service.prepare(state)
        if isinstance(problem, PlanResult):
            return _end(state, start, "commit", "no_feasible_plan", conflict)
        draft = TripDraft.model_validate(state.get("effective_draft", state["draft"]))
        changes = {}
        if run.kind == "plan":
            if not state.get("validated_trip") or state.get("trip") is not None:
                return _end(state, start, "commit", "no_feasible_plan", conflict)
            target = TripPlan.model_validate(state["validated_trip"])
            checked = problem.validate(ItineraryDraft(days=[draft_from_day(d) for d in target.days]), state.get("travel_cache", {}))
            if not checked.valid or checked.days != target.days:
                return _end(state, start, "commit", "no_feasible_plan", conflict)
            trip_json = self.service.initial_trip(problem, checked.days, state.get("effective_draft", state["draft"])).model_dump(mode="json")
        else:
            proposal = run.proposal
            if proposal is None or ((problem.move or proposal.removed_must_visit_ids) and not state.get("approved_request")):
                return _end(state, start, "commit", "no_feasible_plan", conflict)
            pairs = [proposal, *proposal.additional_days]
            if [p.before_day.day_index for p in pairs] != [d.index for d in problem.days]:
                return _end(state, start, "commit", "no_feasible_plan", conflict)
            if any(p.before_day != problem.original.days[p.before_day.day_index - 1] for p in pairs):
                return _end(state, start, "commit", "no_feasible_plan", conflict)
            checked = problem.validate(ItineraryDraft(days=[draft_from_day(p.after_day) for p in pairs]), state.get("travel_cache", {}))
            if not checked.valid or checked.days != [p.after_day for p in pairs]:
                reason = checked.conflicts[0].code if checked.conflicts else "proposal_conflict"
                return _end(state, start, "commit", "no_feasible_plan", Issue(code=reason, message=conflict.message))
            old_ids = {s.poi_id for p in pairs for s in p.before_day.stops}
            new_ids = {s.poi_id for p in pairs for s in p.after_day.stops}
            removed = (old_ids & set(problem.intent.must_visit_poi_ids)) - new_ids
            if removed != set(proposal.removed_must_visit_ids):
                return _end(state, start, "commit", "no_feasible_plan", conflict)
            draft, budget = budget_after(draft, [(p.before_day, p.after_day) for p in pairs], problem.original.budget)
            trip_json = problem.original.model_dump(mode="json")
            for pair in pairs:
                trip_json["days"][pair.before_day.day_index - 1] = pair.after_day.model_dump(mode="json")
            trip_json["intent"]["must_visit_poi_ids"] = [pid for pid in problem.intent.must_visit_poi_ids if pid not in removed]
            for field in ("transport_mode", "pace", "preferences"):
                trip_json["intent"][field] = getattr(problem.intent, field)
            trip_json["budget"] = budget.model_dump(mode="json")
            if removed:
                catalog = self.service.data.catalog_for(problem.intent.destination)
                names = {_label(name) for p in pairs for s in p.before_day.stops if s.poi_id in removed
                    for name in (s.name, *(catalog[s.poi_id].aliases if s.poi_id in catalog else []))}
                draft = draft.model_copy(update={"must_visit_names": [name for name in draft.must_visit_names or [] if _label(name) not in names]})
            change = ChangePatch.model_validate(state.get("change", {}))
            if change.confirmed_openings:
                draft = draft.model_copy(update={"confirmed_openings": [*(draft.confirmed_openings or []), *change.confirmed_openings]})
            known = set(self.service.data.catalog_for(problem.intent.destination))
            verified = set(state.get("indoor_verified", []))
            for day in problem.days:
                verified.update(pid for pid in new_ids if pid in day.visits and pid not in known and day.visits[pid].poi.exposure == "indoor")
            changes["indoor_verified"] = sorted(verified)
        updated = _run(state, "commit", start, "已保存主 Agent 提出且通过复核的行程。", pending=None, issues=[], status="completed")
        explicit = dict(state["draft"])
        for field in ("expenses", "must_visit_names", "confirmed_openings"):
            if explicit.get(field) is not None or field == "confirmed_openings" and draft.confirmed_openings:
                explicit[field] = draft.model_dump(mode="json")[field]
        effective = draft.model_dump(mode="json")
        return Command(update={**changes, "trip": trip_json, "draft": explicit,
            "effective_draft": effective, "confirmed_requirements": effective,
            "version": state["version"] + 1, "validated_trip": None, "run": updated}, goto=END)
