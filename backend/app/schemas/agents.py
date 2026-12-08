"""Tasks and evidence exchanged by the planner and its specialists."""

from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class Evidence(BaseModel):
    source: str
    checked_on: date | None = None
    fields: list[str] = Field(default_factory=list)


class SpecialistTask(BaseModel):
    model_config = ConfigDict(extra="forbid")
    task_id: str
    parent_task_id: str
    role: Literal["attractions", "lodging"]
    city: Literal["南京", "苏州"]
    dates: list[date]
    requirements: list[str] = Field(default_factory=list)
    preferred_area: str | None = None
    step_limit: int = Field(default=5, ge=1)


class CandidateEvidence(BaseModel):
    poi_id: str
    name: str
    lng: float = Field(ge=-180, le=180)
    lat: float = Field(ge=-90, le=90)
    address: str = ""
    exposure: Literal["indoor", "mixed", "outdoor", "unknown"] = "unknown"
    opening: dict | None = None
    visit_duration_min: int = Field(default=60, gt=0)
    reason: str
    evidence: list[Evidence] = Field(default_factory=list)
    missing_fields: list[str] = Field(default_factory=list)


class ResearchStep(BaseModel):
    action: str
    summary: str
    tool_name: str | None = None
    duration_ms: int = 0
    status: str = "ok"


class SpecialistResult(BaseModel):
    task_id: str
    role: Literal["attractions", "lodging"] | None = None
    purpose: str = ""
    status: Literal["completed", "needs_clarification", "no_results", "upstream_unavailable"]
    candidates: list[CandidateEvidence] = Field(default_factory=list)
    issues: list[str] = Field(default_factory=list)
    searches: dict = Field(default_factory=dict)
    details: dict = Field(default_factory=dict)
    trace: list[ResearchStep] = Field(default_factory=list)
    steps_used: int = 0


class LodgingSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["select"]
    candidate_id: str = Field(min_length=1)
