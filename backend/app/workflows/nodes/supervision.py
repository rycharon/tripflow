"""Planner delegation, specialist result checkpoints and initial scheduling."""

from datetime import timedelta
from hashlib import sha256
import json
from time import perf_counter

from langgraph.graph import END
from langgraph.types import Command

from backend.app.agents.planner.intent import IntentExtractionError
from backend.app.integrations.amap import Coordinate, PoiDetails
from backend.app.integrations.fixture import load_city_catalog, load_city_fixture
from backend.app.schemas.agents import SpecialistResult, SpecialistTask
from backend.app.schemas.trips import Issue, TripDraft, normalize_city
from backend.app.schemas.workflow import Pending, Run, TraceStep
from backend.app.services.planning import TripPlanner, merge_draft
from backend.app.workflows.steps import _end, _pause, _run


class SupervisionNodes:
    def __init__(self, open_tools, initial_model, supervisor, attractions, lodging, *, step_limit, agent_step_limit):
        self.open_tools = open_tools
        self.initial_model = initial_model
        self.supervisor = supervisor
        self.attractions = attractions
        self.lodging = lodging
        self.step_limit = step_limit
        self.agent_step_limit = agent_step_limit

    async def collect(self, state):
        start = perf_counter()
        if self.exhausted(state):
            return _end(state, start, "decision", "no_feasible_plan", Issue(code="agent_step_limit", message="本轮 Agent 调查预算已用完。请重新发起规划。"))
        previous = TripDraft.model_validate(state.get("draft", {}))
        try:
            patch = await self.initial_model.extract(state["message"], previous)
        except IntentExtractionError as error:
            return _end(state, start, "parse", "upstream_unavailable", Issue(code=error.code, message=str(error)))
        draft = merge_draft(previous, patch)
        if city := normalize_city(draft.destination):
            draft = draft.model_copy(update={"destination": city})
        missing = [issue for issue in TripPlanner._missing_inputs(draft) if issue.code != "lodging"]
        changes = {"draft": draft.model_dump(mode="json"), "agent_steps": state.get("agent_steps", 0) + 1}
        if draft != previous:
            changes["plan_feedback"] = []
        if draft.lodging != previous.lodging or draft.destination != previous.destination:
            changes["selected_lodging"] = None
        if missing:
            message = " ".join(issue.message for issue in missing)
            return Command(update={**changes, "run": _pause(state, start, Issue(code=missing[0].code, message=message))}, goto="wait")
        run = _run(state, "parse", start, "行程规划 Agent 已整理日期、偏好和必去要求。", agent="planner", issues=[])
        return Command(update={**changes, "run": run}, goto="supervise")

    def task(self, state, role, purpose, context):
        draft = TripDraft.model_validate(state.get("draft", {}))
        trip = state.get("trip")
        city = trip["intent"]["destination"] if purpose == "replan" else draft.destination
        dates = [context["date"]] if purpose == "replan" else [
            draft.start_date + timedelta(days=offset) for offset in range(draft.days)
        ]
        identity = dict(context)
        if role == "attractions" and purpose == "initial":
            identity.pop("candidates", None)
        fingerprint = json.dumps({"role": role, "purpose": purpose, "city": city, "dates": dates,
                                  "context": identity}, sort_keys=True, default=str)
        task_id = state["run"]["run_id"] + ":" + sha256(fingerprint.encode()).hexdigest()[:16]
        remaining = self.agent_step_limit - state.get("agent_steps", 0)
        return SpecialistTask(task_id=task_id, parent_task_id=state["run"]["run_id"], role=role,
                              city=city, dates=dates, requirements=context.get("requirements", []),
                              preferred_area=context.get("preferred_area"), step_limit=max(1, min(self.step_limit, remaining)))

    async def investigate(self, state, role, purpose, context):
        task = self.task(state, role, purpose, context)
        results = dict(state.get("specialist_results", {}))
        start = perf_counter()
        name = "景点调查 Agent" if role == "attractions" else "住宿推荐 Agent"
        run = _run(state, "delegate", start, f"行程规划 Agent 委派{name}。", agent="planner", task_id=task.task_id)
        if task.task_id in results and results[task.task_id]["status"] == "completed":
            result = results[task.task_id]
            result = SpecialistResult.model_validate(result)
            return result, {"run": _run({**state, "run": run}, "specialist_result", start,
                f"复用{name}的已完成调查。", agent=role, task_id=task.task_id, step_status="reused")}
        expert = self.attractions if role == "attractions" else self.lodging
        result = await (expert.investigate(task, context) if role == "attractions" else expert.recommend(task, context))
        result = result.model_copy(update={"role": role, "purpose": purpose})
        results[task.task_id] = result.model_dump(mode="json")
        active = Run.model_validate(run)
        trace = list(active.trace)
        for step in result.trace:
            trace.append(TraceStep(step=len(trace) + 1, kind="tool" if step.tool_name else "specialist_decision",
                                  status=step.status, duration_ms=step.duration_ms, summary=step.summary,
                                  tool_name=step.tool_name, agent=role, task_id=task.task_id))
        tasks = [item for item in active.tasks if item.task_id != result.task_id]
        active = active.model_copy(update={"trace": trace, "tasks": [*tasks, result]})
        return result, {"specialist_results": results,
            "agent_steps": state.get("agent_steps", 0) + result.steps_used,
            "run": _run({**state, "run": active.model_dump(mode="json")}, "specialist_result", start,
                        f"{name}返回 {len(result.candidates)} 个候选。", agent=role, task_id=task.task_id)}

    def exhausted(self, state):
        return state.get("agent_steps", 0) >= self.agent_step_limit

    async def supervise(self, state):
        start = perf_counter()
        if self.exhausted(state):
            return _end(state, start, "decision", "no_feasible_plan", Issue(code="agent_step_limit", message="本轮调查预算已用完，请调整条件后重试。"))
        draft = TripDraft.model_validate(state["draft"])
        context = {"purpose": "initial", "preferences": draft.preferences or [], "must_visit_names": draft.must_visit_names or [],
                   "dates": [str(draft.start_date), draft.days], "city": draft.destination,
                   "confirmed_openings": [item.model_dump(mode="json") for item in draft.confirmed_openings or []],
                   "feedback": state.get("plan_feedback", [])}
        task = self.task(state, "attractions", "initial", context)
        saved = state.get("specialist_results", {}).get(task.task_id)
        ready = saved is not None and saved["status"] == "completed"
        allowed = ["schedule", "ask"] if draft.lodging else ["recommend_lodging", "ask"]
        if not ready:
            if not draft.lodging:
                allowed = ["ask"]
            allowed.insert(0, "investigate_attractions")
        try:
            decision = await self.supervisor.choose({"draft": draft.model_dump(mode="json"),
                "attractions_ready": ready, "allowed_actions": allowed,
                "feedback": state.get("plan_feedback", []),
                "remaining_steps": self.agent_step_limit - state.get("agent_steps", 0)})
        except IntentExtractionError as error:
            return _end(state, start, "decision", "upstream_unavailable", Issue(code=error.code, message=str(error)))
        if decision.action not in allowed:
            return _end(state, start, "decision", "upstream_unavailable", Issue(code="invalid_supervisor_action", message="主 Agent 返回了当前阶段不可执行的动作。"))
        updates = {"agent_steps": state.get("agent_steps", 0) + 1}
        state = {**state, **updates}
        if decision.action == "ask":
            return Command(update={**updates, "run": _pause(state, start, Issue(code="planner_question", message=decision.message or "请补充旅行偏好。"))}, goto="wait")
        if decision.action == "schedule":
            return Command(update=updates, goto="schedule")
        if self.exhausted(state):
            ended = _end(state, start, "decision", "no_feasible_plan", Issue(code="agent_step_limit", message="本轮 Agent 调查预算已用完。"))
            return Command(update={**updates, **ended.update}, goto=END)
        role = "attractions" if decision.action == "investigate_attractions" else "lodging"
        if role == "attractions":
            excluded = set(load_city_fixture(draft.destination).get("replan_only_candidate_ids", [])) if state["data_mode"] == "fixture" else set()
            context["candidates"] = [poi for poi in load_city_catalog(draft.destination)["pois"] if poi["poi_id"] not in excluded]
            # The cache identity uses requirements, not the expanding provider results.
            result, changes = await self.investigate(state, role, "initial", context)
            ids = [candidate.poi_id for candidate in result.candidates if "opening" not in candidate.missing_fields]
            updates.update({"initial_candidate_ids": ids, "initial_task_id": result.task_id})
        else:
            results = state.get("specialist_results", {})
            previous = results.get(state.get("initial_task_id"), {})
            lodging_context = {"purpose": "initial", "preferences": draft.preferences or [],
                "lodging_preference": draft.lodging_preference, "transport_mode": draft.transport_mode or "driving",
                "attraction_candidates": previous.get("candidates", []), "preferred_area": None,
                "requirements": [state["message"]]}
            result, changes = await self.investigate(state, role, "initial", lodging_context)
        updates.update(changes)
        current = {**state, **updates}
        if result.status != "completed":
            issue = Issue(code="specialist_" + result.status, message=" ".join(result.issues) or "请补充调查所需的具体条件。")
            if result.status == "needs_clarification":
                return Command(update={**updates, "run": _pause(current, start, issue)}, goto="wait")
            status = "upstream_unavailable" if result.status == "upstream_unavailable" else "no_feasible_plan"
            ended = _end(current, start, "specialist_result", status, issue)
            return Command(update={**updates, **ended.update}, goto=END)
        if role == "lodging":
            pending = Pending(request_id=result.task_id + ":select", type="selection", city=draft.destination,
                              message="请选择作为每日出发和返回地点的住宿。价格和房态请向门店核实。", candidates=result.candidates)
            run = Run.model_validate(updates["run"]).model_copy(update={"pending": pending, "status": "awaiting_selection", "issues": []})
            return Command(update={**updates, "run": run.model_dump(mode="json")}, goto="wait")
        return Command(update=updates, goto="supervise")

    async def schedule(self, state):
        start = perf_counter()
        draft = TripDraft.model_validate(state["draft"])
        selected = state.get("selected_lodging")
        lodging = None
        if selected:
            lodging = PoiDetails(selected["poi_id"], selected["name"], selected["address"], draft.destination,
                                 Coordinate(selected["lng"], selected["lat"]), None, selected["source"])
        cache = dict(state.get("travel_cache", {}))
        async with self.open_tools() as tools:
            result = await TripPlanner(tools, cache).plan(draft,
                candidate_ids=state.get("initial_candidate_ids"), lodging_candidate=lodging)
        updates = {"travel_cache": cache, "draft": result.draft.model_dump(mode="json")}
        if result.status == "needs_clarification":
            message = " ".join(issue.message for issue in result.issues)
            return Command(update={**updates, "run": _pause(state, start, Issue(code=result.issues[0].code, message=message))}, goto="wait")
        if result.status == "no_feasible_plan" and not state.get("plan_feedback"):
            updates["plan_feedback"] = [issue.model_dump(mode="json") for issue in result.issues]
            updates["run"] = _run(state, "validate", start, "试排发现约束冲突，交回主 Agent 处理。", agent="planner", issues=result.issues)
            return Command(update=updates, goto="supervise")
        updates["run"] = _run(state, "plan", start, "行程规划 Agent 已完成约束排程。", agent="planner", status=result.status, issues=result.issues)
        if result.trip:
            updates.update(trip=result.trip.model_dump(mode="json"), version=state["version"] + 1)
        return Command(update=updates, goto=END)
