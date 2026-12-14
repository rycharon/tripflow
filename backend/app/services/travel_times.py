"""Build and reuse directed travel edges for the same city and mode.

构建并缓存同城、同交通方式的有向通勤矩阵（存于会话状态的 travel_cache 中），
避免规划与重排阶段重复请求高德路线接口。
"""

import asyncio
from dataclasses import asdict
from typing import Any

from backend.app.integrations.amap import Coordinate, MapToolError, MapTools, TransportMode, TravelTime

TravelCache = dict[str, dict[str, Any] | None]


def edge_key(
    origin: Coordinate, destination: Coordinate, *, mode: TransportMode = "driving", city: str = "南京",
) -> str:
    coordinates = f"{origin.to_amap()}>{destination.to_amap()}"
    city = city.removesuffix("市")
    # Retain the key already stored in Nanjing driving checkpoints.
    if (mode, city) == ("driving", "南京"):
        return coordinates
    return f"{city}:{mode}:{coordinates}"


def cached_matrix(
    points: dict[str, Coordinate], cache: TravelCache, *, mode: TransportMode = "driving", city: str = "南京",
):
    """仅从已有缓存组装当前点集的有向通勤矩阵（不触发外部查询，用于重审与快速校验）。"""
    matrix = {}
    for origin_id, origin in points.items():
        for dest_id, dest in points.items():
            if origin_id != dest_id and (edge := cache.get(edge_key(origin, dest, mode=mode, city=city))) is not None:
                matrix[origin_id, dest_id] = TravelTime(**edge)
    return matrix


def unavailable_edges(
    points: dict[str, Coordinate], cache: TravelCache, *, mode: TransportMode = "driving", city: str = "南京",
) -> set[tuple[str, str]]:
    """返回已在缓存中确认无可用路线（值为 None）的有向边。"""
    missing: set[tuple[str, str]] = set()
    for origin_id, origin in points.items():
        for dest_id, dest in points.items():
            if origin_id != dest_id:
                key = edge_key(origin, dest, mode=mode, city=city)
                if key in cache and cache[key] is None:
                    missing.add((origin_id, dest_id))
    return missing


async def driving_matrix(tools: MapTools, points: dict[str, Coordinate], cache: TravelCache):
    return await travel_matrix(tools, points, cache)


async def travel_matrix(
    tools: MapTools, points: dict[str, Coordinate], cache: TravelCache, *,
    mode: TransportMode = "driving", city: str = "南京",
):
    """补齐点集中缺失的有向耗时边：驾车按目的地批量查询，步行/公交按路段查询并做限流退避。"""
    requests = 0
    route_options = {} if (mode, city) == ("driving", "南京") else {"mode": mode, "city": city}
    for dest_id, dest in points.items():
        missing = {
            origin_id: origin for origin_id, origin in points.items()
            if origin_id != dest_id and edge_key(origin, dest, mode=mode, city=city) not in cache
        }
        if not missing:
            continue
        for origin_id, origin in list(missing.items()):
            if origin.to_amap() == dest.to_amap():
                cache[edge_key(origin, dest, mode=mode, city=city)] = asdict(TravelTime(0, 0, tools.source))
                del missing[origin_id]
        if not missing:
            continue
        batches = (missing,) if mode == "driving" else ({pid: point} for pid, point in missing.items())
        for origins in batches:
            if requests and tools.source == "amap":
                await asyncio.sleep(0.4)
            for attempt in range(2):
                requests += 1
                try:
                    legs = await tools.get_travel_times(origins, dest, **route_options)
                except MapToolError as error:
                    if error.code == "rate_limited" and attempt == 0:
                        await asyncio.sleep(1.0)
                        continue
                    if mode == "driving" or error.code != "route_unavailable":
                        raise
                    # Reuse a confirmed absence during this trip without assigning a duration.
                    origin, = origins.values()
                    cache[edge_key(origin, dest, mode=mode, city=city)] = None
                else:
                    cache.update({
                        edge_key(origins[origin_id], dest, mode=mode, city=city): asdict(leg)
                        for origin_id, leg in legs.items()
                    })
                break
    return cached_matrix(points, cache, mode=mode, city=city), requests
