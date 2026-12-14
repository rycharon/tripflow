"""Typed inputs and results for the initial itinerary workflow.

定义旅游规划领域的全部核心数据结构：时间窗、POI 资料、需求草稿（TripDraft）、
最终确认意图（TripIntent）、单日停靠点与时间线（DayPlan）及预算汇总。
"""

from datetime import date
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from backend.app.schemas.maps import Coordinate, TransportMode


Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Money = Annotated[Decimal, Field(ge=0, max_digits=12, decimal_places=2)]
Pace = Literal["relaxed", "moderate", "intensive"]
ExpenseCategory = Literal["tickets", "local_transport", "meals", "lodging", "intercity"]
BudgetScope = Literal["local", "trip"]
City = Literal["南京", "苏州"]
SUPPORTED_CITIES: tuple[City, ...] = ("南京", "苏州")


def normalize_city(value: str | None) -> City | None:
    """将用户输入或高德返回的“南京市/苏州市”归一化为受支持的标准城市名。"""
    if value is None:
        return None
    name = value.strip().removesuffix("市")
    return next((city for city in SUPPORTED_CITIES if city == name), None)


def clock_min(value: str) -> int:
    """将 `HH:mm`（支持 `24:00`）转换为自零点起的分钟数，便于时间窗计算。"""
    if len(value) == 5 and value[2] == ":" and value[:2].isdigit() and value[3:].isdigit():
        hour, minute = int(value[:2]), int(value[3:])
        if (0 <= hour < 24 and 0 <= minute < 60) or (hour == 24 and minute == 0):
            return hour * 60 + minute
    raise ValueError("Expected a valid HH:mm time")


def clock_text(minutes: int) -> str:
    """将分钟数格式化回 `HH:mm` 字符串。"""
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


class OpenHours(BaseModel):
    opens: str
    closes: str
    last_entry: str | None = None

    @model_validator(mode="after")
    def validate_times(self):
        start, end = clock_min(self.opens), clock_min(self.closes)
        if start >= end:
            raise ValueError("Opening time must be before closing time")
        if self.last_entry is not None and not start <= clock_min(self.last_entry) <= end:
            raise ValueError("Last entry must be in the opening window")
        return self


class Season(BaseModel):
    from_mmdd: str
    until_mmdd: str


class WeeklyHours(OpenHours):
    days: list[Annotated[int, Field(ge=1, le=7)]]
    season: Season | None = None

    def applies(self, today: date) -> bool:
        """判断当前分季节/星期开放规则是否适用于指定日期（支持跨年冬季区间如 11-01 至 02-29）。"""
        if today.isoweekday() not in self.days:
            return False
        if self.season is None:
            return True
        start, end = self.season.from_mmdd, self.season.until_mmdd
        month_day = today.strftime("%m-%d")
        if start <= end:
            return start <= month_day <= end
        # 跨年季节区间（例如 10-15 到次年 02-29）
        return month_day >= start or month_day <= end


class OpeningSchedule(BaseModel):
    windows: list[WeeklyHours]
    closed_weekdays: list[int]
    source_url: str
    checked_on: date


class Place(BaseModel):
    poi_id: str
    name: str
    address: str
    coordinate: Coordinate
    aliases: list[str] = Field(default_factory=list)


class CatalogPoi(Place):
    exposure: Literal["indoor", "mixed", "outdoor", "unknown"]
    visit_duration_min: int = Field(gt=0)
    interests: list[str] = Field(default_factory=list)
    opening: OpeningSchedule | None = None
    location_source: str = "amap"
    duration_source: str = "project_estimate"
    reported_hours: str | None = None


class ConfirmedOpening(OpenHours):
    poi_name: Text
    date: date


class Expense(BaseModel):
    category: ExpenseCategory
    amount: Money
    estimated: bool


class TripDraft(BaseModel):
    """Only stated fields belong in a patch. Null fields leave prior values intact."""

    model_config = ConfigDict(extra="forbid")
    destination: Text | None = None
    start_date: date | None = None
    days: int | None = Field(default=None, ge=1)
    lodging: Text | None = None
    lodging_address: Text | None = None
    lodging_preference: Text | None = None
    transport_mode: TransportMode | None = None
    must_visit_names: list[Text] | None = None
    preferences: list[Text] | None = None
    pace: Pace | None = None
    budget_limit: Money | None = None
    budget_scope: BudgetScope | None = None
    expenses: list[Expense] | None = None
    confirmed_openings: list[ConfirmedOpening] | None = None


class ResolvedLodging(BaseModel):
    poi_id: str
    name: str
    lng: float
    lat: float
    source: str


class TripIntent(BaseModel):
    destination: City
    start_date: date
    days: Literal[2, 3]
    lodging: ResolvedLodging
    transport_mode: TransportMode = "driving"
    must_visit_poi_ids: list[str]
    preferences: list[str]
    pace: Pace
    budget_limit: Money | None = None
    budget_scope: BudgetScope | None = None


class DayConstraints(BaseModel):
    start_at: str = "09:00"
    return_by: str = "18:00"
    indoor_only: bool = False
    active_limit_min: int = Field(gt=0)

    @model_validator(mode="after")
    def validate_day(self):
        if clock_min(self.start_at) >= clock_min(self.return_by):
            raise ValueError("Day end must be after departure")
        return self


class Stop(BaseModel):
    poi_id: str
    name: str
    lng: float
    lat: float
    arrival_time: str
    visit_start_time: str
    departure_time: str
    commute_from_prev_min: int
    sources: dict[str, str]


class DayPlan(BaseModel):
    day_index: int
    date: date
    constraints: DayConstraints
    stops: list[Stop]
    total_commute_min: int
    total_commute_s: int
    active_min: int
    return_time: str
    estimated_cost: Money | None = None


class BudgetSummary(BaseModel):
    limit: Money | None
    items: list[Expense]
    known_total: Decimal
    estimated_total: Decimal
    missing_items: list[ExpenseCategory]
    known_over_limit: bool
    needs_confirmation: bool


class Issue(BaseModel):
    code: str
    message: str


class TripPlan(BaseModel):
    intent: TripIntent
    days: list[DayPlan]
    budget: BudgetSummary


class PlanResult(BaseModel):
    status: Literal["completed", "needs_clarification", "no_feasible_plan", "upstream_unavailable"]
    draft: TripDraft
    trip: TripPlan | None = None
    issues: list[Issue] = Field(default_factory=list)
