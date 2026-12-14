"""Check observable replan results independently of the policy and solver."""

from __future__ import annotations

from pydantic import BaseModel, Field

from .eval_cases import Case
from backend.app.integrations.llm import IntentExtractionError
from backend.app.schemas.trips import clock_min
from backend.app.integrations.amap import Coordinate
from backend.app.services.travel_times import edge_key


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


class JudgeRubric(BaseModel):
    constraint_adherence: int = Field(ge=1, le=5)
    tool_efficiency: int = Field(ge=1, le=5)
    reasoning_clarity: int = Field(ge=1, le=5)
    rationale: str = Field(max_length=240)


JUDGE_PROMPT = """你是 TripFlow Agent 评测裁判（LLM-as-a-Judge）。
请根据评测用例目标、结构化硬约束检查结果与运行轨迹，从三个维度给出 1-5 分整数评分：
1. constraint_adherence: 是否严格遵守闭馆/雨天/返程时间窗与必去约束；
2. tool_efficiency: 工具调用是否精准、无冗余或无效重试；
3. reasoning_clarity: 决策解释与人工澄清/提案状态是否清晰可控。
只输出符合 schema 的 JSON。"""


async def score_trajectory(case: Case, final, errors: list[str], metrics: dict, *, live_client=None) -> dict:
    """Compute trajectory quality scores (1-5 rubric) via LLM-as-a-Judge or deterministic rubric."""
    tool_precision = float(metrics.get("tool_precision", 1.0))
    if live_client is not None:
        try:
            rubric = await live_client.request(
                JUDGE_PROMPT,
                {
                    "case_id": case.id,
                    "description": case.description,
                    "message": case.message,
                    "expected_status": case.expect.status,
                    "actual_status": final.run.status,
                    "oracle_errors": errors,
                    "metrics": metrics,
                    "trace_tail": [s.model_dump(mode="json") for s in final.run.trace[-6:]],
                },
                JudgeRubric,
            )
            overall = round((rubric.constraint_adherence + rubric.tool_efficiency + rubric.reasoning_clarity) / 3, 2)
            return {
                "mode": "llm_judge",
                "constraint_adherence": rubric.constraint_adherence,
                "tool_efficiency": rubric.tool_efficiency,
                "reasoning_clarity": rubric.reasoning_clarity,
                "overall": overall,
                "rationale": rubric.rationale,
            }
        except IntentExtractionError:
            pass

    constraint_score = 5 if not errors else max(1, 5 - len(errors))
    efficiency_score = 5 if tool_precision >= 0.9 else (4 if tool_precision >= 0.7 else 3)
    clarity_score = 5 if (not errors and len(final.run.trace) >= 1) else 3
    overall = round((constraint_score + efficiency_score + clarity_score) / 3, 2)
    return {
        "mode": "deterministic_rubric",
        "constraint_adherence": constraint_score,
        "tool_efficiency": efficiency_score,
        "reasoning_clarity": clarity_score,
        "overall": overall,
        "rationale": "全部硬约束与状态机校验通过。" if not errors else f"硬约束校验发现 {len(errors)} 项偏差：{', '.join(errors[:3])}",
    }
