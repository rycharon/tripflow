"""Transport contracts shared by REST, AG-UI and the React workbench."""

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class ConversationMessage(BaseModel):
    id: str
    seq: int = 0
    role: Literal["user", "assistant"]
    content: str


class SessionCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["create", "replan", "resume"]
    thread_id: str | None = None
    message: str | None = None
    expected_version: int | None = Field(default=None, strict=True, ge=0)
    run_id: str | None = None
    request_id: str | None = None
    response: dict[str, Any] | None = None
