"""Task boundaries for the specialist agents planned after the UI migration."""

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
    reason: str
    evidence: list[Evidence] = Field(default_factory=list)
    missing_fields: list[str] = Field(default_factory=list)


class SpecialistResult(BaseModel):
    task_id: str
    status: Literal["completed", "needs_clarification", "no_results", "upstream_unavailable"]
    candidates: list[CandidateEvidence] = Field(default_factory=list)
    issues: list[str] = Field(default_factory=list)


class LodgingSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: str
    candidate_id: str
    expected_version: int = Field(ge=0)
