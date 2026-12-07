"""Persist weather watches and compare provider forecasts with itinerary dates."""

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from time import time
from typing import Literal

import aiosqlite
import httpx2
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

LOCAL_TZ = timezone(timedelta(hours=8))
CODES = {"南京": "320100", "苏州": "320500"}
WEATHER_URL = "https://restapi.amap.com/v3/weather/weatherInfo"
router = APIRouter(prefix="/api/trips", tags=["weather"])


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


async def amap_forecast(city: str, key: str, direct: bool):
    code = CODES.get(city.removesuffix("市"))
    if code is None:
        raise ValueError("Unknown city")
    async with httpx2.AsyncClient(trust_env=not direct, follow_redirects=False, timeout=12) as client:
        result = await client.get(WEATHER_URL, params={"key": key, "city": code, "extensions": "all"})
        result.raise_for_status()
        data = result.json()
    if not isinstance(data, dict) or data.get("status") != "1" or not data.get("forecasts"):
        raise ValueError("No forecast returned")
    forecasts = data["forecasts"]
    if not isinstance(forecasts, list) or not isinstance(forecasts[0], dict):
        raise ValueError("Malformed forecast")
    forecast = forecasts[0]
    casts = forecast.get("casts")
    if not isinstance(casts, list):
        raise ValueError("Malformed forecast days")
    rows = {}
    for row in casts:
        if not isinstance(row, dict) or not isinstance(row.get("date"), str):
            raise ValueError("Malformed forecast day")
        condition, night = row.get("dayweather"), row.get("nightweather")
        if any(item is not None and not isinstance(item, str) for item in (condition, night)):
            raise ValueError("Malformed weather condition")
        rows[row["date"]] = (condition, night)
    published = forecast.get("reporttime")
    return published if isinstance(published, str) else None, rows


class WeatherMonitor:
    def __init__(self, connection: aiosqlite.Connection, sessions, settings):
        self.connection = connection
        self.sessions = sessions
        self.settings = settings
        self.lock = asyncio.Lock()

    async def setup(self):
        await self.connection.execute("PRAGMA busy_timeout=5000")
        await self.connection.execute("""
            CREATE TABLE IF NOT EXISTS tripflow_weather (
                thread_id TEXT PRIMARY KEY, enabled INTEGER NOT NULL,
                due REAL NOT NULL, snapshot TEXT NOT NULL
            )
        """)
        await self.connection.commit()

    async def read(self, thread_id: str) -> WeatherWatch:
        async with self.connection.execute("SELECT snapshot FROM tripflow_weather WHERE thread_id=?", (thread_id,)) as cursor:
            row = await cursor.fetchone()
        return WeatherWatch.model_validate_json(row[0]) if row else WeatherWatch(data_mode=self.settings.data_mode)

    async def _save(self, thread_id, state):
        await self.connection.execute("""
            INSERT INTO tripflow_weather(thread_id,enabled,due,snapshot) VALUES (?,?,?,?)
            ON CONFLICT(thread_id) DO UPDATE SET enabled=excluded.enabled,
                due=excluded.due,snapshot=excluded.snapshot
        """, (thread_id, state.enabled, time() + self.settings.weather_interval, state.model_dump_json()))
        await self.connection.commit()
        return state

    async def _fetch(self, snapshot, enabled):
        checked = datetime.now(LOCAL_TZ).isoformat(timespec="seconds")
        trip = snapshot.trip
        if snapshot.data_mode != self.settings.data_mode:
            return WeatherWatch(enabled=enabled, data_mode=snapshot.data_mode, status="upstream_unavailable",
                                checked_at=checked, message="请在原数据模式下检查此行程。")
        if snapshot.data_mode == "fixture":
            published = None
            table = {str(day.date): (("小雨", "阴") if day.day_index == 2 else ("多云", "晴"))
                     for day in trip.days}
        else:
            try:
                published, table = await amap_forecast(trip.intent.destination, self.settings.amap_key, self.settings.direct)
            except (httpx2.HTTPError, ValueError, KeyError, TypeError):
                return WeatherWatch(enabled=enabled, data_mode=snapshot.data_mode, status="upstream_unavailable",
                                    checked_at=checked, message="高德天气暂不可用，保留上一份行程。")
        days = []
        for day in trip.days:
            condition, night = table.get(str(day.date), (None, None))
            days.append(WeatherDay(date=str(day.date), day_index=day.day_index, condition=condition,
                                   night_condition=night,
                                   needs_attention=any(mark in (condition or "") for mark in ("雨", "雷", "雪", "冰雹", "台风"))))
        ready = any(day.condition is not None for day in days)
        message = ("固定样例用于演示天气提醒。" if snapshot.data_mode == "fixture" else
                   "依据高德预报提醒。没有预报的日期暂不判断。")
        if not ready:
            message = "本次预报未覆盖行程日期。"
        return WeatherWatch(enabled=enabled, data_mode=snapshot.data_mode, checked_at=checked,
                            published_at=published, days=days, status="ready" if ready else "outside_forecast",
                            message=message)

    async def check(self, snapshot, enabled: bool | None = None, *, only_if_enabled: bool = False):
        async with self.lock:
            previous = await self.read(snapshot.thread_id)
            if only_if_enabled and not previous.enabled:
                return previous
            watch = previous.enabled if enabled is None else enabled
            if watch is False and enabled is False:
                return await self._save(snapshot.thread_id, previous.model_copy(update={"enabled": False}))
            updated = await self._fetch(snapshot, watch)
            if updated.status == "upstream_unavailable" and previous.days:
                updated = updated.model_copy(update={
                    "days": previous.days, "published_at": previous.published_at,
                    "message": updated.message + " 下方仍显示前一次预报。",
                })
            return await self._save(snapshot.thread_id, updated)

    async def due(self):
        async with self.connection.execute(
            "SELECT thread_id FROM tripflow_weather WHERE enabled=1 AND due<=? ORDER BY due LIMIT 20", (time(),)
        ) as cursor:
            return [row[0] for row in await cursor.fetchall()]

    async def run(self):
        while True:
            try:
                due = await self.due()
            except aiosqlite.Error as error:
                logging.getLogger(__name__).warning("Weather schedule unavailable: %s", type(error).__name__)
                due = []
            for thread_id in due:
                try:
                    snapshot = await self.sessions.get(thread_id)
                    if snapshot.trip is not None:
                        expired = (snapshot.data_mode == "live" and
                                   max(day.date for day in snapshot.trip.days) < datetime.now(LOCAL_TZ).date())
                        await self.check(snapshot, False if expired else None, only_if_enabled=True)
                except Exception as error:
                    logging.getLogger(__name__).warning("Weather check unavailable: %s", type(error).__name__)
            await asyncio.sleep(min(self.settings.weather_interval, 30))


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
