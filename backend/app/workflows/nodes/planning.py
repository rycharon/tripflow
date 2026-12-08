"""Initial planning node and its user clarification boundary."""

from time import perf_counter

from langgraph.graph import END
from langgraph.types import Command

from backend.app.services.planning import TripPlanner
from backend.app.schemas.trips import Issue, TripDraft
from backend.app.integrations.amap import MapToolError
from backend.app.schemas.workflow import WorkflowState


from backend.app.workflows.steps import _run, _end, _pause

class PlanningNodes:
    def __init__(self, open_tools, initial_model, coordinator=None):
        self.open_tools = open_tools
        self.initial_model = initial_model
        self.coordinator = coordinator

    async def plan(self, state: WorkflowState):
        if state.get("workflow_version") == "2" and self.coordinator:
            return await self.coordinator.collect(state)
        start = perf_counter()
        cache = dict(state.get("travel_cache", {}))
        draft = TripDraft.model_validate(state.get("draft", {}))
        try:
            async with self.open_tools() as tools:
                result = await TripPlanner(tools, cache).from_message(state["message"], self.initial_model, draft)
        except MapToolError as error:
            return _end(state, start, "plan", "upstream_unavailable", Issue(code=error.code, message=str(error)))
        changes = {"draft": result.draft.model_dump(mode="json"), "travel_cache": cache}
        if result.status == "needs_clarification":
            message = " ".join(issue.message for issue in result.issues)
            run = _pause(state, start, Issue(code=result.issues[0].code, message=message))
            run["issues"] = [issue.model_dump() for issue in result.issues]
            return Command(update={**changes, "run": run}, goto="wait")
        changes["run"] = _run(state, "plan", start, "初次行程规划结束。", issues=result.issues,
                              status=result.status)
        if result.trip is not None:
            changes["trip"] = result.trip.model_dump(mode="json")
            changes["version"] = state["version"] + 1
        return Command(update=changes, goto=END)
