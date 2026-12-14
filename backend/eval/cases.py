"""Live end-to-end evaluation cases covering planning, HITL, replanning, and memory."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Coroutine
from uuid import uuid4

from backend.app.memory.store import PreferenceStore
from backend.app.schemas.workflow import ReplanRequest, ResumeRequest, Snapshot
from backend.app.storage.catalog import CatalogStore


def upcoming_weekday(iso_weekday: int, *, min_days_ahead: int = 7) -> date:
    """Return the first date >= min_days_ahead days from today matching iso_weekday (1=Mon..7=Sun)."""
    base = datetime.now(timezone(timedelta(hours=8))).date() + timedelta(days=min_days_ahead)
    offset = (iso_weekday - base.isoweekday()) % 7
    return base + timedelta(days=offset)


def _visited_ids(snapshot: Snapshot) -> list[str]:
    if snapshot.trip is None:
        return []
    return [stop.poi_id for day in snapshot.trip.days for stop in day.stops]


def _check_trip_constraints(snapshot: Snapshot, *, expected_days: int) -> list[str]:
    errors: list[str] = []
    if snapshot.run.status != "completed" or snapshot.trip is None:
        return [f"expected completed trip, got status={snapshot.run.status}"]
    if len(snapshot.trip.days) != expected_days:
        errors.append(f"expected {expected_days} days, got {len(snapshot.trip.days)}")
    for day in snapshot.trip.days:
        if day.active_min > day.constraints.active_limit_min:
            errors.append(f"day {day.day_index} active_min {day.active_min} > {day.constraints.active_limit_min}")
        if day.return_time > day.constraints.return_by:
            errors.append(f"day {day.day_index} return_time {day.return_time} > {day.constraints.return_by}")
    return errors


@dataclass
class LiveEvalCase:
    case_id: str
    category: str
    description: str
    runner: Callable[[Any, Any], Coroutine[Any, Any, tuple[list[Snapshot], list[str]]]]


async def _case_nanjing_monday_closure(sessions, settings) -> tuple[list[Snapshot], list[str]]:
    mon = upcoming_weekday(1)
    msg = f"{mon.year}年{mon.month}月{mon.day}日起南京玩三天，住南京新街口中央商城轻居酒店，喜欢历史，南京博物院必去，行程轻松，预算1200元。"
    snap = await sessions.create(msg)
    errors = _check_trip_constraints(snap, expected_days=3)
    if snap.version != 1:
        errors.append(f"expected version=1, got {snap.version}")
    if snap.trip:
        if "B001907TGR" not in _visited_ids(snap):
            errors.append("missing required Nanjing Museum (B001907TGR)")
        monday_stops = [s.poi_id for s in snap.trip.days[0].stops]
        if "B001907TGR" in monday_stops:
            errors.append("scheduled Nanjing Museum on Monday closed weekday")
    return [snap], errors


async def _case_suzhou_transit(sessions, settings) -> tuple[list[Snapshot], list[str]]:
    tue = upcoming_weekday(2)
    msg = f"{tue.year}年{tue.month}月{tue.day}日起苏州玩两天，住苏州观前街平江路亚朵S酒店，苏州博物馆必去，公交地铁出行，喜欢园林，行程轻松。"
    snap = await sessions.create(msg)
    errors = _check_trip_constraints(snap, expected_days=2)
    if snap.trip:
        if snap.trip.intent.transport_mode != "transit":
            errors.append(f"expected transit mode, got {snap.trip.intent.transport_mode}")
        if "B020001285" not in _visited_ids(snap):
            errors.append("missing required Suzhou Museum (B020001285)")
    return [snap], errors


async def _case_lodging_selection(sessions, settings) -> tuple[list[Snapshot], list[str]]:
    tue = upcoming_weekday(2)
    msg = f"{tue.year}年{tue.month}月{tue.day}日起南京玩两天，还没订酒店，请推荐住宿，想去总统府和六朝博物馆，行程轻松。"
    first = await sessions.create(msg)
    turns = [first]
    if first.run.status != "awaiting_selection" or not first.run.pending or not first.run.pending.candidates:
        return turns, [f"expected awaiting_selection with candidates, got {first.run.status}"]
    choice = first.run.pending.candidates[0].poi_id
    second = await sessions.resume(
        first.thread_id,
        ResumeRequest(
            run_id=first.run.run_id,
            request_id=first.run.pending.request_id,
            expected_version=first.version,
            response={"action": "select", "candidate_id": choice},
        ),
    )
    turns.append(second)
    errors = _check_trip_constraints(second, expected_days=2)
    visited = set(_visited_ids(second))
    if not {"B00190BMRC", "B0019135C5"} <= visited:
        errors.append(f"missing requested stops in {sorted(visited)}")
    return turns, errors


async def _case_clarification_resume(sessions, settings) -> tuple[list[Snapshot], list[str]]:
    tue = upcoming_weekday(2)
    first = await sessions.create("南京玩两天，住南京新街口中央商城轻居酒店，想去南京博物院和六朝博物馆，行程轻松。")
    turns = [first]
    if first.run.status != "needs_clarification" or not first.run.pending:
        return turns, [f"expected needs_clarification, got {first.run.status}"]
    second = await sessions.resume(
        first.thread_id,
        ResumeRequest(
            run_id=first.run.run_id,
            request_id=first.run.pending.request_id,
            expected_version=first.version,
            response={"action": "answer", "text": f"{tue.year}年{tue.month}月{tue.day}日出发"},
        ),
    )
    turns.append(second)
    errors = _check_trip_constraints(second, expected_days=2)
    if second.trip and second.trip.intent.start_date != tue:
        errors.append(f"expected start_date={tue}, got {second.trip.intent.start_date}")
    return turns, errors


async def _case_rain_replan(sessions, settings) -> tuple[list[Snapshot], list[str]]:
    tue = upcoming_weekday(2)
    first = await sessions.create(
        f"{tue.year}年{tue.month}月{tue.day}日起南京玩两天，住南京新街口中央商城轻居酒店，第1天去总统府，第2天去玄武湖环湖路和中山陵景区，行程轻松。"
    )
    turns = [first]
    errors = _check_trip_constraints(first, expected_days=2)
    if errors:
        return turns, [f"seed failed: {errors}"]
    second = await sessions.replan(
        first.thread_id,
        ReplanRequest(message="第2天有大雨，把第2天改成室内景点，第1天保持不变", expected_version=first.version),
    )
    turns.append(second)
    if second.run.status == "awaiting_confirmation" and second.run.pending:
        second = await sessions.resume(
            first.thread_id,
            ResumeRequest(
                run_id=second.run.run_id,
                request_id=second.run.pending.request_id,
                expected_version=second.version,
                response={"action": "approve"},
            ),
        )
        turns.append(second)
    errors = _check_trip_constraints(second, expected_days=2)
    if second.version != 2:
        errors.append(f"expected version=2, got {second.version}")
    if second.trip and first.trip:
        if [s.poi_id for s in second.trip.days[0].stops] != [s.poi_id for s in first.trip.days[0].stops]:
            errors.append("day 1 was modified during day 2 rain replan")
        catalog = {p.poi_id: p for p in CatalogStore(settings).city_catalog("南京")}
        day2_ids = [s.poi_id for s in second.trip.days[1].stops]
        if not day2_ids:
            errors.append("day 2 has no indoor replacement stops")
        non_indoor = [pid for pid in day2_ids if pid not in catalog or catalog[pid].exposure != "indoor"]
        if non_indoor:
            errors.append(f"day 2 contains non-indoor stops after rain replan: {non_indoor}")
    return turns, errors


async def _case_closure_replan(sessions, settings) -> tuple[list[Snapshot], list[str]]:
    tue = upcoming_weekday(2)
    first = await sessions.create(
        f"{tue.year}年{tue.month}月{tue.day}日起南京玩两天，住南京新街口中央商城轻居酒店，第1天去总统府，第2天去南京博物院，行程轻松。"
    )
    turns = [first]
    errors = _check_trip_constraints(first, expected_days=2)
    if errors:
        return turns, [f"seed failed: {errors}"]
    second = await sessions.replan(
        first.thread_id,
        ReplanRequest(message="第2天南京博物院临时闭馆，帮我换成附近另一个室内景点，第1天保持不变", expected_version=first.version),
    )
    turns.append(second)
    for _ in range(2):
        if second.run.status != "needs_clarification" or not second.run.pending:
            break
        second = await sessions.resume(
            first.thread_id,
            ResumeRequest(
                run_id=second.run.run_id,
                request_id=second.run.pending.request_id,
                expected_version=second.version,
                response={"action": "answer", "text": "请直接从你推荐的室内候选中选一个替换，并允许调整必去点列表。"},
            ),
        )
        turns.append(second)
    if second.run.status == "awaiting_confirmation" and second.run.pending:
        second = await sessions.resume(
            first.thread_id,
            ResumeRequest(
                run_id=second.run.run_id,
                request_id=second.run.pending.request_id,
                expected_version=second.version,
                response={"action": "approve"},
            ),
        )
        turns.append(second)
    errors = _check_trip_constraints(second, expected_days=2)
    if second.version != 2:
        errors.append(f"expected version=2, got {second.version}")
    if second.trip and first.trip:
        if [s.poi_id for s in second.trip.days[0].stops] != [s.poi_id for s in first.trip.days[0].stops]:
            errors.append("day 1 was modified during day 2 closure replan")
        day2_ids = [s.poi_id for s in second.trip.days[1].stops]
        if "B001907TGR" in day2_ids or not day2_ids:
            errors.append(f"closed attraction not replaced cleanly: day2={day2_ids}")
    return turns, errors


async def _case_move_reject_rollback(sessions, settings) -> tuple[list[Snapshot], list[str]]:
    tue = upcoming_weekday(2)
    first = await sessions.create(
        f"{tue.year}年{tue.month}月{tue.day}日起南京玩两天，住南京新街口中央商城轻居酒店，南京博物院必去，行程轻松。"
    )
    turns = [first]
    errors = _check_trip_constraints(first, expected_days=2)
    if errors or not first.trip:
        return turns, [f"seed failed: {errors}"]
    src_day = next((d.day_index for d in first.trip.days if any(s.poi_id == "B001907TGR" for s in d.stops)), 1)
    dst_day = 2 if src_day == 1 else 1
    second = await sessions.replan(
        first.thread_id,
        ReplanRequest(message=f"把南京博物院从第{src_day}天移到第{dst_day}天", expected_version=first.version),
    )
    turns.append(second)
    if second.run.status != "awaiting_confirmation" or not second.run.pending:
        return turns, [f"expected awaiting_confirmation for cross-day move, got {second.run.status}"]
    third = await sessions.resume(
        first.thread_id,
        ResumeRequest(
            run_id=second.run.run_id,
            request_id=second.run.pending.request_id,
            expected_version=second.version,
            response={"action": "reject"},
        ),
    )
    turns.append(third)
    errors = []
    if third.version != 1:
        errors.append(f"expected rollback version=1, got {third.version}")
    if third.trip != first.trip:
        errors.append("trip mutated despite confirmation reject")
    return turns, errors


async def _case_cross_session_preference_memory(sessions, settings) -> tuple[list[Snapshot], list[str]]:
    tue = upcoming_weekday(2)
    wed = upcoming_weekday(3)
    user_id = f"eval-mem-{uuid4().hex[:8]}"
    store = PreferenceStore(settings)
    turns: list[Snapshot] = []
    errors: list[str] = []
    try:
        first = await sessions.create(
            f"我以后默认坐公交地铁出行，平时喜欢历史。这次{tue.year}年{tue.month}月{tue.day}日起南京玩两天，住南京新街口中央商城轻居酒店，想去南京博物院。",
            user_id=user_id,
        )
        turns.append(first)
        errors.extend(_check_trip_constraints(first, expected_days=2))
        saved = store.get(user_id)
        if saved.get("transport_mode", {}).get("value") != "transit":
            errors.append(f"long-term transport_mode not persisted: {saved}")
        if not saved.get("transport_mode", {}).get("source_quote"):
            errors.append("missing source_quote on persisted preference")

        second = await sessions.create(
            f"{wed.year}年{wed.month}月{wed.day}日起南京玩两天，住南京新街口中央商城轻居酒店，想去总统府。",
            user_id=user_id,
        )
        turns.append(second)
        errors.extend(_check_trip_constraints(second, expected_days=2))
        if second.trip and second.trip.intent.transport_mode != "transit":
            errors.append(f"expected recalled transit mode on new thread, got {second.trip.intent.transport_mode}")
        if "transport_mode" not in second.run.applied_preferences:
            errors.append(f"expected transport_mode in applied_preferences, got {second.run.applied_preferences}")
    finally:
        for field in list(store.get(user_id)):
            store.delete(user_id, field)
    return turns, errors


LIVE_CASES: list[LiveEvalCase] = [
    LiveEvalCase("nanjing_3d_monday_closure", "initial_plan", "3日游首版规划 + 周一闭馆避让 + 必去点", _case_nanjing_monday_closure),
    LiveEvalCase("suzhou_2d_transit", "initial_plan", "苏州2日游 + 公交地铁模式", _case_suzhou_transit),
    LiveEvalCase("nanjing_lodging_selection", "hitl_selection", "未定住宿 -> 推荐选店挂起 -> 恢复完成", _case_lodging_selection),
    LiveEvalCase("nanjing_clarification_resume", "hitl_clarification", "缺少出发日期追问 -> 补充恢复", _case_clarification_resume),
    LiveEvalCase("nanjing_rain_replan", "dynamic_replan", "第2天暴雨改室内 + 锁定第1天", _case_rain_replan),
    LiveEvalCase("nanjing_closure_replan", "dynamic_replan", "第2天景点闭馆替换 + 锁定第1天", _case_closure_replan),
    LiveEvalCase("nanjing_move_reject_rollback", "hitl_rollback", "跨日移动人工确认拒绝 -> 回滚保留v1", _case_move_reject_rollback),
    LiveEvalCase("cross_session_preference_memory", "memory", "跨会话长期偏好落库与新线程召回", _case_cross_session_preference_memory),
]
