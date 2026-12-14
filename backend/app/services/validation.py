"""Check Agent-authored stop order and derive exact schedules without reordering or choosing stops."""

from backend.app.schemas.itineraries import DraftDay, ValidationConflict, ValidationResult
from backend.app.schemas.trips import DayPlan, Stop, clock_min, clock_text
from backend.app.services.scheduling import DayProblem, TravelMatrix


def validate_day(
    problem: DayProblem,
    draft: DraftDay,
    lodging_id: str,
    matrix: TravelMatrix,
    *,
    unavailable: set[tuple[str, str]] | tuple = (),
) -> ValidationResult:
    conflicts = []

    def reject(code, message, poi_id=None, expected=None, actual=None):
        conflicts.append(ValidationConflict(code=code, message=message, day_index=problem.index,
            poi_id=poi_id, expected=expected, actual=actual))

    if draft.day_index != problem.index or draft.date != problem.date:
        reject("wrong_target_day", "草案日期与允许修改的日期不一致。")
    ids = list(draft.stops)
    if len(ids) != len(set(ids)):
        reject("duplicate_poi", "同一天不能重复安排同一景点。")
    now = clock_min(problem.constraints.start_at)
    active = commute_min = commute_s = 0
    previous = lodging_id
    prev_name = "住宿地点"
    stops = []
    for pid in draft.stops:
        visit = problem.visits.get(pid)
        if visit is None or not visit.hours:
            reject("closed_or_unverified", "该景点当天不可访问或缺少已核实的开放信息。", pid)
            continue
        if problem.constraints.indoor_only and visit.poi.exposure != "indoor":
            reject("indoor_required", "当天要求室内活动，该景点不满足条件。", pid)
        edge = matrix.get((previous, pid))
        if edge is None:
            if (previous, pid) in unavailable:
                reject("route_unavailable", f"从 {prev_name}({previous}) 到 {visit.poi.name}({pid}) 当前出行方式无可用路线，请更换景点或调整顺序。", pid)
            else:
                reject("missing_travel_time", "缺少该方向、出行方式的交通耗时，请先查询交通。", pid)
            continue
        minutes = (edge.duration_s + 59) // 60
        arrival = now + minutes
        start = None
        for window in sorted(visit.hours, key=lambda w: clock_min(w.opens)):
            candidate = max(arrival, clock_min(window.opens))
            last_entry = clock_min(window.last_entry or window.closes)
            if candidate <= last_entry and candidate + visit.poi.visit_duration_min <= clock_min(window.closes):
                start = candidate
                break
        if start is None:
            windows = " / ".join(f"{w.opens}-{w.closes}（最晚入场 {w.last_entry or w.closes}）" for w in visit.hours)
            reject(
                "opening_window_conflict",
                f"按当前顺序于 {clock_text(arrival)} 到达，无法完整游览（需 {visit.poi.visit_duration_min} 分钟，开放窗口：{windows}）。",
                pid,
            )
            continue
        end = start + visit.poi.visit_duration_min
        stops.append(Stop(poi_id=pid, name=visit.poi.name, lng=visit.poi.coordinate.lng,
            lat=visit.poi.coordinate.lat, arrival_time=clock_text(arrival),
            visit_start_time=clock_text(start), departure_time=clock_text(end),
            commute_from_prev_min=minutes, sources={"location": visit.poi.location_source,
                "opening": visit.opening_source, "duration": visit.poi.duration_source, "commute": edge.source}))
        now, previous, prev_name = end, pid, visit.poi.name
        active += minutes + visit.poi.visit_duration_min
        commute_min += minutes
        commute_s += edge.duration_s
    if draft.stops:
        edge = matrix.get((previous, lodging_id))
        if edge is None:
            if (previous, lodging_id) in unavailable:
                reject("route_unavailable", f"从 {prev_name}({previous}) 返回住宿当前出行方式无可用路线，请更换该日最后一站或调整顺序。")
            else:
                reject("missing_travel_time", "缺少返回住宿地点的交通耗时。")
        else:
            minutes = (edge.duration_s + 59) // 60
            now += minutes
            active += minutes
            commute_min += minutes
            commute_s += edge.duration_s
    if now > clock_min(problem.constraints.return_by):
        reject("return_time_conflict", f"无法在 {problem.constraints.return_by} 前返回住宿。",
            expected=problem.constraints.return_by, actual=clock_text(now))
    if active > problem.constraints.active_limit_min:
        reject("active_limit_conflict", "游览及交通时间超过每日活动上限。",
            expected=str(problem.constraints.active_limit_min), actual=str(active))
    if conflicts:
        return ValidationResult(conflicts=conflicts)
    return ValidationResult(days=[DayPlan(day_index=problem.index, date=problem.date,
        constraints=problem.constraints, stops=stops, total_commute_min=commute_min,
        total_commute_s=commute_s, active_min=active, return_time=clock_text(now))])


def draft_from_day(day: DayPlan) -> DraftDay:
    """Recheck the saved proposal deterministically from the Agent-authored stop order."""
    return DraftDay(day_index=day.day_index, date=day.date, stops=[stop.poi_id for stop in day.stops])
