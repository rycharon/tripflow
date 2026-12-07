"""Weather watch request and public response models."""

from typing import Literal
from pydantic import BaseModel


class WatchInput(BaseModel):
    enabled: bool


class WeatherDay(BaseModel):
    date: str
    day_index: int
    condition: str | None = None
    night_condition: str | None = None
    needs_attention: bool = False


class WeatherWatch(BaseModel):
    enabled: bool = False
    data_mode: Literal["fixture", "live"]
    status: Literal["idle", "ready", "outside_forecast", "upstream_unavailable"] = "idle"
    checked_at: str | None = None
    published_at: str | None = None
    days: list[WeatherDay] = []
    message: str = ""
