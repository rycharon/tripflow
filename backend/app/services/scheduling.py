"""Deterministic scheduling on a directed travel matrix."""

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from functools import cache
from itertools import permutations

from backend.app.schemas.trips import CatalogPoi, DayConstraints, DayPlan, OpenHours, Stop, clock_min, clock_text
from backend.app.integrations.amap import TravelTime

MAX_STOPS_PER_DAY = 4
TravelMatrix = Mapping[tuple[str, str], TravelTime]


@dataclass(frozen=True)
class Visit:
    poi: CatalogPoi
    hours: tuple[OpenHours, ...]
    opening_source: str


@dataclass(frozen=True)
class DayProblem:
    index: int
    date: date
    constraints: DayConstraints
    visits: Mapping[str, Visit]


@dataclass(frozen=True)
class DaySolution:
    plan: DayPlan | None
    reason: str | None = None


def _arrival_slot(arrival: int, duration: int, windows: Sequence[OpenHours]) -> int | None:
    for window in sorted(windows, key=lambda item: clock_min(item.opens)):
        start = max(arrival, clock_min(window.opens))
        if window.last_entry is not None and start > clock_min(window.last_entry):
            continue
        if start + duration <= clock_min(window.closes):
            return start
    return None


def _simulate(
    order: tuple[Visit, ...], day: DayProblem, lodging_id: str, matrix: TravelMatrix
) -> DaySolution:
    now = clock_min(day.constraints.start_at)
    active = commute_min = commute_s = 0
    previous = lodging_id
    stops = []
    for visit in order:
        poi = visit.poi
        leg = matrix.get((previous, poi.poi_id))
        if leg is None:
            return DaySolution(None, "missing_travel_time")
        minutes = (leg.duration_s + 59) // 60
        arrival = now + minutes
        start = _arrival_slot(arrival, poi.visit_duration_min, visit.hours)
        if start is None:
            return DaySolution(None, "opening_window_conflict")
        now = start + poi.visit_duration_min
        stops.append(Stop(
            poi_id=poi.poi_id, name=poi.name, lng=poi.coordinate.lng, lat=poi.coordinate.lat,
            arrival_time=clock_text(arrival), visit_start_time=clock_text(start),
            departure_time=clock_text(now), commute_from_prev_min=minutes,
            sources={"location": poi.location_source, "opening": visit.opening_source,
                     "duration": poi.duration_source, "commute": leg.source},
        ))
        active += minutes + poi.visit_duration_min
        commute_min += minutes
        commute_s += leg.duration_s
        previous = poi.poi_id

    if order:
        return_leg = matrix.get((previous, lodging_id))
        if return_leg is None:
            return DaySolution(None, "missing_travel_time")
        minutes = (return_leg.duration_s + 59) // 60
        now += minutes
        active += minutes
        commute_min += minutes
        commute_s += return_leg.duration_s
    if now > clock_min(day.constraints.return_by):
        return DaySolution(None, "return_time_conflict")
    if active > day.constraints.active_limit_min:
        return DaySolution(None, "active_limit_conflict")
    return DaySolution(DayPlan(
        day_index=day.index, date=day.date, constraints=day.constraints, stops=stops,
        total_commute_min=commute_min, total_commute_s=commute_s, active_min=active,
        return_time=clock_text(now),
    ))


def solve_day(
    day: DayProblem, poi_ids: Sequence[str], lodging_id: str, matrix: TravelMatrix
) -> DaySolution:
    """Choose the feasible ordering with the lowest total directed commute time."""
    if len(poi_ids) > MAX_STOPS_PER_DAY or len(set(poi_ids)) != len(poi_ids):
        return DaySolution(None, "invalid_stop_set")

    visits = []
    for poi_id in sorted(poi_ids):
        visit = day.visits.get(poi_id)
        if visit is None or not visit.hours:
            return DaySolution(None, "closed_or_unverified")
        if day.constraints.indoor_only and visit.poi.exposure != "indoor":
            return DaySolution(None, "indoor_required")
        visits.append(visit)
    outcomes = [_simulate(order, day, lodging_id, matrix) for order in permutations(visits)]
    feasible = [result.plan for result in outcomes if result.plan is not None]
    if not feasible:
        reasons = Counter(result.reason for result in outcomes)
        return DaySolution(None, reasons.most_common(1)[0][0])
    best = min(feasible, key=lambda plan: (plan.total_commute_s, plan.return_time))
    return DaySolution(best)


def allocate_days(
    days: Sequence[DayProblem], candidates: Sequence[CatalogPoi], must_ids: Sequence[str],
    preferences: Sequence[str], lodging_id: str, matrix: TravelMatrix,
) -> list[DayPlan] | None:
    """Place required stops first, then insert optional stops in preference order."""
    @cache
    def solve(index: int, ids: tuple[str, ...]) -> DayPlan | None:
        return solve_day(days[index], ids, lodging_id, matrix).plan

    def possible_placements(groups: list[tuple[str, ...]], poi_id: str):
        options = []
        for index, group in enumerate(groups):
            if poi_id not in days[index].visits or len(group) >= MAX_STOPS_PER_DAY:
                continue
            expanded = tuple(sorted((*group, poi_id)))
            current, updated = solve(index, group), solve(index, expanded)
            if updated is not None and current is not None:
                options.append((bool(group), updated.total_commute_s - current.total_commute_s,
                                index, expanded))
        return sorted(options)

    def put_required(position: int, groups: list[tuple[str, ...]]) -> list[tuple[str, ...]] | None:
        if position == len(required):
            return groups
        for _, _, index, expanded in possible_placements(groups, required[position]):
            attempt = groups.copy()
            attempt[index] = expanded
            assigned = put_required(position + 1, attempt)
            if assigned is not None:
                return assigned
        return None

    places = {poi.poi_id: poi for poi in candidates}
    count_days = {
        poi_id: sum(poi_id in day.visits for day in days)
        for poi_id in places
    }
    if len(must_ids) > len(days) * MAX_STOPS_PER_DAY or any(pid not in places for pid in must_ids):
        return None
    required = sorted(must_ids, key=lambda pid: (count_days[pid], -places[pid].visit_duration_min, pid))
    groups = put_required(0, [() for _ in days])
    if groups is None:
        return None

    optional = [poi for poi in candidates if poi.poi_id not in must_ids]
    optional.sort(key=lambda poi: (
        -sum(any(pref in tag or tag in pref for tag in poi.interests) for pref in preferences),
        count_days[poi.poi_id], poi.poi_id,
    ))
    for poi in optional:
        options = possible_placements(groups, poi.poi_id)
        if options:
            _, _, index, expanded = options[0]
            groups[index] = expanded
    plans = []
    for index, group in enumerate(groups):
        plan = solve(index, group)
        assert plan is not None
        plans.append(plan)
    return plans
