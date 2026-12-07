"""Sandbox booking commands and public transaction views."""

from datetime import date, datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field


class Product(BaseModel):
    id: str
    name: str
    kind: Literal["lodging", "transport", "attraction"]
    unit_price_fen: int
    capacity_per_date: int
    currency: Literal["CNY"] = "CNY"




class BookingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    product_id: Annotated[str, Field(min_length=1, max_length=40)]
    date: date
    quantity: Annotated[int, Field(strict=True, ge=1, le=10)]
    idempotency_key: Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{8,80}$")]


class AmountConfirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    confirmed_total_fen: Annotated[int, Field(strict=True, ge=0)]


BookingStatus = Literal["awaiting_confirmation", "reserved", "paid", "cancelled", "refunded"]
BookingAction = Literal["confirm", "pay", "cancel"]


class BookingEvent(BaseModel):
    action: Literal["create", "confirm", "pay", "cancel"]
    status: BookingStatus
    at: datetime


class Booking(BaseModel):
    id: str
    mode: Literal["sandbox"] = "sandbox"
    status: BookingStatus
    product_id: str
    product_name: str
    date: date
    quantity: int
    unit_price_fen: int
    total_fen: int
    currency: Literal["CNY"] = "CNY"
    events: list[BookingEvent]
    payment_id: str | None = None
    refund_id: str | None = None
