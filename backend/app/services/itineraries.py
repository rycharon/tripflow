"""Planning facts and one validation policy shared by initial plans, replans and commits."""

from dataclasses import dataclass, replace

from backend.app.integrations.amap import Coordinate, PoiDetails
from backend.app.schemas.itineraries import ItineraryDraft, ValidationConflict, ValidationResult
from backend.app.schemas.trips import Issue, PlanResult, TripDraft, TripIntent, TripPlan
from backend.app.schemas.workflow import Run
from backend.app.services.planning import PlanningFacts, summarize_budget
from backend.app.services.replanning import ReplanData
from backend.app.services.scheduling import DayProblem
from backend.app.services.travel_times import cached_matrix, unavailable_edges
from backend.app.services.validation import validate_day


@dataclass
class PlanningProblem:
    intent: TripIntent
    days: list[DayProblem]
    required: dict[int, set[str]]
    original: TripPlan | None = None
    affected: dict[int, list[str]] | None = None
    move: bool = False

    @property
    def points(self):
        home = self.intent.lodging
        return {home.poi_id: Coordinate(home.lng, home.lat),
            **{pid: visit.poi.coordinate for day in self.days for pid, visit in day.visits.items()}}

    @property
    def route_options(self):
        return {"city": self.intent.destination, "mode": self.intent.transport_mode}

    def describe(self, cache):
        matrix = cached_matrix(self.points, cache, **self.route_options)
        unavailable = unavailable_edges(self.points, cache, **self.route_options)
        old_days = {day.day_index: day for day in self.original.days} if self.original else {}
        return {
            "lodging_id": self.intent.lodging.poi_id,
            "required_ids": self.intent.must_visit_poi_ids if self.original is None else sorted(set().union(*self.required.values())),
            "preferences": self.intent.preferences,
            "move": self.move,
            "days": [{
                "day_index": day.index, "date": day.date.isoformat(),
                "constraints": day.constraints.model_dump(mode="json"),
                "required_ids": sorted(self.required.get(day.index, set())),
                "original_ids": [s.poi_id for s in old_days[day.index].stops] if day.index in old_days else [],
                "affected_ids": (self.affected or {}).get(day.index, []),
                "candidates": [{"poi_id": pid, "name": visit.poi.name,
                    "stay_min": visit.poi.visit_duration_min, "interests": visit.poi.interests,
                    "opening_windows": [w.model_dump(mode="json") for w in visit.hours],
                    "sources": {"opening": visit.opening_source, "duration": visit.poi.duration_source}}
                    for pid, visit in day.visits.items()],
            } for day in self.days],
            "travel_edges": [{"origin": a, "destination": b, "minutes": (edge.duration_s + 59) // 60}
                for (a, b), edge in matrix.items()],
            "unavailable_edges": [{"origin": a, "destination": b} for a, b in sorted(unavailable)],
        }

    def validate(self, draft: ItineraryDraft, cache) -> ValidationResult:
        conflicts = []

        def reject(code, message, day_index=None, poi_id=None):
            conflicts.append(ValidationConflict(code=code, message=message, day_index=day_index, poi_id=poi_id))

        proposed = {day.day_index: day for day in draft.days}
        if len(proposed) != len(draft.days) or set(proposed) != {day.index for day in self.days}:
            return ValidationResult(conflicts=[ValidationConflict(code="changed_locked_days",
                message="必须仅提交全部允许修改的日期，每个日期恰好一次。")])
        locked = {s.poi_id for day in self.original.days if day.day_index not in proposed for s in day.stops} if self.original else set()
        seen = set()
        plans = []
        matrix = cached_matrix(self.points, cache, **self.route_options)
        unavailable = unavailable_edges(self.points, cache, **self.route_options)
        for day in self.days:
            item = proposed[day.index]
            ids = list(item.stops)
            for pid in ids:
                if pid in seen or pid in locked:
                    reject("duplicate_with_other_day", "该景点已经安排在其他日期。", day.index, pid)
                seen.add(pid)
            missing = self.required.get(day.index, set()) - set(ids)
            if missing:
                reject("must_preserve", "缺少当天必须保留或明确要求移入的景点。", day.index, sorted(missing)[0])
            if self.original:
                before = self.original.days[day.index - 1]
                if (self.affected or {}).get(day.index) and not self.move and not set(ids) - {s.poi_id for s in before.stops}:
                    reject("no_replacement", "需要为受影响的停靠点提供至少一个新候选。", day.index)
                if not ids and not self.move:
                    reject("empty_day", "重排后的目标日需要至少一个可访问的景点。", day.index)
            checked = validate_day(day, item, self.intent.lodging.poi_id, matrix, unavailable=unavailable)
            conflicts.extend(checked.conflicts)
            plans.extend(checked.days)
        if not self.original:
            if missing := set(self.intent.must_visit_poi_ids) - seen:
                reject("missing_required", "首版行程遗漏了必去景点。", poi_id=sorted(missing)[0])
            if not seen:
                reject("empty_itinerary", "行程至少需要安排一个已核实的景点。")
        return ValidationResult(days=plans if not conflicts else [], conflicts=conflicts)


class ItineraryService:
    def __init__(self, data: ReplanData, open_tools, settings=None):
        self.data = data
        self.open_tools = open_tools
        self.settings = settings

    async def prepare(self, state) -> PlanningProblem | PlanResult:
        state = {**state, "draft": state.get("effective_draft", state["draft"])}
        run = Run.model_validate(state["run"])
        if run.kind == "plan":
            selected = state.get("selected_lodging")
            lodging = None if not selected else PoiDetails(selected["poi_id"], selected["name"], selected.get("address", ""),
                state["draft"]["destination"], Coordinate(selected["lng"], selected["lat"]), None, selected["source"])
            result = state.get("research_results", {}).get("attractions", {})
            candidate_ids = [item["poi_id"] for item in result.get("candidates", [])] if result else None
            async with self.open_tools() as tools:
                prepared = await PlanningFacts(tools, settings=self.settings, city=state["draft"]["destination"]).prepare(
                    TripDraft.model_validate(state["draft"]), candidate_ids=candidate_ids, lodging_candidate=lodging)
            if isinstance(prepared, PlanResult):
                return prepared
            return PlanningProblem(prepared.intent, prepared.problems, {})
        trip = TripPlan.model_validate(state["trip"])
        effective = TripDraft.model_validate(state["draft"])
        trip = trip.model_copy(update={"intent": trip.intent.model_copy(update={
            "transport_mode": effective.transport_mode or trip.intent.transport_mode,
            "pace": effective.pace or trip.intent.pace,
            "preferences": effective.preferences if effective.preferences is not None else trip.intent.preferences})})
        event = run.disruption
        indices = [event.affected_day, event.destination_day] if event.type == "move" else [event.affected_day]
        scopes = [self.data.scope(state, index) for index in indices]
        required = {scope.before.day_index: set(scope.preserve_required) for scope in scopes}
        if event.type == "move":
            required[event.affected_day].discard(event.target_poi_id)
            required[event.destination_day].add(event.target_poi_id)
            if event.target_poi_id not in scopes[1].problem.visits:
                return PlanResult(status="no_feasible_plan", draft=TripDraft.model_validate(state["draft"]),
                    issues=[Issue(code="move_poi_unavailable", message="指定景点在目标日期不可访问，请核对开放时间或调整日期。")])
            # Cross-day moves preserve the original set, except optional source/target stops the Agent explicitly drops.
            for scope in scopes:
                original = {s.poi_id for s in scope.before.stops}
                allowed = original | ({event.target_poi_id} if scope.before.day_index == event.destination_day else set())
                if scope.before.day_index == event.affected_day:
                    allowed.discard(event.target_poi_id)
                scope.problem = replace(scope.problem, visits={pid: v for pid, v in scope.problem.visits.items() if pid in allowed})
        return PlanningProblem(trip.intent, [scope.problem for scope in scopes], required,
            original=trip, affected={scope.before.day_index: scope.affected_ids for scope in scopes}, move=event.type == "move")

    @staticmethod
    def initial_trip(problem, days, draft):
        return TripPlan(intent=problem.intent, days=days, budget=summarize_budget(TripDraft.model_validate(draft)))
