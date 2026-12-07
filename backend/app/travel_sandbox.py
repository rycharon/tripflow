"""Persistent local reservations and simulated payment records."""

import json
import sqlite3
from contextlib import contextmanager
from datetime import UTC, date, datetime
from pathlib import Path
from threading import Lock
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field


class SandboxConflict(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class Product(BaseModel):
    id: str
    name: str
    kind: Literal["lodging", "transport", "attraction"]
    unit_price_fen: int
    capacity_per_date: int
    currency: Literal["CNY"] = "CNY"


PRODUCTS = {
    item.id: item for item in (
        Product(id="demo-hotel", name="演示酒店标准间（1 晚）", kind="lodging",
                unit_price_fen=29_900, capacity_per_date=4),
        Product(id="demo-rail", name="演示跨城车票（单程）", kind="transport",
                unit_price_fen=8_900, capacity_per_date=8),
        Product(id="demo-ticket", name="演示景点门票（单人）", kind="attraction",
                unit_price_fen=3_500, capacity_per_date=10),
    )
}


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


class BookingStore:
    def __init__(self, checkpoint_db_path: str):
        path = Path(checkpoint_db_path)
        self.path = path.with_name(f"{path.name}.travel-sandbox.sqlite3")
        self.memory = (sqlite3.connect(":memory:", check_same_thread=False)
                       if checkpoint_db_path == ":memory:" else None)
        self.lock = Lock()

    @contextmanager
    def transaction(self):
        # BEGIN IMMEDIATE serializes capacity checks and writes across workers.
        with self.lock:
            if self.memory is None:
                self.path.parent.mkdir(parents=True, exist_ok=True)
            db = self.memory if self.memory is not None else sqlite3.connect(self.path)
            try:
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    db.execute("""
                        CREATE TABLE IF NOT EXISTS bookings (
                            id TEXT PRIMARY KEY,
                            idempotency_key TEXT NOT NULL UNIQUE,
                            product_id TEXT NOT NULL,
                            service_date TEXT NOT NULL,
                            quantity INTEGER NOT NULL,
                            status TEXT NOT NULL,
                            booking TEXT NOT NULL
                        )
                    """)
                    db.execute("""
                        CREATE INDEX IF NOT EXISTS bookings_capacity
                        ON bookings (product_id, service_date, status)
                    """)
                    yield db
            finally:
                if self.memory is None:
                    db.close()

    @staticmethod
    def lookup(db: sqlite3.Connection, booking_id: str) -> Booking:
        row = db.execute("SELECT booking FROM bookings WHERE id = ?", (booking_id,)).fetchone()
        if row is None:
            raise KeyError(booking_id)
        return Booking.model_validate_json(row[0])

    def get(self, booking_id: str) -> Booking:
        with self.transaction() as db:
            return self.lookup(db, booking_id)

    def create(self, request: BookingRequest) -> Booking:
        with self.transaction() as db:
            row = db.execute("SELECT booking FROM bookings WHERE idempotency_key = ?",
                             (request.idempotency_key,)).fetchone()
            if row is not None:
                previous = Booking.model_validate_json(row[0])
                if (previous.product_id, previous.date, previous.quantity) != (
                    request.product_id, request.date, request.quantity
                ):
                    raise SandboxConflict("SANDBOX_KEY_CONFLICT", "该预订请求标识已用于不同的订单。")
                return previous

            product = PRODUCTS[request.product_id]
            booking = Booking(
                id=uuid4().hex,
                status="awaiting_confirmation",
                product_id=product.id,
                product_name=product.name,
                date=request.date,
                quantity=request.quantity,
                unit_price_fen=product.unit_price_fen,
                total_fen=product.unit_price_fen * request.quantity,
                events=[BookingEvent(action="create", status="awaiting_confirmation", at=datetime.now(UTC))],
            )
            db.execute("INSERT INTO bookings VALUES (?, ?, ?, ?, ?, ?, ?)", (
                booking.id, request.idempotency_key, product.id, request.date.isoformat(),
                request.quantity, booking.status, booking.model_dump_json(),
            ))
            return booking

    @staticmethod
    def check_capacity(db: sqlite3.Connection, booking: Booking):
        (reserved,) = db.execute("""
            SELECT COALESCE(SUM(quantity), 0) FROM bookings
            WHERE product_id = ? AND service_date = ? AND status IN ('reserved', 'paid')
        """, (booking.product_id, booking.date.isoformat())).fetchone()
        if reserved + booking.quantity > PRODUCTS[booking.product_id].capacity_per_date:
            raise SandboxConflict("SANDBOX_NO_AVAILABILITY", "该日期的模拟库存不足，可减少数量或更改日期。")

    def update(self, booking_id: str, action: BookingAction, total: int | None = None) -> Booking:
        with self.transaction() as db:
            booking = self.lookup(db, booking_id)
            if action in ("confirm", "pay") and total != booking.total_fen:
                raise SandboxConflict("SANDBOX_AMOUNT_MISMATCH", "确认金额与订单金额不一致，请重新核对。")
            if any(event.action == action for event in booking.events):
                return booking
            if action == "confirm" and booking.status == "awaiting_confirmation":
                self.check_capacity(db, booking)
                booking.status = "reserved"
            elif action == "pay" and booking.status == "reserved":
                booking.status = "paid"
                booking.payment_id = f"sandbox-pay-{uuid4().hex}"
            elif action == "cancel" and booking.status == "paid":
                booking.status = "refunded"
                booking.refund_id = f"sandbox-refund-{uuid4().hex}"
            elif action == "cancel" and booking.status in ("awaiting_confirmation", "reserved"):
                booking.status = "cancelled"
            else:
                raise SandboxConflict("SANDBOX_STATE_CONFLICT", "当前订单状态无法执行此操作。")
            booking.events.append(BookingEvent(action=action, status=booking.status, at=datetime.now(UTC)))
            db.execute("UPDATE bookings SET status = ?, booking = ? WHERE id = ?",
                       (booking.status, booking.model_dump_json(), booking.id))
            return booking
