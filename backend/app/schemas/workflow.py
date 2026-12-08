"""Serializable state for checkpoints and the public trip API."""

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


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["submit", "search_nearby", "get_poi_details", "delegate_attractions", "ask", "finish"]
    poi_ids: list[str] = Field(default_factory=list, max_length=4)
    keywords: Text | None = Field(default=None, max_length=60)
    poi_id: str | None = None
    message: Text | None = Field(default=None, max_length=300)


class Pending(BaseModel):
    request_id: str
    type: Literal["clarification", "confirmation", "selection"]
    message: str
    candidates: list[CandidateEvidence] = Field(default_factory=list)
    city: str | None = None

    @model_serializer(mode="wrap")
    def serialize(self, handler):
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
    agent: Literal["planner", "attractions", "lodging"] | None = None
    task_id: str | None = None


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


class Snapshot(BaseModel):
    schema_version: Literal[1] = 1
    workflow_version: Literal["1", "2"] = "1"
    state_revision: int = 0
    event_cursor: int = 0
    messages: list[ConversationMessage] = Field(default_factory=list)
    thread_id: str
    version: int
    data_mode: Literal["live", "fixture"]
    model_mode: Literal["live", "scripted"]
    trip: TripPlan | None = None
    run: Run


class WorkflowState(TypedDict, total=False):
    schema_version: int
    workflow_version: str
    version: int
    data_mode: str
    model_mode: str
    trip: dict | None
    draft: dict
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
    submitted: list[list[str]]
    base_version: int
    approved_request: str | None
    agent_steps: int
    specialist_results: dict
    initial_candidate_ids: list[str]
    selected_lodging: dict | None
    initial_task_id: str
    plan_feedback: list[dict]


class MessageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message: Text = Field(max_length=4000)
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
