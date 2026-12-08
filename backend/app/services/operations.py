"""Own workflow tasks independently of their HTTP or SSE subscriber."""

import asyncio
from hashlib import sha256
import json
import logging
from uuid import uuid4

from ..core.errors import ApiError, conflict
from ..schemas.contracts import OperationCommand, OperationView
from ..schemas.workflow import MessageRequest, ReplanRequest, ResumeRequest, Snapshot


def reply_text(snapshot):
    run = snapshot.run
    if run.pending:
        return run.pending.message
    if run.status == "completed":
        return f"行程已提交，版本 v{snapshot.version}。"
    if run.status == "cancelled":
        return "已取消本次调整。"
    return " ".join(issue.message for issue in run.issues) or "已读取会话。"


class Operations:
    def __init__(self, sessions, store):
        self.sessions = sessions
        self.store = store
        self.tasks = {}
        self.lock = asyncio.Lock()

    @staticmethod
    def validate(command):
        if command.action == "create":
            MessageRequest(message=command.message)
        elif command.action == "replan":
            ReplanRequest(message=command.message, expected_version=command.expected_version)
        else:
            ResumeRequest(run_id=command.run_id, request_id=command.request_id,
                          expected_version=command.expected_version, response=command.response)
        if command.action != "create" and not command.thread_id:
            raise ApiError(422, "VALIDATION_ERROR", "请提供行程会话。")

    async def start(self, command: OperationCommand, operation_id=None):
        self.validate(command)
        operation_id = operation_id or uuid4().hex
        payload = command.model_dump(mode="json")
        fingerprint = sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
        async with self.lock:
            previous = self.store.get(operation_id)
            if previous:
                if previous["fingerprint"] != fingerprint:
                    raise conflict("操作 ID 已用于其他请求。")
                return previous
            thread_id = uuid4().hex if command.action == "create" else command.thread_id
            if self.store.active(thread_id):
                raise conflict("该会话有运行正在执行或等待恢复。")
            if command.action != "create":
                await self.check_request(command)
            run_id = command.run_id if command.action == "resume" else uuid4().hex
            environment = {"data_mode": self.sessions.settings.data_mode, "model_mode": self.sessions.settings.model_mode}
            self.store.reserve(operation_id, thread_id, run_id, fingerprint, payload, environment)
            record = self.store.get(operation_id)
            self.launch(record)
            return record

    async def check_request(self, command):
        checkpoint = await self.sessions.load(command.thread_id)
        state = checkpoint.values
        self.sessions.check_version(state, command.expected_version)
        if (state["data_mode"], state["model_mode"]) != (self.sessions.settings.data_mode, self.sessions.settings.model_mode):
            raise conflict("请使用原数据和模型模式恢复会话。")
        if command.action == "replan":
            if state["trip"] is None or checkpoint.next:
                raise conflict("当前会话没有已提交行程，或仍有请求待处理。")
            return
        run = state["run"]
        pending = run.get("pending")
        if (not pending or not checkpoint.interrupts or command.run_id != run["run_id"]
                or command.request_id != pending["request_id"]):
            raise conflict("本次确认或追问已经结束，或请求 ID 已过期。")
        valid = {"clarification": ("answer", "cancel"), "confirmation": ("approve", "reject"),
                 "selection": ("select", "cancel")}[pending["type"]]
        if command.response["action"] not in valid:
            raise ApiError(422, "VALIDATION_ERROR", "回复操作与当前待处理请求不符。")
        if command.response["action"] == "select" and command.response["candidate_id"] not in {item["poi_id"] for item in pending.get("candidates", [])}:
            raise ApiError(422, "VALIDATION_ERROR", "请选择当前推荐列表中的住宿。")

    def launch(self, record, *, recovering=False):
        task = asyncio.create_task(self.work(record, recovering=recovering))
        self.tasks[record["operation_id"]] = task
        def finished(completed):
            if self.tasks.get(record["operation_id"]) is completed:
                self.tasks.pop(record["operation_id"], None)
        task.add_done_callback(finished)

    async def invoke(self, record):
        command = OperationCommand.model_validate(record["command"])
        if command.action == "create":
            return await self.sessions.create(command.message, thread_id=record["thread_id"], run_id=record["run_id"])
        if command.action == "replan":
            request = ReplanRequest(message=command.message, expected_version=command.expected_version)
            return await self.sessions.replan(record["thread_id"], request, run_id=record["run_id"])
        request = ResumeRequest(run_id=command.run_id, request_id=command.request_id,
                                expected_version=command.expected_version, response=command.response)
        return await self.sessions.resume(record["thread_id"], request)

    async def continue_run(self, record):
        config = self.sessions.config(record["thread_id"])
        checkpoint = await self.sessions.graph.aget_state(config)
        state = checkpoint.values
        current = state.get("run", {})
        if current.get("run_id") != record["run_id"]:
            return await self.invoke(record)
        if (state.get("data_mode"), state.get("model_mode")) != (self.sessions.settings.data_mode, self.sessions.settings.model_mode):
            raise conflict("请用原数据和模型模式恢复运行。")
        command = record["command"]
        if checkpoint.interrupts and command["action"] == "resume":
            pending = current.get("pending")
            if pending and pending["request_id"] == command["request_id"]:
                return await self.invoke(record)
        if checkpoint.next and not checkpoint.interrupts:
            async with self.sessions.writing(record["thread_id"]):
                await self.sessions.execute(record["thread_id"], None, current)
        return self.sessions._check_change_result(await self.sessions.get(record["thread_id"]))

    async def work(self, record, *, recovering=False):
        command = record["command"]
        message = command.get("message") or (command.get("response") or {}).get("text")
        if not message and command["action"] == "resume":
            message = {"approve": "接受调整", "reject": "保留原行程", "cancel": "取消本次请求", "select": "选择住宿"}.get(command["response"]["action"])
        self.store.started(record, message)
        try:
            snapshot = await self.continue_run(record) if recovering else await self.invoke(record)
            self.store.finish(record, snapshot.model_dump(mode="json"), reply=reply_text(snapshot))
        except asyncio.CancelledError:
            self.store.status(record["operation_id"], "interrupted")
            raise
        except ApiError as error:
            self.store.finish(record, error={"status": error.status, "code": error.code, "message": str(error)})
        except Exception:
            logging.getLogger(__name__).exception("Operation failed: %s", record["operation_id"])
            self.store.finish(record, error={"status": 500, "code": "INTERNAL_ERROR", "message": "工作流执行异常，请读取会话后重试。"})

    def record(self, operation_id):
        record = self.store.get(operation_id)
        if record is None:
            raise ApiError(404, "OPERATION_NOT_FOUND", "找不到本次操作。")
        return record

    def view(self, operation_id):
        record = self.record(operation_id)
        can_recover = record["status"] == "interrupted" or (
            record["status"] == "failed" and record["error"]["code"] == "INTERNAL_ERROR"
        )
        return OperationView.model_validate({**record, "can_recover": can_recover})

    async def wait(self, operation_id):
        task = self.tasks.get(operation_id)
        if task:
            await asyncio.shield(task)
        record = self.record(operation_id)
        if record["error"]:
            error = record["error"]
            raise ApiError(error["status"], error["code"], error["message"])
        if record["status"] != "completed":
            raise conflict("本次运行等待恢复，请使用恢复操作继续。")
        return Snapshot.model_validate(record["snapshot"])

    async def execute(self, command, operation_id=None):
        record = await self.start(command, operation_id)
        return await self.wait(record["operation_id"])

    async def read_snapshot(self, thread_id):
        while True:
            revision = self.store.revision(thread_id)
            snapshot = await self.sessions.get(thread_id)
            enriched = self.store.enrich(snapshot.model_dump(mode="json"))
            if revision == enriched["state_revision"]:
                return Snapshot.model_validate(enriched)

    async def recover(self, operation_id):
        async with self.lock:
            record = self.record(operation_id)
            environment = {"data_mode": self.sessions.settings.data_mode, "model_mode": self.sessions.settings.model_mode}
            if record["environment"] and record["environment"] != environment:
                raise conflict("请用原数据和模型模式恢复运行。")
            recoverable = record["status"] == "interrupted"
            if record["status"] == "failed":
                checkpoint = await self.sessions.graph.aget_state(self.sessions.config(record["thread_id"]))
                recoverable = bool(checkpoint.next and not checkpoint.interrupts
                                   and checkpoint.values.get("run", {}).get("run_id") == record["run_id"])
            if recoverable and operation_id not in self.tasks:
                self.store.status(operation_id, "queued")
                self.launch(record, recovering=True)
        return self.view(operation_id)

    async def close(self):
        tasks = list(self.tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.store.close()
