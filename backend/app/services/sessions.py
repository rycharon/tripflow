"""Versioned trip sessions and checkpoint execution."""

import asyncio
from contextlib import asynccontextmanager
from uuid import uuid4

from langgraph.types import Command

from backend.app.core.errors import ApiError, conflict
from backend.app.schemas.trips import Issue
from backend.app.schemas.workflow import Run, Snapshot


class Sessions:
    def __init__(self, settings, graph):
        self.settings = settings
        self.graph = graph
        self.busy = set()

    def config(self, thread_id):
        return {"configurable": {"thread_id": thread_id}, "recursion_limit": 2 * max(self.settings.step_limit, self.settings.agent_step_limit) + 15}

    @asynccontextmanager
    async def writing(self, thread_id):
        if thread_id in self.busy:
            raise conflict("该会话正在写入，请稍后刷新。")
        self.busy.add(thread_id)
        try:
            yield
        finally:
            self.busy.discard(thread_id)

    async def execute(self, thread_id, command, starting_run=None):
        config = self.config(thread_id)
        try:
            async with asyncio.timeout(self.settings.workflow_timeout):
                await self.graph.ainvoke(command, config, durability="sync")
        except TimeoutError:
            checkpoint = await self.graph.aget_state(config)
            current = checkpoint.values.get("run")
            if current and (not starting_run or current["run_id"] == starting_run["run_id"]):
                run = Run.model_validate(current)
                if (not checkpoint.next and run.status != "running") or checkpoint.interrupts:
                    return
            else:
                run = Run.model_validate(starting_run)
            issue = Issue(code="workflow_timeout", message="处理超时，已保留已提交的行程。请稍后重试。")
            run = run.model_copy(update={"status": "upstream_unavailable", "pending": None, "issues": [issue]})
            patch = dict(command) if isinstance(command, dict) and not checkpoint.values else {}
            patch["run"] = run.model_dump(mode="json")
            await self.graph.aupdate_state(config, patch, as_node="commit")

    async def load(self, thread_id, *, recover=False):
        config = self.config(thread_id)
        checkpoint = await self.graph.aget_state(config)
        if not checkpoint.values.get("run"):
            raise ApiError(404, "THREAD_NOT_FOUND", "找不到此行程会话。")
        state = checkpoint.values
        if state.get("schema_version", 1) != 1 or state.get("workflow_version", "1") not in ("1", "2"):
            raise conflict("该会话需要对应的工作流版本，请使用匹配版本的服务。")
        if recover:
            if (state["data_mode"], state["model_mode"]) != (self.settings.data_mode, self.settings.model_mode):
                raise conflict("当前服务模式与会话不同，请使用原模式恢复。")
            if checkpoint.next and not checkpoint.interrupts:
                await self.execute(thread_id, None)
                checkpoint = await self.graph.aget_state(config)
        return checkpoint

    @staticmethod
    def view(thread_id, checkpoint):
        return Snapshot.model_validate({"thread_id": thread_id, **checkpoint.values})

    async def get(self, thread_id):
        return self.view(thread_id, await self.load(thread_id))

    async def create(self, message, *, thread_id=None, run_id=None):
        thread_id = thread_id or uuid4().hex
        start = {
            "schema_version": 1, "workflow_version": "2", "agent_steps": 0, "specialist_results": {},
            "version": 0, "trip": None, "draft": {}, "message": message, "travel_cache": {}, "closures": {},
            "data_mode": self.settings.data_mode, "model_mode": self.settings.model_mode,
            "run": Run(run_id=run_id or uuid4().hex, kind="plan").model_dump(mode="json"),
        }
        async with self.writing(thread_id):
            await self.execute(thread_id, start, start["run"])
            return await self.get(thread_id)

    @staticmethod
    def check_version(state, version):
        if version != state["version"]:
            raise conflict("行程版本已经变化，请刷新后再试。")

    async def replan(self, thread_id, request, *, run_id=None):
        async with self.writing(thread_id):
            checkpoint = await self.load(thread_id, recover=True)
            state = checkpoint.values
            self.check_version(state, request.expected_version)
            if state["trip"] is None or checkpoint.next:
                raise conflict("当前会话没有已提交行程，或仍有请求待处理。")
            start = {
                "message": request.message, "base_version": state["version"],
                "run": Run(run_id=run_id or uuid4().hex, kind="replan").model_dump(mode="json"),
                "change": {}, "decision": {}, "decision_steps": 0, "searches": {}, "details": {},
                "submitted": [], "approved_request": None,
                "agent_steps": 0,
            }
            await self.execute(thread_id, start, start["run"])
            result = await self.get(thread_id)
            return self._check_change_result(result)

    @staticmethod
    def _check_change_result(result):
        for issue in result.run.issues:
            if issue.code in ("invalid_day", "invalid_destination_day", "poi_not_in_day"):
                raise ApiError(422, "VALIDATION_ERROR", issue.message)
        return result

    async def resume(self, thread_id, request):
        async with self.writing(thread_id):
            checkpoint = await self.load(thread_id, recover=True)
            state = checkpoint.values
            self.check_version(state, request.expected_version)
            run = Run.model_validate(state["run"])
            pending = run.pending
            if (pending is None or not checkpoint.interrupts or request.run_id != run.run_id
                    or request.request_id != pending.request_id):
                raise conflict("本次确认或追问已经结束，或请求 ID 已过期。")
            valid_actions = {"clarification": ("answer", "cancel"), "confirmation": ("approve", "reject"),
                             "selection": ("select", "cancel")}[pending.type]
            if request.response.action not in valid_actions:
                raise ApiError(422, "VALIDATION_ERROR", "回复操作与当前待处理请求不符。")
            if request.response.action == "select" and request.response.candidate_id not in {item.poi_id for item in pending.candidates}:
                raise ApiError(422, "VALIDATION_ERROR", "请选择当前推荐列表中的住宿。")
            await self.execute(thread_id, Command(resume=request.response.model_dump(mode="json")))
            return self._check_change_result(await self.get(thread_id))
