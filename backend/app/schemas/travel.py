"""Travel query results, references and public price fields."""

from datetime import date as TravelDate, datetime
from typing import Literal

from pydantic import BaseModel, Field

from backend.app.schemas.bookings import Product


class Source(BaseModel):
    kind: Literal["official_reference", "live_map", "map_reference"]
    name: str
    url: str
    checked_on: str | None = None
    retrieved_at: datetime | None = None


class Link(BaseModel):
    label: str
    url: str


class Price(BaseModel):
    status: Literal["unknown", "published"] = "unknown"
    amount_fen: int | None = None
    range_fen: tuple[int, int] | None = None
    currency: Literal["CNY"] = "CNY"
    source: str | None = None
    scope: str | None = None


class Availability(BaseModel):
    status: Literal["unknown"] = "unknown"
    source: str | None = None


class Option(BaseModel):
    id: str
    name: str
    description: str
    address: str | None = None
    opening_hours: str | None = None
    opening_status: Literal["official_schedule", "map_unverified", "unknown"] = "unknown"
    regular_open_on_date: bool | None = None
    duration_min: int | None = None
    distance_km: float | None = None
    price: Price = Field(default_factory=Price)
    availability: Availability = Field(default_factory=Availability)
    sources: list[Source] = Field(default_factory=list)
    links: list[Link] = Field(default_factory=list)


class Results(BaseModel):
    data_mode: Literal["fixture", "live"]
    status: Literal["ok", "partial", "no_results", "upstream_unavailable"]
    date: TravelDate | None = None
    options: list[Option]
    notes: list[str]
    links: list[Link] = Field(default_factory=list)


class Catalog(BaseModel):
    mode: Literal["sandbox"] = "sandbox"
    products: list[Product]
