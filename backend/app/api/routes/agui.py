"""Publish TripFlow sessions via AG-UI backed directly by LangGraph astream."""

import json
from typing import Any, Literal

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, ValidationError

from backend.app.core.errors import ApiError
from backend.app.services.sessions import reply_text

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
    user_id: str | None = Field(default=None, min_length=1, max_length=64)
    expected_version: int | None = Field(default=None, strict=True, ge=0)
    run_id: str | None = None
    request_id: str | None = None
    response: dict[str, Any] | None = None


def event(kind: str, **fields) -> str:
    return "data: " + json.dumps({"type": kind, **fields}, ensure_ascii=False) + "\n\n"


def user_message(body: AgentRun) -> str:
    for message in reversed(body.messages):
        if message.role == "user":
            content = message.content
            if isinstance(content, str):
                return content
            if isinstance(content, list):
                return "".join(
                    item.get("text", "") for item in content
                    if item.get("type") == "text" and isinstance(item.get("text"), str)
                )
    return ""


@router.post("/agui")
async def agui_run(body: AgentRun, request: Request):
    sessions = request.app.state.sessions
    prepared_error = None
    snapshot = None
    stream_iter = None
    thread_id, run_id = body.threadId, body.runId

    try:
        operation = Operation.model_validate(body.forwardedProps)
        if operation.action == "get":
            snapshot = await sessions.get(body.threadId)
            thread_id, run_id = snapshot.thread_id, snapshot.run.run_id
        else:
            thread_id, run_id, stream_iter = await sessions.run_stream(
                operation.action,
                thread_id=None if operation.action == "create" else body.threadId,
                message=user_message(body) if operation.action != "resume" else "",
                user_id=(operation.user_id.strip() if operation.user_id and operation.user_id.strip() else "default"),
                expected_version=operation.expected_version,
                run_id=operation.run_id,
                request_id=operation.request_id,
                response=operation.response,
            )
    except (ValidationError, ApiError) as error:
        prepared_error = error

    async def stream():
        yield event("RUN_STARTED", threadId=thread_id, runId=run_id)
        try:
            if prepared_error:
                raise prepared_error
            final_snapshot = snapshot
            if stream_iter is not None:
                async for kind, payload in stream_iter:
                    if kind == "event":
                        mode, chunk = payload
                        if mode == "custom" and isinstance(chunk, dict):
                            yield event("CUSTOM", name="tripflow.trace", value=chunk)
                        elif mode == "updates" and isinstance(chunk, dict):
                            for node_name in chunk:
                                yield event(
                                    "CUSTOM",
                                    name="tripflow.node",
                                    value={"node": node_name, "thread_id": thread_id, "run_id": run_id},
                                )
                    elif kind == "snapshot":
                        final_snapshot = payload
            if final_snapshot is None:
                raise ApiError(500, "INTERNAL_ERROR", "工作流未返回有效状态。")
        except ValidationError:
            yield event("RUN_ERROR", message="AG-UI 请求缺少参数或参数无效。", code="VALIDATION_ERROR")
            return
        except ApiError as error:
            yield event("RUN_ERROR", message=str(error), code=error.code)
            return
        except Exception:
            yield event("RUN_ERROR", message="AG-UI 会话暂不可用。", code="INTERNAL_ERROR")
            return

        yield event("STATE_SNAPSHOT", snapshot=final_snapshot.model_dump(mode="json"))
        message_id = f"{run_id}:assistant"
        yield event("TEXT_MESSAGE_START", messageId=message_id, role="assistant")
        yield event("TEXT_MESSAGE_CONTENT", messageId=message_id, delta=reply_text(final_snapshot))
        yield event("TEXT_MESSAGE_END", messageId=message_id)
        yield event("RUN_FINISHED", threadId=thread_id, runId=run_id)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )
