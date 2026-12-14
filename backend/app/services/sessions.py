"""Versioned trip sessions backed by LangGraph AsyncPostgresSaver."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import uuid4

from langgraph.types import Command

from backend.app.core.errors import ApiError, conflict
from backend.app.schemas.trips import Issue
from backend.app.schemas.workflow import ReplanRequest, ResumeRequest, Run, Snapshot
from backend.app.storage.messages import MessageStore


def reply_text(snapshot: Snapshot) -> str:
    """Persist the same meaningful choices/results users see, including stable candidate IDs."""
    run = snapshot.run
    parts = []
    if run.pending:
        parts.append(run.pending.message)
        parts.extend(f"备选{i}: {c.name} (ID={c.poi_id})，{c.address}；{c.reason}"
            for i, c in enumerate(run.pending.candidates, 1))
    elif run.status == "completed":
        parts.append(f"行程已提交，版本 v{snapshot.version}。")
    elif run.status == "cancelled":
        parts.append("已取消本次调整，原行程保留。")
    else:
        parts.append(" ".join(issue.message for issue in run.issues) or "已读取会话。")
    days = []
    if run.proposal:
        parts.append("以下是待确认草案，尚未替换已提交行程：")
        days = [run.proposal.after_day, *[item.after_day for item in run.proposal.additional_days]]
    elif snapshot.trip and run.status == "completed":
        days = snapshot.trip.days
    for day in days:
        stops = " → ".join(f"{stop.name}(ID={stop.poi_id}) {stop.visit_start_time}–{stop.departure_time}" for stop in day.stops)
        parts.append(f"第{day.day_index}天 {day.date}: {stops}；{day.return_time}返回。")
    for change in run.preference_changes:
        parts.append(f"已{'保存' if change['operation'] == 'set' else '删除'}默认偏好 {change['field']}。")
    parts.extend(run.preference_errors)
    return "\n".join(parts)


class Sessions:
    def __init__(self, settings, graph, messages: MessageStore | None = None):
        self.settings = settings
        self.graph = graph
        self.messages = messages or MessageStore(settings)
        self.busy: set[str] = set()

    def config(self, thread_id: str) -> dict[str, Any]:
        return {
            "configurable": {"thread_id": thread_id},
            "recursion_limit": 2 * max(self.settings.step_limit, self.settings.agent_step_limit) + 15,
        }

    @asynccontextmanager
    async def writing(self, thread_id: str):
        if thread_id in self.busy:
            raise conflict("该会话正在写入，请稍后刷新。")
        self.busy.add(thread_id)
        try:
            yield
        finally:
            self.busy.discard(thread_id)

    async def _handle_timeout(self, thread_id: str, command: Any, starting_run: dict | None):
        config = self.config(thread_id)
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

    async def execute(self, thread_id: str, command: Any, starting_run: dict | None = None):
        config = self.config(thread_id)
        try:
            async with asyncio.timeout(self.settings.workflow_timeout):
                await self.graph.ainvoke(command, config, durability="sync")
        except TimeoutError:
            await self._handle_timeout(thread_id, command, starting_run)

    async def stream_execute(self, thread_id: str, command: Any, starting_run: dict | None = None) -> AsyncIterator[tuple[str, Any]]:
        config = self.config(thread_id)
        try:
            async with asyncio.timeout(self.settings.workflow_timeout):
                async for mode, chunk in self.graph.astream(
                    command, config, stream_mode=["updates", "custom"], durability="sync"
                ):
                    yield mode, chunk
        except TimeoutError:
            await self._handle_timeout(thread_id, command, starting_run)

    async def load(self, thread_id: str, *, recover: bool = False):
        config = self.config(thread_id)
        checkpoint = await self.graph.aget_state(config)
        if not checkpoint.values.get("run"):
            raise ApiError(404, "THREAD_NOT_FOUND", "找不到此行程会话。")
        state = checkpoint.values
        if state.get("schema_version", 1) != 1 or state.get("workflow_version") != "5":
            raise conflict("该会话使用旧版记忆状态，请新建行程；历史记录仍保留。")
        if recover:
            if checkpoint.next and not checkpoint.interrupts:
                await self.execute(thread_id, None)
                checkpoint = await self.graph.aget_state(config)
        return checkpoint

    def view(self, thread_id: str, checkpoint) -> Snapshot:
        messages = self.messages.list(thread_id)
        values = dict(checkpoint.values)
        run = dict(values["run"])
        run["tasks"] = list(values.get("research_results", {}).values())
        values["run"] = run
        return Snapshot.model_validate({
            "thread_id": thread_id,
            **values,
            "messages": [item.model_dump() for item in messages],
        })

    async def get(self, thread_id: str) -> Snapshot:
        return self.view(thread_id, await self.load(thread_id))

    def _prepare_create(self, message: str, thread_id: str | None = None, run_id: str | None = None, *, user_id: str = "default"):
        thread_id = thread_id or uuid4().hex
        start = {
            "schema_version": 1, "workflow_version": "5", "thread_id": thread_id, "user_id": user_id,
            "conversation_summary": "", "summary_through": 0,
            "agent_steps": 0, "research_results": {}, "base_version": 0,
            "version": 0, "trip": None, "draft": {}, "message": message, "travel_cache": {}, "closures": {},
            "run": Run(run_id=run_id or uuid4().hex, kind="plan").model_dump(mode="json"),
        }
        return thread_id, start

    async def _prepare_replan(self, thread_id: str, request: ReplanRequest, run_id: str | None = None):
        checkpoint = await self.load(thread_id, recover=True)
        state = checkpoint.values
        self.check_version(state, request.expected_version)
        if state["trip"] is None or checkpoint.next:
            raise conflict("当前会话没有已提交行程，或仍有请求待处理。")
        return {
            "message": request.message, "base_version": state["version"],
            "run": Run(run_id=run_id or uuid4().hex, kind="replan").model_dump(mode="json"),
            "change": {}, "decision": {}, "decision_steps": 0, "searches": {}, "details": {},
            "approved_request": None, "agent_steps": 0,
            "research_results": {}, "plan_feedback": [], "repair_rounds": 0, "routes_ready": False,
            "itinerary_draft": None, "validated_trip": None,
        }

    async def _prepare_resume(self, thread_id: str, request: ResumeRequest):
        checkpoint = await self.load(thread_id, recover=True)
        state = checkpoint.values
        self.check_version(state, request.expected_version)
        run = Run.model_validate(state["run"])
        pending = run.pending
        if (pending is None or not checkpoint.interrupts or request.run_id != run.run_id
                or request.request_id != pending.request_id):
            raise conflict("本次确认或追问已经结束，或请求 ID 已过期。")
        valid_actions = {
            "clarification": ("answer", "cancel"),
            "confirmation": ("approve", "reject"),
            "selection": ("select", "cancel"),
        }[pending.type]
        if request.response.action not in valid_actions:
            raise ApiError(422, "VALIDATION_ERROR", "回复操作与当前待处理请求不符。")
        if request.response.action == "select" and request.response.candidate_id not in {item.poi_id for item in pending.candidates}:
            raise ApiError(422, "VALIDATION_ERROR", "请选择当前推荐列表中的住宿。")
        return Command(resume=request.response.model_dump(mode="json"))

    def _record_user_message(self, thread_id: str, text: str | None) -> None:
        if text:
            self.messages.append(thread_id, "user", text)

    def _record_assistant_reply(self, thread_id: str, snapshot: Snapshot) -> Snapshot:
        reply = reply_text(snapshot)
        self.messages.append(thread_id, "assistant", reply)
        return snapshot.model_copy(update={"messages": self.messages.list(thread_id)})

    @staticmethod
    def check_version(state, version):
        if version != state["version"]:
            raise conflict("行程版本已经变化，请刷新后再试。")

    @staticmethod
    def _check_change_result(result: Snapshot) -> Snapshot:
        for issue in result.run.issues:
            if issue.code in ("invalid_day", "invalid_destination_day", "poi_not_in_day"):
                raise ApiError(422, "VALIDATION_ERROR", issue.message)
        return result

    async def create(self, message: str, *, thread_id: str | None = None, run_id: str | None = None, user_id: str = "default") -> Snapshot:
        thread_id, start = self._prepare_create(message, thread_id, run_id, user_id=user_id)
        async with self.writing(thread_id):
            self._record_user_message(thread_id, message)
            await self.execute(thread_id, start, start["run"])
            result = await self.get(thread_id)
            return self._record_assistant_reply(thread_id, result)

    async def replan(self, thread_id: str, request: ReplanRequest, *, run_id: str | None = None) -> Snapshot:
        async with self.writing(thread_id):
            start = await self._prepare_replan(thread_id, request, run_id)
            self._record_user_message(thread_id, request.message)
            await self.execute(thread_id, start, start["run"])
            result = self._check_change_result(await self.get(thread_id))
            return self._record_assistant_reply(thread_id, result)

    async def resume(self, thread_id: str, request: ResumeRequest) -> Snapshot:
        async with self.writing(thread_id):
            cmd = await self._prepare_resume(thread_id, request)
            text = getattr(request.response, "text", None) or {
                "approve": "接受调整", "reject": "保留原行程", "cancel": "取消本次请求", "select": "选择住宿 " + (getattr(request.response, "candidate_id", "") or ""),
            }.get(request.response.action)
            self._record_user_message(thread_id, text)
            await self.execute(thread_id, cmd)
            result = self._check_change_result(await self.get(thread_id))
            return self._record_assistant_reply(thread_id, result)

    async def run_stream(self, action: str, *, thread_id: str | None = None, message: str = "",
                         user_id: str = "default", expected_version: int | None = None,
                         run_id: str | None = None, request_id: str | None = None,
                         response: dict[str, Any] | None = None):
        resolved_run_id = run_id or uuid4().hex
        if action == "create":
            thread_id, initial = self._prepare_create(message, thread_id, resolved_run_id, user_id=user_id)
            user_text = message
        elif action == "replan":
            req = ReplanRequest(message=message, expected_version=expected_version)
            user_text = message
        else:
            req = ResumeRequest(run_id=run_id, request_id=request_id, expected_version=expected_version, response=response)
            user_text = (response or {}).get("text") or {
                "approve": "接受调整", "reject": "保留原行程", "cancel": "取消本次请求", "select": "选择住宿 " + ((response or {}).get("candidate_id") or ""),
            }.get((response or {}).get("action"))

        async def _events():
            async with self.writing(thread_id):
                # Version/request checks and execution share the same write boundary as REST.
                if action == "create":
                    payload, starting_run = initial, initial["run"]
                elif action == "replan":
                    payload = await self._prepare_replan(thread_id, req, resolved_run_id)
                    starting_run = payload["run"]
                else:
                    payload = await self._prepare_resume(thread_id, req)
                    starting_run = None
                self._record_user_message(thread_id, user_text)
                async for mode, chunk in self.stream_execute(thread_id, payload, starting_run):
                    yield "event", (mode, chunk)
                result = self._check_change_result(await self.get(thread_id))
                yield "snapshot", self._record_assistant_reply(thread_id, result)

        return thread_id, resolved_run_id, _events()
