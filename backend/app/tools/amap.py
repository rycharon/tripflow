"""Normalize the Amap MCP responses used by planning and replanning."""

import asyncio
import json
from collections.abc import Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlencode


class MapToolError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Coordinate:
    lng: float
    lat: float

    def __post_init__(self):
        if not (-180 <= self.lng <= 180 and -90 <= self.lat <= 90):
            raise ValueError("Coordinate is out of range")

    @classmethod
    def from_amap(cls, value: str) -> "Coordinate":
        lng, lat = value.split(",")
        return cls(float(lng), float(lat))

    def to_amap(self) -> str:
        return f"{self.lng:.6f},{self.lat:.6f}"


@dataclass(frozen=True)
class PoiHit:
    poi_id: str
    name: str
    address: str
    source: str


@dataclass(frozen=True)
class PoiDetails:
    poi_id: str
    name: str
    address: str
    city: str
    coordinate: Coordinate
    opening_hours_text: str | None
    source: str


@dataclass(frozen=True)
class TravelTime:
    distance_m: int
    duration_s: int
    source: str


ToolCall = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]
TransportMode = Literal["driving", "walking", "transit"]


class MapTools:
    """Expose the same tool contract for live Amap calls and fixed responses."""

    def __init__(self, call_tool: ToolCall, source: str):
        self._call_tool = call_tool
        self.source = source

    async def lookup_poi(self, keywords: str, city: str = "南京") -> list[PoiHit]:
        data = await self._call_tool(
            "maps_text_search", {"keywords": keywords, "city": city, "citylimit": True}
        )
        return self._read_hits(data)

    async def search_nearby(
        self, center: Coordinate, keywords: str, radius_m: int = 3000, *, city: str = "南京"
    ) -> list[PoiHit]:
        data = await self._call_tool(
            "maps_around_search",
            {"location": center.to_amap(), "keywords": keywords, "radius": str(radius_m)},
        )
        return self._read_hits(data, city=city)

    def _read_hits(self, data: dict[str, Any], *, city: str | None = None) -> list[PoiHit]:
        return [
            PoiHit(item["id"], item["name"], (item.get("address") or ""), self.source)
            for item in data.get("pois", [])
            if item.get("id") and item.get("name")
            and (city is None or not (name := item.get("city") or item.get("cityname"))
                 or str(name).removesuffix("市") == city.removesuffix("市"))
        ]

    async def get_poi_details(self, poi_id: str) -> PoiDetails:
        data = await self._call_tool("maps_search_detail", {"id": poi_id})
        try:
            if data["id"] != poi_id or not data["name"] or not data["city"]:
                raise ValueError("Missing or mismatched POI identity")
            point = Coordinate.from_amap(data["location"])
        except (AttributeError, KeyError, TypeError, ValueError):
            raise MapToolError("invalid_response", "POI detail has no valid identity or coordinates") from None
        return PoiDetails(
            poi_id,
            data["name"],
            data.get("address") or "",
            data["city"],
            point,
            data.get("opentime2") or data.get("open_time") or None,
            self.source,
        )

    async def get_travel_times(
        self, origins: Mapping[str, Coordinate], destination: Coordinate, *,
        mode: TransportMode = "driving", city: str = "南京",
    ) -> dict[str, TravelTime]:
        """Return directed durations keyed by the caller's origin IDs."""
        if not origins:
            return {}
        if mode != "driving":
            return {
                origin_id: await self._get_point_route(origin, destination, mode, city)
                for origin_id, origin in origins.items()
            }
        origin_ids = list(origins)
        data = await self._call_tool(
            "maps_distance",
            {
                "origins": "|".join(origins[origin_id].to_amap() for origin_id in origin_ids),
                "destination": destination.to_amap(),
                "type": "1",
            },
        )
        times = {}
        try:
            for row in data["results"]:
                index = int(row["origin_id"]) - 1
                if not 0 <= index < len(origin_ids) or row["dest_id"] not in ("1", 1):
                    raise ValueError("Invalid matrix indexes")
                origin_id = origin_ids[index]
                if "code" in row or "info" in row:
                    raise MapToolError("route_unavailable", f"No driving route for origin {origin_id}")
                distance, duration = int(row["distance"]), int(row["duration"])
                if min(distance, duration) < 0 or origin_id in times:
                    raise ValueError("Invalid metric or duplicate origin")
                times[origin_id] = TravelTime(distance, duration, self.source)
        except (KeyError, TypeError, ValueError):
            raise MapToolError("invalid_response", "Malformed Amap distance results") from None
        if times.keys() != origins.keys():
            missing = ", ".join(origin_id for origin_id in origin_ids if origin_id not in times)
            raise MapToolError("route_unavailable", f"Missing driving routes for origins: {missing}")
        return times

    async def _get_point_route(
        self, origin: Coordinate, destination: Coordinate, mode: TransportMode, city: str,
    ) -> TravelTime:
        arguments = {"origin": origin.to_amap(), "destination": destination.to_amap()}
        if mode == "transit":
            tool = "maps_direction_transit_integrated"
            field = "transits"
            arguments.update(city=city, cityd=city)
        elif mode == "walking":
            tool = "maps_direction_walking"
            field = "paths"
        else:
            raise ValueError(f"Unsupported point-to-point transport mode: {mode}")
        data = await self._call_tool(tool, arguments)
        try:
            route = data.get("route", data)
            options = route[field]
            if not isinstance(options, list):
                raise ValueError("Expected a list of routes")
            if not options:
                raise MapToolError("route_unavailable", f"No {mode} route returned for this leg")
            option = options[0]
            distance = int(option.get("distance", route.get("distance")))
            duration = int(option["duration"])
            if min(distance, duration) < 0:
                raise ValueError("Route metrics must be nonnegative")
        except (AttributeError, KeyError, TypeError, ValueError):
            raise MapToolError("invalid_response", f"Malformed Amap {mode} route results") from None
        return TravelTime(distance, duration, self.source)


def decode_tool_result(name: str, response: dict[str, Any]) -> dict[str, Any]:
    if response.get("isError"):
        if any(
            "QPS_HAS_EXCEEDED_THE_LIMIT" in str(item.get("text", ""))
            for item in response.get("content", [])
        ):
            raise MapToolError("rate_limited", f"{name} reached the Amap request-rate limit")
        raise MapToolError("tool_error", f"{name} returned a tool error")
    structured = response.get("structuredContent")
    if isinstance(structured, dict):
        return structured
    for item in response.get("content", []):
        if item.get("type") == "text":
            try:
                data = json.loads(item["text"])
            except (KeyError, TypeError, ValueError):
                continue
            if isinstance(data, dict):
                return data
    raise MapToolError("invalid_response", f"{name} returned no JSON object")


@asynccontextmanager
async def connect_amap(key: str, *, direct: bool = False):
    """Open an MCP session. The endpoint is fixed and redirects stay disabled."""
    import httpx2
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    url = "https://mcp.amap.com/mcp?" + urlencode({"key": key})
    async with httpx2.AsyncClient(trust_env=not direct, follow_redirects=False) as client:
        async with streamable_http_client(url, http_client=client) as (reader, writer):
            async with ClientSession(reader, writer) as session:
                await session.initialize()
                yield session


def amap_tools(session) -> MapTools:
    async def call_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        try:
            async with asyncio.timeout(10):
                result = await session.call_tool(name, arguments)
        except Exception as error:
            raise MapToolError("upstream_unavailable", f"{name}: {type(error).__name__}") from None
        return decode_tool_result(name, result.model_dump(by_alias=True))

    return MapTools(call_tool, source="amap")
