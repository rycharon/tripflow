"""Resolve travel changes and build scheduling problems for affected days."""

from dataclasses import dataclass
from math import cos, hypot, radians

from backend.app.services.scheduling import DayProblem, Visit, solve_day
from backend.app.services.planning import _label, summarize_budget
from backend.app.schemas.trips import BudgetSummary, CatalogPoi, DayPlan, Issue, TripDraft, TripPlan, clock_min, clock_text
from backend.app.integrations.amap import Coordinate, TravelTime
from backend.app.integrations.fixture import load_city_catalog, load_city_fixture
from backend.app.schemas.workflow import ChangePatch, Disruption, RequestedConstraints, Run, WorkflowState


def resolve_change(patch: ChangePatch, trip: TripPlan):
    if patch.type is None:
        return Issue(code="missing_event", message="请说明是下雨、景点闭馆、出发延误，还是要移动某个景点。")
    if patch.affected_day is None:
        return Issue(code="missing_day", message="这次变动影响行程的第几天？")
    if not 1 <= patch.affected_day <= len(trip.days):
        return Issue(code="invalid_day", message=f"请选择行程的第 1～{len(trip.days)} 天。")
    target = None
    day = trip.days[patch.affected_day - 1]
    if patch.type in ("closure", "move"):
        if not patch.target_poi:
            purpose = "要移动" if patch.type == "move" else "当天关闭"
            return Issue(code="missing_poi", message=f"{purpose}的是哪个景点？请提供景点名称。")
        name = _label(patch.target_poi)
        exact = [stop for stop in day.stops if name in (_label(stop.name), _label(stop.poi_id))]
        matches = exact or [stop for stop in day.stops if name in _label(stop.name)]
        if len(matches) > 1:
            return Issue(code="ambiguous_poi", message="有多个地点符合描述，请提供完整名称。")
        if not matches:
            return Issue(code="poi_not_in_day", message="指定的景点不在这一天的行程中。")
        target = matches[0].poi_id
    destination = None
    if patch.type == "move":
        destination = patch.destination_day
        if destination is None:
            return Issue(code="missing_destination_day", message="希望把该景点移到行程的第几天？")
        if not 1 <= destination <= len(trip.days):
            return Issue(code="invalid_day", message=f"目标日期须为行程的第 1～{len(trip.days)} 天。")
        if destination == patch.affected_day:
            return Issue(code="same_destination_day", message="请选择与原日期不同的目标日期。")
    return Disruption(type=patch.type, affected_day=patch.affected_day, target_poi_id=target,
                      destination_day=destination)


def resolve_constraints(patch: ChangePatch, before: DayPlan):
    if patch.unresolved_return:
        return Issue(code="missing_return_time", message="当天最晚需要几点回到住宿地点？请提供具体时间。")
    if patch.return_by is not None:
        try:
            if clock_min(patch.return_by) <= clock_min(before.constraints.start_at):
                raise ValueError
        except ValueError:
            return Issue(code="invalid_return_time", message="请提供晚于当天出发时间的返程截止时间，如 16:30。")
    start_at = None
    if patch.type == "delay":
        if patch.start_at is None and patch.delay_minutes is None:
            return Issue(code="missing_departure_time", message="当天最早几点能从住宿出发？也可以提供延误的分钟数。")
        old_start = clock_min(before.constraints.start_at)
        try:
            start = clock_min(patch.start_at) if patch.start_at is not None else old_start + patch.delay_minutes
            if start <= old_start:
                raise ValueError
        except ValueError:
            return Issue(code="invalid_departure_time", message="请提供晚于原定出发时间的时刻，如 11:00。")
        start_at = clock_text(min(start, 24 * 60))
    return RequestedConstraints(
        start_at=start_at, return_by=patch.return_by, indoor_only=patch.indoor_only,
        replacement_indoor_only=patch.replacement_indoor_only,
    )


def _distance_m(point: Coordinate, center: Coordinate) -> float:
    scale = 111_200
    longitude = (point.lng - center.lng) * scale * cos(radians(center.lat))
    latitude = (point.lat - center.lat) * scale
    return hypot(longitude, latitude)


@dataclass
class ReplanScope:
    trip: TripPlan
    before: DayPlan
    problem: DayProblem
    center: Coordinate
    affected_ids: list[str]
    preserve_required: list[str]
    candidates: list[dict]
    points: dict[str, Coordinate]
    suggested_search_terms: list[str]

    def impossibility(self) -> Issue | None:
        constraints = self.problem.constraints
        if clock_min(constraints.start_at) >= clock_min(constraints.return_by):
            return Issue(code="departure_after_deadline", message=(
                f"最早出发时间为 {constraints.start_at}，不早于返程时限 {constraints.return_by}。"
            ))
        if not self.preserve_required:
            return None
        available = self.problem.visits.keys()
        if any(pid not in available for pid in self.preserve_required):
            return None  # A user may be able to verify missing opening data.
        lodging_id = self.trip.intent.lodging.poi_id
        ids = [lodging_id, *self.preserve_required]
        optimistic_matrix = {
            (origin, destination): TravelTime(0, 0, "lower_bound")
            for origin in ids for destination in ids if origin != destination
        }
        if solve_day(self.problem, self.preserve_required, lodging_id, optimistic_matrix).plan is None:
            names = "、".join(self.problem.visits[pid].poi.name for pid in self.preserve_required)
            return Issue(code="required_time_conflict", message=(
                f"即使不计通勤，也无法在 {constraints.start_at} 至 {constraints.return_by} 之间"
                f"满足必去景点「{names}」的开放时段和完整停留要求。"
            ))
        return None

    def decision_context(self, state: WorkflowState, limit: int):
        run = Run.model_validate(state["run"])
        return {
            "city": self.trip.intent.destination,
            "day": self.before.day_index,
            "original_ids": [stop.poi_id for stop in self.before.stops],
            "affected_ids": self.affected_ids,
            "preserve_required": self.preserve_required,
            "candidates": self.candidates,
            "searched": bool(state.get("searches")),
            "searches": [
                {"keywords": key.partition(":")[2], "hit_count": len(hits)}
                for key, hits in state.get("searches", {}).items()
            ],
            "suggested_search_terms": self.suggested_search_terms,
            "submitted": state.get("submitted", []),
            "requested_constraints": run.requested_constraints.model_dump(mode="json"),
            "time_limits": self.problem.constraints.model_dump(mode="json"),
            "preferences": self.trip.intent.preferences,
            "feedback": [issue.model_dump() for issue in run.issues],
            "usage": {"steps": state.get("decision_steps", 0), "step_limit": limit},
        }


class ReplanData:
    def __init__(self, fixture: bool):
        self.fixture = fixture
        self._catalogs = {}
        self._overrides = {}
        self.catalog = self.catalog_for("南京")

    def catalog_for(self, city):
        if city not in self._catalogs:
            self._catalogs[city] = {item["poi_id"]: CatalogPoi.model_validate(item)
                                    for item in load_city_catalog(city)["pois"]}
        return self._catalogs[city]

    def overrides_for(self, city):
        if not self.fixture:
            return {}
        if city not in self._overrides:
            self._overrides[city] = load_city_fixture(city).get("opening_overrides", {})
        return self._overrides[city]

    def scope(self, state: WorkflowState, day_index: int | None = None) -> ReplanScope:
        trip = TripPlan.model_validate(state["trip"])
        catalog = self.catalog_for(trip.intent.destination)
        overrides = self.overrides_for(trip.intent.destination)
        run = Run.model_validate(state["run"])
        event, requested = run.disruption, run.requested_constraints
        assert event is not None and requested is not None
        before = trip.days[(day_index or event.affected_day) - 1]
        source_day = trip.days[event.affected_day - 1]
        moved_in = event.target_poi_id if event.type == "move" and before.day_index == event.destination_day else None
        moved_out = event.target_poi_id if event.type == "move" and before.day_index == event.affected_day else None
        if moved_in is not None:
            requested = RequestedConstraints()
        old_stops = {stop.poi_id: stop for stop in before.stops}
        reserved = {stop.poi_id for day in trip.days if day.day_index != before.day_index for stop in day.stops}
        reserved.discard(moved_in)
        closed = set(state.get("closures", {}).get(before.date.isoformat(), []))
        closed.update(overrides.get(before.date.isoformat(), {}))
        lodging = trip.intent.lodging
        destination = Coordinate(lodging.lng, lodging.lat)
        indoor = requested.indoor_only
        if indoor is None:
            indoor = before.constraints.indoor_only or event.type == "rain"
        constraints = before.constraints.model_copy(update={
            "start_at": requested.start_at or before.constraints.start_at,
            "indoor_only": indoor,
            "return_by": requested.return_by or before.constraints.return_by,
        })
        all_known = dict(catalog)
        retained_stops = dict(old_stops)
        if moved_in is not None:
            retained_stops[moved_in] = next(stop for stop in source_day.stops if stop.poi_id == moved_in)
        for poi_id, stop in retained_stops.items():
            if poi_id not in all_known:
                all_known[poi_id] = CatalogPoi(
                    poi_id=poi_id, name=stop.name, address="", coordinate=Coordinate(stop.lng, stop.lat),
                    exposure="unknown", visit_duration_min=max(1, clock_min(stop.departure_time) - clock_min(stop.visit_start_time)),
                    location_source=stop.sources.get("location", "amap"),
                    duration_source=stop.sources.get("duration", "default_estimate"),
                )
        details = state.get("details", {})
        for poi_id, detail in details.items():
            if poi_id not in all_known and not detail.get("unavailable"):
                all_known[poi_id] = CatalogPoi(
                    poi_id=poi_id, name=detail["name"], address=detail["address"],
                    coordinate=detail["coordinate"], exposure="unknown", visit_duration_min=60,
                    location_source=detail["source"], duration_source="default_estimate",
                )
        change = ChangePatch.model_validate(state.get("change", {}))
        indoor_names = {_label(name) for name in change.confirmed_indoor_pois or []}
        verified_indoor = set(state.get("indoor_verified", []))
        for pid, poi in all_known.items():
            if poi.exposure == "unknown" and (pid in verified_indoor or _label(poi.name) in indoor_names):
                all_known[pid] = poi.model_copy(update={"exposure": "indoor"})
        affected = [pid for pid in old_stops if pid in closed or
                    (indoor and all_known[pid].exposure != "indoor")]
        anchor = old_stops.get(event.target_poi_id) or next((old_stops[pid] for pid in affected), None)
        center = Coordinate(anchor.lng, anchor.lat) if anchor else destination
        searches = state.get("searches", {})
        found = {hit["poi_id"]: hit for hits in searches.values() for hit in hits}
        confirmed = [
            *(TripDraft.model_validate(state.get("draft", {})).confirmed_openings or []),
            *(change.confirmed_openings or []),
        ]

        visits = {}
        candidates = []
        suggested = []
        for pid, poi in all_known.items():
            if pid in closed or pid in reserved or pid == moved_out:
                continue

            if (indoor or (pid not in old_stops and requested.replacement_indoor_only)) and poi.exposure != "indoor":
                continue
            hours, source = (), "user_confirmed"
            if poi.opening is None:
                labels = {_label(name) for name in (poi.name, *poi.aliases)}
                hours = tuple(item for item in confirmed if item.date == before.date and _label(item.poi_name) in labels)
            elif before.date.isoweekday() not in poi.opening.closed_weekdays:
                hours = tuple(window for window in poi.opening.windows if window.applies(before.date))
                source = poi.opening.source_url
            if hours:
                distance = _distance_m(poi.coordinate, center)
                if pid not in retained_stops and pid not in found and distance > 2_000:
                    if distance <= 3_500:
                        suggested.append((distance, poi.name))
                    continue
                visits[pid] = Visit(poi, hours, source)
                candidates.append({"poi_id": pid, "name": poi.name, "exposure": poi.exposure,
                                   "verified": True, "detail_checked": True,
                                   "stay_min": poi.visit_duration_min,
                                   "nearby_m": round(distance)})
        for pid, hit in found.items():
            if pid in closed or pid in reserved or pid in catalog or pid in visits:
                continue
            detail = details.get(pid, {})
            if detail.get("unavailable"):
                continue
            candidates.append({"poi_id": pid, "name": hit["name"], "exposure": "unknown",
                               "verified": False, "detail_checked": pid in details,
                               "reported_hours": detail.get("opening_hours_text"),
                               "missing": "需要核实开放时间和室内外属性" if indoor or requested.replacement_indoor_only
                               else "需要核实开放时间"})
        candidates.sort(key=lambda item: (not item["verified"], item.get("nearby_m", 0), item["poi_id"]))
        preserve = [pid for pid in trip.intent.must_visit_poi_ids if pid in old_stops and pid not in affected]
        return ReplanScope(trip, before, DayProblem(before.day_index, before.date, constraints, visits),
                           center, affected, preserve, candidates, {lodging.poi_id: destination},
                           [name for _, name in sorted(suggested)])


def budget_after(draft: TripDraft, days: list[tuple[DayPlan, DayPlan]], previous: BudgetSummary):
    changed = set()
    old_ids, new_ids = [], []
    for before, after in days:
        before_ids = [item.poi_id for item in before.stops]
        after_ids = [item.poi_id for item in after.stops]
        old_ids.extend(before_ids)
        new_ids.extend(after_ids)
        if before_ids != after_ids or before.total_commute_s != after.total_commute_s:
            changed.add("local_transport")
    if sorted(old_ids) != sorted(new_ids):
        changed.add("tickets")

    updated = draft.model_copy(update={
        "expenses": [expense for expense in draft.expenses or []
                     if not (expense.estimated and expense.category in changed)],
    })
    result = summarize_budget(updated)
    pending = set(previous.missing_items) & {"tickets", "local_transport"}
    return updated, result.model_copy(update={
        "needs_confirmation": result.needs_confirmation or bool(changed or pending),
        "missing_items": sorted(set(result.missing_items) | changed | pending),
    })
