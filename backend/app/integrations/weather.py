"""Retrieve and normalize Amap forecasts without changing itinerary state.

调用高德天气预报 Web API 并做严格字段校验，将逐日白天/夜间天气映射为 `{日期: (白天, 夜间)}` 字典。
"""

import httpx2

CODES = {"南京": "320100", "苏州": "320500"}
WEATHER_URL = "https://restapi.amap.com/v3/weather/weatherInfo"


async def amap_forecast(city: str, key: str, direct: bool):
    """查询指定受支持城市的未来预报，返回 `(发布时间, 日期天气映射)`。"""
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
