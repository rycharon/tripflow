"""Travel query and sandbox transaction endpoints."""

from datetime import date as TravelDate
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request

from backend.app.core.errors import ApiError
from backend.app.schemas.travel import Catalog, Results
from backend.app.services import travel
from backend.app.storage.bookings import (
    PRODUCTS, AmountConfirmation, Booking, BookingAction, BookingRequest, BookingStore, SandboxConflict,
)

router = APIRouter(prefix="/api/travel-services", tags=["travel-services"])
Area = Annotated[str, Query(max_length=40)]
CityQuery = Annotated[str, Query(max_length=12)]


def error(status, code, message):
    return ApiError(status, code, message)


def map_tools(request: Request):
    return request.app.state.travel_services_tools


@router.get("/lodging")
async def lodging(request: Request, city: CityQuery = "南京", area: Area = "", date: TravelDate | None = None) -> Results:
    return await travel.lodging(city, area, date, mode=request.app.state.sessions.settings.data_mode,
                                open_tools=map_tools(request))


@router.get("/transport")
async def transport(request: Request, origin: CityQuery = "南京", destination: CityQuery = "苏州",
                    date: TravelDate | None = None) -> Results:
    return await travel.transport(origin, destination, date, mode=request.app.state.sessions.settings.data_mode,
                                  open_tools=map_tools(request))


@router.get("/attractions")
async def attractions(request: Request, city: CityQuery = "南京", query: Area = "",
                      date: TravelDate | None = None) -> Results:
    return await travel.attractions(city, query, date, mode=request.app.state.sessions.settings.data_mode,
                                    open_tools=map_tools(request))


async def sandbox_store(request: Request) -> BookingStore:
    settings = request.app.state.sessions.settings
    store = getattr(request.app.state, "travel_sandbox", None)
    if store is None:
        store = BookingStore(settings.db_path)
        request.app.state.travel_sandbox = store
    return store


Sandbox = Annotated[BookingStore, Depends(sandbox_store)]


@router.get("/sandbox/catalog")
def catalog() -> Catalog:
    return Catalog(products=list(PRODUCTS.values()))


@router.post("/sandbox/bookings", status_code=201)
def create_booking(body: BookingRequest, store: Sandbox) -> Booking:
    try:
        return store.create(body)
    except KeyError:
        raise error(404, "SANDBOX_PRODUCT_NOT_FOUND", "找不到该沙箱商品。") from None
    except SandboxConflict as conflict:
        raise error(409, conflict.code, str(conflict)) from None


@router.get("/sandbox/bookings/{booking_id}")
def get_booking(booking_id: str, store: Sandbox) -> Booking:
    try:
        return store.get(booking_id)
    except KeyError:
        raise error(404, "SANDBOX_BOOKING_NOT_FOUND", "找不到该沙箱订单。") from None


def transition(store: BookingStore, booking_id: str, action: BookingAction, total: int | None = None) -> Booking:
    try:
        return store.update(booking_id, action, total)
    except KeyError:
        raise error(404, "SANDBOX_BOOKING_NOT_FOUND", "找不到该沙箱订单。") from None
    except SandboxConflict as conflict:
        raise error(409, conflict.code, str(conflict)) from None


@router.post("/sandbox/bookings/{booking_id}/confirm")
def confirm_booking(booking_id: str, body: AmountConfirmation, store: Sandbox) -> Booking:
    return transition(store, booking_id, "confirm", body.confirmed_total_fen)


@router.post("/sandbox/bookings/{booking_id}/pay")
def pay_booking(booking_id: str, body: AmountConfirmation, store: Sandbox) -> Booking:
    return transition(store, booking_id, "pay", body.confirmed_total_fen)


@router.post("/sandbox/bookings/{booking_id}/cancel")
def cancel_booking(booking_id: str, store: Sandbox) -> Booking:
    return transition(store, booking_id, "cancel")
