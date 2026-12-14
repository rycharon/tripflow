"""One main-Agent loop for initial plans and scoped replans."""

from datetime import timedelta
from hashlib import sha256
import json
from time import perf_counter

from langgraph.graph import END
from langgraph.types import Command

from backend.app.storage.catalog import load_city_catalog
from backend.app.integrations.llm import IntentExtractionError
from backend.app.integrations.amap import MapToolError
import logging
from backend.app.memory.store import PreferenceStore
from backend.app.memory.preferences import PREFERENCE_FIELDS, effective_requirements, validated_operations
from backend.app.memory.conversation import load_conversation, summary_update
from backend.app.storage.messages import MessageStore
from backend.app.schemas.agents import SpecialistTask, SpecialistResult
from backend.app.schemas.itineraries import ItineraryDraft, PlannerDecision
from backend.app.schemas.trips import Issue, PlanResult, TripDraft, TripPlan, normalize_city
from backend.app.schemas.workflow import ChangePatch, DayChange, Pending, Proposal, Run, TraceStep
from backend.app.services.planning import PlanningFacts, merge_draft
from backend.app.services.replanning import budget_after, resolve_change, resolve_constraints
from backend.app.services.travel_times import travel_matrix
from backend.app.services.progress import emit_progress
from backend.app.tools.local import fetch_weather_forecast
from backend.app.workflows.steps import _end, _pause, _run


class PlanningWorkflow:
    def __init__(self, service, initial_model, change_parser, planner, attractions, lodging,
                 *, step_limit, agent_step_limit, settings=None):
        self.service, self.initial_model, self.change_parser = service, initial_model, change_parser
        self.planner_agent, self.attractions, self.lodging = planner, attractions, lodging
        self.step_limit, self.agent_step_limit, self.settings = step_limit, agent_step_limit, settings

    @staticmethod
    def preparation_failed(state, result, start):
        if result.status == "needs_clarification":
            return Command(update={"run": _pause(state, start, result.issues[0])}, goto="wait")
        return _end(state, start, "validate", result.status, result.issues[0])

    def context_node(self, node):
        async def wrapped(state, config):
            state = {**state, "thread_id": config["configurable"]["thread_id"]}
            conversation = load_conversation(state, MessageStore(self.settings))
            result = await node({**state, "conversation": conversation})
            return Command(update={**(result.update or {}), **summary_update(conversation)}, goto=result.goto)
        return wrapped

    def apply_preferences(self, state, extraction):
        conversation = state.get("conversation", {})
        users = [m for m in conversation.get("messages", []) if m["role"] == "user"]
        message_id = users[-1]["id"] if users else sha256(state["message"].encode()).hexdigest()
        if state.get("preference_message_id") == message_id:
            return {"preference_snapshot": state.get("preference_snapshot", {})}
        store, errors, changes = PreferenceStore(self.settings), [], []
        records = dict(state.get("preference_snapshot", {}))
        try:
            records = store.get(state.get("user_id", "default"))
        except Exception:
            logging.getLogger(__name__).exception("Preference read failed")
            errors.append("历史偏好读取失败，本次明确要求仍保留。")
        operations, rejected = validated_operations(getattr(extraction, "preference_operations", []), state["message"])
        if rejected:
            logging.getLogger(__name__).warning("Ignored %s invalid preference operations", len(rejected))
            errors.append("部分偏好操作缺少有效原话或作用域，未保存。")
        for operation in operations:
            try:
                if operation.operation == "set":
                    store.set(state.get("user_id", "default"), operation.field, operation.value,
                        source_thread_id=state["thread_id"], source_quote=operation.source_quote)
                    records[operation.field] = {"value": operation.value,
                        "source_quote": operation.source_quote, "source_thread_id": state["thread_id"]}
                else:
                    store.delete(state.get("user_id", "default"), operation.field)
                    records.pop(operation.field, None)
                changes.append(operation.model_dump(mode="json", exclude_none=True))
            except Exception:
                logging.getLogger(__name__).exception("Preference write failed")
                errors.append(f"偏好 {operation.field} 保存/删除失败，未确认记住。")
        if changes or errors:
            emit_progress("preference_changes", "已处理用户明确提出的偏好修改。", agent="memory",
                changes=changes, errors=errors)
        run = Run.model_validate(state["run"]).model_copy(update={"preference_changes": changes, "preference_errors": errors})
        return {"preference_snapshot": records, "preference_message_id": message_id,
            "run": run.model_dump(mode="json")}

    async def collect(self, state):
        start = perf_counter()
        run = Run.model_validate(state["run"])
        previous = TripDraft.model_validate(state.get("draft", {}))
        previous_effective = state.get("effective_draft")
        updates = {}
        try:
            if run.kind == "plan":
                extraction = await self.initial_model.extract(state["message"], previous,
                    conversation=state.get("conversation"))
                patch = TripDraft.model_validate(extraction.model_dump(exclude={"preference_operations"}))
            else:
                trip = TripPlan.model_validate(state["trip"])
                days = [{"day": d.day_index, "date": d.date.isoformat(),
                    "stops": [{"poi_id": s.poi_id, "name": s.name} for s in d.stops]} for d in trip.days]
                extraction = await self.change_parser.parse(state["message"], state.get("change", {}), days,
                    conversation=state.get("conversation"))
                requirements = getattr(extraction, "trip_requirements", TripDraft())
                patch = TripDraft.model_validate({k: v for k, v in requirements.model_dump(exclude_none=True).items()
                    if k in PREFERENCE_FIELDS})
            draft = merge_draft(previous, patch)
            if city := normalize_city(draft.destination):
                draft = draft.model_copy(update={"destination": city})
            updates.update(self.apply_preferences(state, extraction))
            effective, sources = effective_requirements(draft.model_dump(mode="json"),
                updates["preference_snapshot"], state.get("confirmed_requirements"))
            updates.update(draft=draft.model_dump(mode="json"), effective_draft=effective, requirement_sources=sources)
            state = {**state, **updates}
            run = Run.model_validate(state["run"])
            applied = {field: updates["preference_snapshot"][field] for field, source in sources.items() if source == "preference"}
            updates["run"] = run.model_copy(update={"applied_preferences": applied}).model_dump(mode="json")
            state = {**state, **updates}
            if run.kind == "plan":
                if draft.lodging != previous.lodging or draft.destination != previous.destination:
                    updates.update(selected_lodging=None, routes_ready=False)
                if draft != previous or effective != previous_effective:
                    updates.update(plan_feedback=[], repair_rounds=0, research_results={})
                    if previous_effective and effective["transport_mode"] != previous_effective.get("transport_mode"):
                        updates["routes_ready"] = False
                missing = [i for i in PlanningFacts._missing_inputs(TripDraft.model_validate(effective)) if i.code != "lodging"]
                if missing:
                    return Command(update={**updates, "run": _pause(state, start, missing[0])}, goto="wait")
            else:
                change = {**state.get("change", {}), **extraction.model_dump(mode="json", exclude_none=True,
                    exclude={"preference_operations", "trip_requirements"})}
                updates["change"] = change
                event = resolve_change(ChangePatch.model_validate(change), trip)
                if isinstance(event, Issue):
                    if event.code in ("invalid_day", "poi_not_in_day"):
                        ended = _end(state, start, "parse", "no_feasible_plan", event)
                        return Command(update={**updates, **ended.update}, goto=END)
                    if event.code == "same_destination_day":
                        change.pop("destination_day", None)
                    return Command(update={**updates, "run": _pause(state, start, event)}, goto="wait")
                if run.disruption is not None and run.disruption != event:
                    return Command(update={**updates, "run": _pause(state, start, Issue(code="different_disruption",
                        message="请先取消本次调整，再发起新的日期或事件。"))}, goto="wait")
                constraints = resolve_constraints(ChangePatch.model_validate(change), trip.days[event.affected_day - 1])
                if isinstance(constraints, Issue):
                    return Command(update={**updates, "run": _pause(state, start, constraints, disruption=event)}, goto="wait")
                if event.type == "closure":
                    closures = dict(state.get("closures", {}))
                    key = trip.days[event.affected_day - 1].date.isoformat()
                    closures[key] = sorted({*closures.get(key, []), event.target_poi_id})
                    updates["closures"] = closures
                updates["run"] = run.model_copy(update={"disruption": event, "requested_constraints": constraints,
                    "applied_preferences": applied}).model_dump(mode="json")
                updates.update(routes_ready=False, plan_feedback=[], repair_rounds=0)
        except IntentExtractionError as error:
            ended = _end({**state, **updates}, start, "parse", "upstream_unavailable", Issue(code=error.code, message=str(error)))
            return Command(update={**updates, **ended.update}, goto=END)
        current = {**state, **updates}
        updates["agent_steps"] = state.get("agent_steps", 0) + 1
        updates["run"] = _run(current, "parse", start, "已合并本次明确要求与有效偏好。", agent="planner", issues=[])
        return Command(update=updates, goto="planner")

    async def planner(self, state):
        start = perf_counter()
        if state.get("agent_steps", 0) >= self.agent_step_limit:
            return _end(state, start, "decision", "no_feasible_plan", Issue(code="agent_step_limit", message="本轮 Agent 调查与规划预算已用完。"))
        run = Run.model_validate(state["run"])
        draft = TripDraft.model_validate(state.get("effective_draft", state["draft"]))
        ready = state.get("research_results", {}).get("attractions", {}).get("status") == "completed"
        problem, updates = None, {}
        if run.kind == "replan":
            if issue := self.service.data.scope(state).impossibility():
                return _end(state, start, "validate", "no_feasible_plan", issue)
        if draft.lodging and (ready or run.kind == "replan"):
            problem = await self.service.prepare(state)
            if isinstance(problem, PlanResult):
                return self.preparation_failed(state, problem, start)
            if run.kind == "plan" and not state.get("selected_lodging"):
                home = problem.intent.lodging
                updates["selected_lodging"] = {"poi_id": home.poi_id, "name": home.name,
                    "address": draft.lodging_address or "", "lng": home.lng, "lat": home.lat, "source": home.source}
        allowed = ["get_weather", "ask", "finish"]
        needs_research = not ready or any(
            item.get("code") not in ("research_reused", "action_not_ready", "invalid_model_output")
            for item in state.get("plan_feedback", [])
        )
        if needs_research:
            allowed.insert(0, "research_attractions")
        if ready and not draft.lodging:
            allowed.append("recommend_lodging")
        if problem is not None:
            allowed.append("submit" if state.get("routes_ready") else "get_travel_times")
        context = {"kind": run.kind, "message": state["message"], "draft": state.get("effective_draft", state["draft"]), "conversation": state.get("conversation"),
            "requirement_sources": state.get("requirement_sources", {}),
            "allowed_actions": allowed, "attractions_ready": ready, "routes_ready": state.get("routes_ready", False),
            "problem": problem.describe(state.get("travel_cache", {})) if problem else None,
            "validation_feedback": state.get("plan_feedback", []), "repair_rounds": state.get("repair_rounds", 0),
            "weather_summary": state.get("weather_summary"),
            "remaining_steps": self.agent_step_limit - state.get("agent_steps", 0)}
        try:
            decision = PlannerDecision.model_validate(await self.planner_agent.decide(context))
        except (IntentExtractionError, ValueError) as error:
            if isinstance(error, IntentExtractionError) and error.code != "invalid_model_output":
                return _end(state, start, "decision", "upstream_unavailable", Issue(code=error.code, message=str(error)))
            detail = str(error).strip()
            feedback_msg = (
                f"{detail} 请严格按 schema 返回合法动作；submit 必须带 itinerary.days"
                "（含 day_index、date 与按顺序排列的 poi_id 列表 stops），非 submit 动作不得带 itinerary。"
            )
            summary = f"主 Agent 返回格式不符，反馈后重试。（{detail}）" if detail else "主 Agent 返回格式不符，反馈后重试。"
            return Command(update={"agent_steps": state.get("agent_steps", 0) + 1,
                "plan_feedback": [{"code": "invalid_model_output", "message": feedback_msg}],
                "run": _run(state, "decision", start, summary, step_status="rejected")}, goto="planner")
        updates.update(agent_steps=state.get("agent_steps", 0) + 1,
            decision_steps=state.get("decision_steps", 0) + 1, decision=decision.model_dump(mode="json"))
        if decision.action not in allowed:
            updates["plan_feedback"] = [{"code": "action_not_ready",
                "message": f"当前资料状态下不允许 {decision.action}，请从 allowed_actions（{', '.join(allowed)}）中选择。"}]
            updates["run"] = _run(state, "decision", start, "动作条件不满足，反馈给主 Agent。", step_status="rejected")
            return Command(update=updates, goto="planner")
        updates["run"] = _run(state, "decision", start, f"主 Agent 选择 {decision.action}。", agent="planner",
            issues=[], context_metrics=context.get("context_metrics", {}))
        current = {**state, **updates}
        if decision.action == "ask":
            updates["run"] = _pause(current, start, Issue(code="agent_question", message=decision.message or "请补充旅行要求。"))
            return Command(update=updates, goto="wait")
        if decision.action == "finish":
            ended = _end(current, start, "decision", "no_feasible_plan", Issue(code="no_replacement", message=decision.message or "没有找到符合条件的行程。"))
            return Command(update={**updates, **ended.update}, goto=END)
        if decision.action == "submit":
            updates["itinerary_draft"] = decision.itinerary.model_dump(mode="json")
            return Command(update=updates, goto="validate")
        return Command(update=updates, goto="execute")

    async def execute(self, state):
        start = perf_counter()
        decision = PlannerDecision.model_validate(state["decision"])
        draft = TripDraft.model_validate(state.get("effective_draft", state["draft"]))
        try:
            if decision.action == "get_weather":
                dates = [str(draft.start_date + timedelta(days=i)) for i in range(draft.days)]
                weather = await fetch_weather_forecast(draft.destination, dates, settings=self.settings)
                return Command(update={"weather_summary": weather,
                    "run": _run(state, "tool", start, "天气工具返回资料。", tool_name="get_weather_forecast")}, goto="planner")
            if decision.action == "get_travel_times":
                problem = await self.service.prepare(state)
                if isinstance(problem, PlanResult):
                    return self.preparation_failed(state, problem, start)
                cache = dict(state.get("travel_cache", {}))
                async with self.service.open_tools() as tools:
                    _, count = await travel_matrix(tools, problem.points, cache, **problem.route_options)
                feedback = [
                    item for item in state.get("plan_feedback", [])
                    if item.get("code") not in ("missing_travel_time", "action_not_ready", "research_reused")
                ]
                return Command(update={"travel_cache": cache, "routes_ready": True, "plan_feedback": feedback,
                    "run": _run(state, "tool", start, f"交通工具补查 {count} 列有向耗时。", tool_name="get_travel_times",
                        step_status="ok" if count else "reused")}, goto="planner")
            role = "attractions" if decision.action == "research_attractions" else "lodging"
            result, updates = await self.investigate(state, role, decision)
        except MapToolError as error:
            return _end(state, start, "tool", "upstream_unavailable", Issue(code=error.code, message=str(error)), tool_name="get_travel_times")
        current = {**state, **updates}
        if result.status != "completed":
            issue = Issue(code="upstream_unavailable" if result.status == "upstream_unavailable" else
                "candidate_details_needed" if result.status == "needs_clarification" else "no_replacement",
                message=" ".join(result.issues) or "专家没有取得足够的已核实资料。")
            if result.status == "needs_clarification":
                return Command(update={**updates, "run": _pause(current, start, issue)}, goto="wait")
            status = "upstream_unavailable" if result.status == "upstream_unavailable" else "no_feasible_plan"
            tool = next((s.tool_name for s in reversed(result.trace) if s.tool_name), None)
            ended = _end(current, start, "specialist_result", status, issue, tool_name=tool)
            return Command(update={**updates, **ended.update}, goto=END)
        if role == "lodging":
            pending = Pending(request_id=result.task_id + ":select", type="selection", city=draft.destination,
                message="请选择每日出发和返回的住宿地点；价格与房态请向官方渠道核实。", candidates=result.candidates)
            updates["run"] = Run.model_validate(updates["run"]).model_copy(update={"pending": pending,
                "status": "awaiting_selection", "issues": []}).model_dump(mode="json")
            return Command(update=updates, goto="wait")
        return Command(update=updates, goto="planner")

    async def investigate(self, state, role, decision):
        start = perf_counter()
        run, draft = Run.model_validate(state["run"]), TripDraft.model_validate(state.get("effective_draft", state["draft"]))
        results = dict(state.get("research_results", {}))
        dates = [draft.start_date + timedelta(days=i) for i in range(draft.days)]
        if run.kind == "replan":
            scope = self.service.data.scope(state)
            dates = [scope.before.date]
            context = scope.research_context(state, self.step_limit)
            context.update(purpose="replan", date=scope.before.date,
                center={"lng": scope.center.lng, "lat": scope.center.lat}, searches=state.get("searches", {}),
                details=state.get("details", {}), requirements=[state["message"]],
                excluded_ids=[s.poi_id for day in scope.trip.days if day.day_index != scope.before.day_index for s in day.stops]
                    + state.get("closures", {}).get(str(scope.before.date), []))
            if decision.keywords:
                context["suggested_search_terms"] = [decision.keywords, *context["suggested_search_terms"]]
        else:
            context = {"purpose": "initial", "preferences": draft.preferences or [],
                "must_visit_names": draft.must_visit_names or [],
                "confirmed_openings": [w.model_dump(mode="json") for w in draft.confirmed_openings or []],
                "feedback": state.get("plan_feedback", []),
                "candidates": load_city_catalog(draft.destination, self.settings)["pois"]}
        if role == "lodging":
            context = {"purpose": "initial", "preferences": draft.preferences or [],
                "lodging_preference": draft.lodging_preference, "transport_mode": draft.transport_mode or "driving",
                "attraction_candidates": results.get("attractions", {}).get("candidates", []),
                "preferred_area": None, "requirements": [state["message"]]}
        context.update(conversation=state.get("conversation"), draft=state.get("effective_draft", state["draft"]),
            requirement_sources=state.get("requirement_sources", {}))
        identity = {k: v for k, v in context.items() if k not in ("candidates", "searches", "details", "conversation")}
        digest = sha256(json.dumps(identity, sort_keys=True, default=str).encode()).hexdigest()[:16]
        task = SpecialistTask(task_id=f"{run.run_id}:{role}:{digest}", parent_task_id=run.run_id,
            role=role, city=draft.destination, dates=dates, requirements=context.get("requirements", []),
            step_limit=max(1, min(self.step_limit, self.agent_step_limit - state.get("agent_steps", 0))))
        saved = results.get(role)
        if saved and saved["task_id"] == task.task_id and saved["status"] == "completed":
            next_hint = "recommend_lodging" if role == "attractions" and not draft.lodging else ("submit" if state.get("routes_ready") else "get_travel_times")
            return SpecialistResult.model_validate(saved), {
                "plan_feedback": [{"code": "research_reused", "message": f"{role} 专家已完成本轮调查并复用结果，请勿重复调查，直接执行 {next_hint}。"}],
                "run": _run(state, "specialist_result", start,
                    "复用已完成的专家调查。", agent=role, step_status="reused", task_id=task.task_id),
            }
        active = Run.model_validate(_run(state, "delegate", start, f"主 Agent 委派 {role} 专家。", agent="planner", task_id=task.task_id))
        result = await (self.attractions.investigate(task, context) if role == "attractions" else self.lodging.recommend(task, context))
        result = result.model_copy(update={"role": role, "purpose": "initial" if run.kind == "plan" else "replan"})
        results[role] = result.model_dump(mode="json", exclude={"searches", "details", "trace"})
        trace = list(active.trace)
        for step in result.trace:
            trace.append(TraceStep(step=len(trace) + 1, kind="tool" if step.tool_name else "specialist_decision",
                status=step.status, duration_ms=step.duration_ms, summary=step.summary,
                tool_name=step.tool_name, agent=role, task_id=task.task_id))
        active = active.model_copy(update={"trace": trace})
        updates = {"research_results": results, "agent_steps": state.get("agent_steps", 0) + result.steps_used,
            "run": _run({**state, "run": active.model_dump(mode="json")}, "specialist_result", start,
                f"{role} 返回 {len(result.candidates)} 个候选。", agent=role, task_id=task.task_id)}
        if role == "attractions":
            updates.update(searches=result.searches, details=result.details, routes_ready=False)
        return result, updates

    async def validate(self, state):
        start = perf_counter()
        problem = await self.service.prepare(state)
        if isinstance(problem, PlanResult):
            return self.preparation_failed(state, problem, start)
        checked = problem.validate(ItineraryDraft.model_validate(state["itinerary_draft"]), state.get("travel_cache", {}))
        if not checked.valid:
            feedback = [i.model_dump(mode="json", exclude_none=True) for i in checked.conflicts]
            rounds = state.get("repair_rounds", 0) + 1
            updates = {"plan_feedback": feedback, "repair_rounds": rounds,
                "run": _run(state, "validate", start, checked.conflicts[0].message, step_status="rejected", repair_rounds=min(rounds, 2),
                    issues=[Issue(code=i.code, message=i.message) for i in checked.conflicts])}
            if rounds > 2:
                updates["run"] = _pause({**state, **updates}, start, Issue(code="repair_limit",
                    message="已完成两轮草案修正仍有冲突，请调整要求。"))
                return Command(update=updates, goto="wait")
            return Command(update=updates, goto="planner")
        run = Run.model_validate(state["run"])
        if run.kind == "plan":
            trip = self.service.initial_trip(problem, checked.days, state.get("effective_draft", state["draft"]))
            return Command(update={"validated_trip": trip.model_dump(mode="json"),
                "run": _run(state, "validate", start, "主 Agent 的完整行程通过校验。", issues=[])}, goto="commit")
        original = problem.original
        pairs = [DayChange(before_day=original.days[day.day_index - 1], after_day=day) for day in checked.days]
        before_ids = {s.poi_id for pair in pairs for s in pair.before_day.stops}
        after_ids = {s.poi_id for pair in pairs for s in pair.after_day.stops}
        removed = sorted((before_ids & set(original.intent.must_visit_poi_ids)) - after_ids)
        _, budget = budget_after(TripDraft.model_validate(state.get("effective_draft", state["draft"])),
            [(p.before_day, p.after_day) for p in pairs], original.budget)
        proposal = Proposal(before_day=pairs[0].before_day, after_day=pairs[0].after_day,
            additional_days=pairs[1:], budget_after=budget, removed_must_visit_ids=removed)
        updated = _run(state, "validate", start, "主 Agent 的修改草案通过校验。", proposal=proposal, issues=[])
        if removed or problem.move:
            code = "confirm_cross_day_move" if problem.move else "confirm_required_replacement"
            message = "方案会修改两个日期，是否接受跨日移动？" if problem.move else "方案需要替换无法访问的必去景点，是否接受？"
            return Command(update={"run": _pause({**state, "run": updated}, start, Issue(code=code, message=message), "confirmation")}, goto="wait")
        return Command(update={"run": updated}, goto="commit")
