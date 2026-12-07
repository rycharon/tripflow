"""Check observable replan results independently of the policy and solver."""

from .cases import Case
from backend.app.state import clock_min
from backend.app.tools.amap import Coordinate
from backend.app.tools.routes import edge_key


def check_day(day, before, case, seed, catalog, opening_overrides):
    failures = []
    poi_ids = [stop.poi_id for stop in day.stops]
    old_ids = {stop.poi_id for stop in before.stops}
    locked = {stop["poi_id"] for other in seed["trip"]["days"]
              if other["day_index"] != before.day_index for stop in other["stops"]}
    required = set(seed["trip"]["intent"]["must_visit_poi_ids"]) & old_ids
    expected_required = required - set(case.expect.removed_required)
    target = case.change.target_poi

    if not 1 <= len(poi_ids) <= 4 or len(set(poi_ids)) != len(poi_ids):
        failures.append("invalid_stops")
    if day.day_index != before.day_index or day.date != before.date:
        failures.append("wrong_target_day")
    if locked & set(poi_ids):
        failures.append("duplicate_with_other_day")
    if not expected_required <= set(poi_ids) or target in poi_ids:
        failures.append("required_or_closed_poi")
    if (target or case.change.indoor_only) and not set(poi_ids) - old_ids:
        removed = target or any(catalog[pid].exposure != "indoor" for pid in old_ids)
        if removed:
            failures.append("no_replacement")
    if case.change.return_by and day.constraints.return_by != case.change.return_by:
        failures.append("missing_return_constraint")
    if case.change.indoor_only and not day.constraints.indoor_only:
        failures.append("missing_indoor_constraint")
    if day.constraints.start_at != before.constraints.start_at or day.constraints.active_limit_min != before.constraints.active_limit_min:
        failures.append("changed_day_limits")

    anchor = seed["trip"]["intent"]["lodging"]
    lodging = Coordinate(anchor["lng"], anchor["lat"])
    now = clock_min(day.constraints.start_at)
    active = minutes = seconds = 0
    cursor = lodging
    for stop in day.stops:
        poi = catalog.get(stop.poi_id)
        if poi is None or poi.opening is None:
            failures.append("unverified_poi")
            return failures
        if (case.change.indoor_only or (case.change.replacement_indoor_only and stop.poi_id not in old_ids)) and poi.exposure != "indoor":
            failures.append("non_indoor_candidate")
        point = Coordinate(stop.lng, stop.lat)
        if point != poi.coordinate:
            failures.append("wrong_coordinates")
        edge = seed["travel_cache"].get(edge_key(cursor, point))
        if edge is None:
            failures.append("uncertified_travel_edge")
            return failures
        travel = (edge["duration_s"] + 59) // 60
        arrival = clock_min(stop.arrival_time)
        visit_start = clock_min(stop.visit_start_time)
        departure = clock_min(stop.departure_time)
        if arrival != now + travel or stop.commute_from_prev_min != travel or visit_start < arrival:
            failures.append("wrong_timeline")
        if departure - visit_start != poi.visit_duration_min:
            failures.append("visit_duration")
        if (opening_overrides.get(day.date.isoformat(), {}).get(stop.poi_id) == "closed"
                or day.date.isoweekday() in poi.opening.closed_weekdays
                or not any(
                    window.applies(day.date)
                    and clock_min(window.opens) <= visit_start <= clock_min(window.last_entry or window.closes)
                    and departure <= clock_min(window.closes)
                    for window in poi.opening.windows
                )):
            failures.append("opening_window")
        active += travel + poi.visit_duration_min
        minutes += travel
        seconds += edge["duration_s"]
        now, cursor = departure, point
    if day.stops:
        edge = seed["travel_cache"].get(edge_key(cursor, lodging))
        if edge is None:
            failures.append("uncertified_return_edge")
            return failures
        travel = (edge["duration_s"] + 59) // 60
        now += travel
        active += travel
        minutes += travel
        seconds += edge["duration_s"]
    if now != clock_min(day.return_time) or now > clock_min(day.constraints.return_by):
        failures.append("return_time")
    if (active != day.active_min or minutes != day.total_commute_min or seconds != day.total_commute_s
            or active > day.constraints.active_limit_min):
        failures.append("duration_totals")
    return failures


def judge(case: Case, seed, first, final, duplicate_rejected, catalog, opening_overrides):
    errors = []
    if first.trip is None or final.trip is None:
        return ["missing_committed_trip"]
    expected = case.expect
    if first.run.status != expected.status:
        errors.append(f"status:{first.run.status}")
    final_expected = expected.final_status or expected.status
    if expected.final_status and final.run.status != final_expected:
        errors.append(f"final_status:{final.run.status}")
    if expected.issue and expected.issue not in {issue.code for issue in first.run.issues}:
        errors.append("missing_expected_issue")
    if expected.reason_any:
        details = " ".join([
            *(issue.message for issue in first.run.issues),
            *(step.summary for step in first.run.trace if step.status in ("rejected", "error")),
            first.run.pending.message if first.run.pending else "",
        ])
        if not any(token in details for token in expected.reason_any):
            errors.append("missing_explanation")

    if first.run.disruption is None or first.run.disruption.affected_day != case.change.affected_day:
        errors.append("missing_disruption")
    elif case.change.target_poi and first.run.disruption.target_poi_id != case.change.target_poi:
        errors.append("wrong_disruption")
    if expected.status in ("needs_clarification", "awaiting_confirmation"):
        kind = "clarification" if expected.status == "needs_clarification" else "confirmation"
        if first.run.pending is None or first.run.pending.type != kind:
            errors.append("missing_pending_request")
    if expected.status != "completed" and (first.version != seed["version"]
                                          or first.trip.model_dump(mode="json") != seed["trip"]):
        errors.append("changed_before_authorization")
    if final_expected != "completed":
        if final.version != seed["version"] or final.trip.model_dump(mode="json") != seed["trip"]:
            errors.append("changed_on_non_commit")
    elif final.version != seed["version"] + 1:
        errors.append("incorrect_commit_version")
    if case.follow_up and final.run.pending is not None:
        errors.append("pending_not_consumed")
    if case.follow_up and final.run.run_id != first.run.run_id:
        errors.append("different_run_on_resume")
    if case.follow_up == "approve" and duplicate_rejected is not True:
        errors.append("duplicate_approval_not_rejected")

    index = case.change.affected_day - 1
    if expected.status in ("completed", "awaiting_confirmation"):
        proposal = first.run.proposal
        if proposal is None:
            errors.append("missing_proposal")
        else:
            if proposal.before_day.model_dump(mode="json") != seed["trip"]["days"][index]:
                errors.append("incorrect_proposal_base")
            if sorted(proposal.removed_must_visit_ids) != sorted(expected.removed_required):
                errors.append("incorrect_required_removal")
            errors.extend(check_day(proposal.after_day, proposal.before_day, case, seed, catalog, opening_overrides))
    if final.run.status == "completed":
        actual = final.trip.model_dump(mode="json")
        if (len(actual["days"]) != len(seed["trip"]["days"])
                or any(day != seed["trip"]["days"][i] for i, day in enumerate(actual["days"]) if i != index)):
            errors.append("changed_locked_days")
        intent = seed["trip"]["intent"]
        expected_ids = [pid for pid in intent["must_visit_poi_ids"] if pid not in expected.removed_required]
        if actual["intent"] != {**intent, "must_visit_poi_ids": expected_ids}:
            errors.append("unexpected_intent_change")
        if first.run.proposal and (
            final.trip.days[index] != first.run.proposal.after_day
            or final.trip.budget != first.run.proposal.budget_after
        ):
            errors.append("committed_proposal_mismatch")
    return list(dict.fromkeys(errors))
