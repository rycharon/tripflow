"""Versioned transport contracts shared by REST, AG-UI and the workbench."""

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class OperationCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["create", "replan", "resume"]
    thread_id: str | None = None
    message: str | None = None
    expected_version: int | None = None
    run_id: str | None = None
    request_id: str | None = None
    response: dict[str, Any] | None = None


class ConversationMessage(BaseModel):
    id: str
    role: Literal["user", "assistant"]
    content: str


class RunEvent(BaseModel):
    event_id: str
    operation_id: str
    thread_id: str
    run_id: str
    event_seq: int
    state_revision: int
    type: str


class OperationView(BaseModel):
    operation_id: str
    thread_id: str
    run_id: str
    status: Literal["queued", "running", "interrupted", "completed", "failed"]
    snapshot: dict[str, Any] | None = None
    error: dict[str, Any] | None = None


class RecoveryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation_id: str = Field(min_length=1, max_length=128)
