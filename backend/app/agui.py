"""Publish TripFlow sessions as an AG-UI event stream on the local backend."""

import json
from typing import Any, Literal
from uuid import uuid4

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, ValidationError

from .workflow_state import MessageRequest, ReplanRequest, ResumeRequest

router = APIRouter(prefix="/api", tags=["AG-UI"])


class AgentMessage(BaseModel):
    role: str
    content: str | list[dict[str, Any]] | None = None


class AgentRun(BaseModel):
    threadId: str = Field(min_length=1, max_length=128)
    runId: str = Field(min_length=1, max_length=128)
    messages: list[AgentMessage] = Field(default_factory=list)
    forwardedProps: dict[str, Any] = Field(default_factory=dict)


class Operation(BaseModel):
    action: Literal["create", "replan", "resume", "get"] = "create"
    expected_version: int | None = None
    run_id: str | None = None
    request_id: str | None = None
    response: dict[str, Any] | None = None


def event(kind: str, **fields):
    return "data: " + json.dumps({"type": kind, **fields}, ensure_ascii=False) + "\n\n"


def user_message(body: AgentRun):
    for message in reversed(body.messages):
        if message.role == "user":
            content = message.content
            if isinstance(content, str):
                return content
            if isinstance(content, list):
                return "".join(item.get("text", "") for item in content
                               if item.get("type") == "text" and isinstance(item.get("text"), str))
    return ""


async def run_operation(sessions, body: AgentRun):
    operation = Operation.model_validate(body.forwardedProps)
    if operation.action == "get":
        return await sessions.get(body.threadId)
    if operation.action == "create":
        return await sessions.create(MessageRequest(message=user_message(body)).message)
    if operation.action == "replan":
        return await sessions.replan(body.threadId, ReplanRequest(
            message=user_message(body), expected_version=operation.expected_version,
        ))
    return await sessions.resume(body.threadId, ResumeRequest(
        run_id=operation.run_id, request_id=operation.request_id,
        expected_version=operation.expected_version, response=operation.response,
    ))


def run_message(snapshot):
    run = snapshot.run
    if run.pending:
        return run.pending.message
    if run.status == "completed":
        return f"行程已提交，版本 v{snapshot.version}。"
    if run.status == "cancelled":
        return "已取消调整，保留原行程。"
    return " ".join(issue.message for issue in run.issues) or "已读取会话。"


@router.post("/agui")
async def agui_run(body: AgentRun, request: Request):
    async def stream():
        yield event("RUN_STARTED", threadId=body.threadId, runId=body.runId)
        try:
            snapshot = await run_operation(request.app.state.sessions, body)
        except ValidationError:
            yield event("RUN_ERROR", message="AG-UI 请求缺少参数或参数无效。", code="VALIDATION_ERROR")
            return
        except Exception as error:
            from .main import ApiError
            if isinstance(error, ApiError):
                yield event("RUN_ERROR", message=str(error), code=error.code)
            else:
                yield event("RUN_ERROR", message="AG-UI 会话暂不可用。", code="INTERNAL_ERROR")
            return
        yield event("STATE_SNAPSHOT", snapshot=snapshot.model_dump(mode="json"))
        message_id = uuid4().hex
        yield event("TEXT_MESSAGE_START", messageId=message_id, role="assistant")
        yield event("TEXT_MESSAGE_CONTENT", messageId=message_id, delta=run_message(snapshot))
        yield event("TEXT_MESSAGE_END", messageId=message_id)
        yield event("RUN_FINISHED", threadId=body.threadId, runId=body.runId)

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})
