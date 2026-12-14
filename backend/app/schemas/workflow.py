"""Serializable state for checkpoints and the public trip API.

定义 LangGraph 检查点持久化的 WorkflowState、对外暴露的 Snapshot（行程 + 当前运行）、
动态重排变更补丁（ChangePatch）、以及人工恢复请求体。
"""

from typing import Annotated, Literal, TypedDict

from pydantic import BaseModel, ConfigDict, Field, model_serializer

from backend.app.schemas.trips import BudgetSummary, ConfirmedOpening, DayPlan, Issue, Text, TripPlan
from backend.app.schemas.contracts import ConversationMessage
from backend.app.schemas.agents import CandidateEvidence, LodgingSelection, SpecialistResult


class ChangePatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["rain", "closure", "move", "delay"] | None = None
    affected_day: int | None = None
    target_poi: Text | None = None
    destination_day: int | None = None
    start_at: str | None = None
    delay_minutes: int | None = Field(default=None, gt=0)
    return_by: str | None = None
    unresolved_return: bool | None = None
    indoor_only: bool | None = None
    replacement_indoor_only: bool | None = None
    confirmed_openings: list[ConfirmedOpening] | None = None
    confirmed_indoor_pois: list[Text] | None = None


class Disruption(BaseModel):
    type: Literal["rain", "closure", "move", "delay"]
    affected_day: int
    target_poi_id: str | None = None
    destination_day: int | None = None


class RequestedConstraints(BaseModel):
    start_at: str | None = None
    return_by: str | None = None
    indoor_only: bool | None = None
    replacement_indoor_only: bool | None = None


class Pending(BaseModel):
    """当前等待前端人工介入的挂起请求（追问、确认调整、或选择住宿）。"""

    request_id: str
    type: Literal["clarification", "confirmation", "selection"]
    message: str
    candidates: list[CandidateEvidence] = Field(default_factory=list)
    city: str | None = None

    @model_serializer(mode="wrap")
    def serialize(self, handler):
        # 仅在住宿选择挂起时下发候选列表和城市，保持追问/确认载荷精简。
        result = handler(self)
        if self.type != "selection":
            result.pop("candidates", None)
            result.pop("city", None)
        return result


class TraceStep(BaseModel):
    step: int
    kind: str
    status: str
    duration_ms: int
    summary: str
    tool_name: str | None = None
    agent: Literal["planner", "attractions", "lodging", "memory"] | None = None
    task_id: str | None = None
    tool_input: dict | None = None
    tool_output: dict | None = None
    tokens: int | None = None
    parallel_group: str | None = None


class DayChange(BaseModel):
    before_day: DayPlan
    after_day: DayPlan


class Proposal(DayChange):
    budget_after: BudgetSummary
    removed_must_visit_ids: list[str]
    additional_days: list[DayChange] = Field(default_factory=list)


class Run(BaseModel):
    run_id: str
    kind: Literal["plan", "replan"]
    status: Literal[
        "running", "completed", "needs_clarification", "awaiting_confirmation", "awaiting_selection",
        "no_feasible_plan", "cancelled", "upstream_unavailable",
    ] = "running"
    disruption: Disruption | None = None
    requested_constraints: RequestedConstraints | None = None
    proposal: Proposal | None = None
    pending: Pending | None = None
    issues: list[Issue] = Field(default_factory=list)
    trace: list[TraceStep] = Field(default_factory=list)
    tasks: list[SpecialistResult] = Field(default_factory=list)
    applied_preferences: dict = Field(default_factory=dict)
    preference_changes: list[dict] = Field(default_factory=list)
    preference_errors: list[str] = Field(default_factory=list)
    repair_rounds: int = 0
    context_metrics: dict = Field(default_factory=dict)


class Snapshot(BaseModel):
    """前端工作台渲染所需的完整会话快照（含已提交行程版本、运行追踪、状态修订号与历史消息）。"""

    schema_version: Literal[1] = 1
    workflow_version: Literal["5"] = "5"
    state_revision: int = 0
    event_cursor: int = 0
    messages: list[ConversationMessage] = Field(default_factory=list)
    thread_id: str
    user_id: str = "default"
    version: int
    trip: TripPlan | None = None
    run: Run


class WorkflowState(TypedDict, total=False):
    """LangGraph 检查点中跨节点流转的可序列化状态字典。"""

    schema_version: int
    workflow_version: str
    version: int
    trip: dict | None
    draft: dict
    effective_draft: dict
    requirement_sources: dict
    confirmed_requirements: dict
    preference_snapshot: dict
    preference_message_id: str
    conversation_summary: str
    summary_through: int
    thread_id: str
    run: dict
    message: str
    change: dict
    decision: dict
    decision_steps: int
    searches: dict
    details: dict
    travel_cache: dict
    closures: dict
    indoor_verified: list[str]
    base_version: int
    approved_request: str | None
    agent_steps: int
    research_results: dict
    selected_lodging: dict | None
    plan_feedback: list[dict]
    user_id: str
    weather_summary: dict | None
    routes_ready: bool
    repair_rounds: int
    itinerary_draft: dict | None
    validated_trip: dict | None


class MessageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message: Text = Field(max_length=4000)
    user_id: Text | None = Field(default=None, max_length=64)
    operation_id: Text | None = Field(default=None, max_length=128)


class ReplanRequest(MessageRequest):
    expected_version: Annotated[int, Field(ge=0, strict=True)]


class Answer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["answer"]
    text: Text = Field(max_length=4000)


class Approval(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["approve", "reject", "cancel"]


class ResumeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    run_id: Text
    request_id: Text
    expected_version: Annotated[int, Field(ge=0, strict=True)]
    response: Annotated[Answer | Approval | LodgingSelection, Field(discriminator="action")]
    operation_id: Text | None = Field(default=None, max_length=128)
