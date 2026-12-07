"""Weather watch HTTP endpoints."""

from fastapi import APIRouter, HTTPException, Request

from backend.app.schemas.weather import WatchInput, WeatherWatch

router = APIRouter(prefix="/api/trips", tags=["weather"])


async def _trip(request, thread_id):
    snapshot = await request.app.state.sessions.get(thread_id)
    if snapshot.trip is None:
        raise HTTPException(409, "请先生成行程。")
    return snapshot


@router.get("/{thread_id}/weather", response_model=WeatherWatch)
async def weather_state(thread_id: str, request: Request):
    await _trip(request, thread_id)
    return await request.app.state.weather.read(thread_id)


@router.put("/{thread_id}/weather", response_model=WeatherWatch)
async def set_watch(thread_id: str, options: WatchInput, request: Request):
    snapshot = await _trip(request, thread_id)
    return await request.app.state.weather.check(snapshot, options.enabled)


@router.post("/{thread_id}/weather/check", response_model=WeatherWatch)
async def check_weather(thread_id: str, request: Request):
    snapshot = await _trip(request, thread_id)
    return await request.app.state.weather.check(snapshot)
