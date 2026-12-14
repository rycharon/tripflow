"""Agent-authored itinerary inputs and factual validation feedback."""

from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from backend.app.schemas.trips import DayPlan


class DraftDay(BaseModel):
    model_config = ConfigDict(extra="forbid")
    day_index: int = Field(ge=1)
    date: date
    stops: list[str] = Field(max_length=4)

    @field_validator("stops")
    @classmethod
    def valid_stops(cls, value: list[str]):
        cleaned = [item.strip() for item in value]
        if any(not item for item in cleaned):
            raise ValueError("poi_id must not be empty")
        return cleaned


class ItineraryDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")
    days: list[DraftDay] = Field(min_length=1, max_length=3)
    reason: str = Field(default="", max_length=600)


class PlannerDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["research_attractions", "recommend_lodging", "get_weather", "get_travel_times", "submit", "ask", "finish"]
    itinerary: ItineraryDraft | None = None
    message: str | None = Field(default=None, max_length=600)
    keywords: str | None = Field(default=None, max_length=80)

    @model_validator(mode="after")
    def submission_has_draft(self):
        if self.action == "submit" and self.itinerary is None:
            raise ValueError("submit requires a complete itinerary draft")
        if self.action != "submit" and self.itinerary is not None:
            raise ValueError("Only submit may carry an itinerary")
        return self


class ValidationConflict(BaseModel):
    code: str
    message: str
    day_index: int | None = None
    poi_id: str | None = None
    expected: str | None = None
    actual: str | None = None


class ValidationResult(BaseModel):
    days: list[DayPlan] = Field(default_factory=list)
    conflicts: list[ValidationConflict] = Field(default_factory=list)

    @property
    def valid(self):
        return not self.conflicts
