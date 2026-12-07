"""Publish TripFlow sessions as an AG-UI event stream on the local backend."""

import json
from typing import Any, Literal
from uuid import uuid4

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, ValidationError

from backend.app.core.errors import ApiError
from backend.app.schemas.contracts import OperationCommand
from backend.app.services.operations import reply_text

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
    expected_version: int | None = Field(default=None, strict=True, ge=0)
    run_id: str | None = None
    request_id: str | None = None
    response: dict[str, Any] | None = None
    operation_id: str | None = Field(default=None, min_length=1, max_length=128)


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


@router.post("/agui")
async def agui_run(body: AgentRun, request: Request):
    operations = request.app.state.operations
    prepared_error = None
    snapshot = None
    record = None
    thread_id, run_id = body.threadId, body.runId
    # Reserve durable identities before the first event can reach the browser.
    try:
        operation = Operation.model_validate(body.forwardedProps)
        if operation.action == "get":
            snapshot = await operations.read_snapshot(body.threadId)
            thread_id, run_id = snapshot.thread_id, snapshot.run.run_id
        else:
            command = OperationCommand(
                action=operation.action, thread_id=None if operation.action == "create" else body.threadId,
                message=user_message(body) if operation.action != "resume" else None,
                expected_version=operation.expected_version, run_id=operation.run_id,
                request_id=operation.request_id, response=operation.response,
            )
            record = await operations.start(command, operation.operation_id or body.runId)
            thread_id, run_id = record["thread_id"], record["run_id"]
    except (ValidationError, ApiError) as error:
        prepared_error = error

    async def stream():
        yield event("RUN_STARTED", threadId=thread_id, runId=run_id)
        try:
            if prepared_error:
                raise prepared_error
            result = await operations.wait(record["operation_id"]) if record else snapshot
        except ValidationError:
            yield event("RUN_ERROR", message="AG-UI 请求缺少参数或参数无效。", code="VALIDATION_ERROR")
            return
        except Exception as error:
            if isinstance(error, ApiError):
                yield event("RUN_ERROR", message=str(error), code=error.code)
            else:
                yield event("RUN_ERROR", message="AG-UI 会话暂不可用。", code="INTERNAL_ERROR")
            return
        yield event("STATE_SNAPSHOT", snapshot=result.model_dump(mode="json"))
        message_id = uuid4().hex
        yield event("TEXT_MESSAGE_START", messageId=message_id, role="assistant")
        yield event("TEXT_MESSAGE_CONTENT", messageId=message_id, delta=reply_text(result))
        yield event("TEXT_MESSAGE_END", messageId=message_id)
        yield event("RUN_FINISHED", threadId=thread_id, runId=run_id)

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})
