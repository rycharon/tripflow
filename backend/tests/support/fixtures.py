"""Test-only recorded Amap payloads. Production never imports this module.

离线演示与回归测试使用的地图工具实现：从 MySQL 读取城市景点与固定样例，
按与高德 MCP 完全一致的响应结构返回搜索、详情和有向路网耗时（支持 normal/missing_hours/upstream_error 三种场景）。
"""

from math import cos, hypot, radians
from copy import deepcopy
import json
from pathlib import Path
from typing import Any

from backend.app.core.config import Settings
from backend.app.integrations.amap import Coordinate, MapToolError, MapTools, TransportMode
from backend.app.schemas.trips import SUPPORTED_CITIES, City, normalize_city
DATA = json.loads((Path(__file__).parents[1] / "data" / "travel_catalog.json").read_text(encoding="utf-8"))

CASES = ("normal", "missing_hours", "upstream_error")
# Nominal street distance, speed in meters/second and overhead in seconds for offline examples.
ROUTE_ESTIMATES = {"driving": (1.30, 6.9, 180), "walking": (1.16, 1.25, 0), "transit": (1.42, 6.0, 480)}


def load_city_catalog(city: City, settings: Settings | None = None) -> dict[str, Any]:
    return deepcopy(DATA["catalogs"][city])


def load_city_fixture(city: City, settings: Settings | None = None) -> dict[str, Any]:
    return deepcopy(DATA["scenarios"][city])


def _estimated_edge(origin: Coordinate, dest: Coordinate, mode: TransportMode) -> dict[str, int]:
    """当某交通方式没有预存精确路网边时，基于直线距离与绕行系数/均速做确定性估算。"""
    if origin == dest:
        return {"distance_m": 0, "duration_s": 0}
    latitude = radians((origin.lat + dest.lat) / 2)
    straight_m = 111_195 * hypot((origin.lng - dest.lng) * cos(latitude), origin.lat - dest.lat)
    distance_factor, speed, overhead = ROUTE_ESTIMATES[mode]
    distance_m = round(straight_m * distance_factor)
    return {"distance_m": distance_m, "duration_s": round(distance_m / speed) + overhead}


def fixture_tools(case: str = "normal", settings: Settings | None = None) -> MapTools:
    """构造从 MySQL 加载固定样例的 MapTools 实例，无需高德 Key 即可跑通完整链路。"""
    if case not in CASES:
        raise ValueError(f"Unknown fixture case: {case}")
    samples = {city: load_city_fixture(city) for city in SUPPORTED_CITIES}
    places = {}
    city_places = {}
    locations = {}
    for city, sample in samples.items():
        catalog = {poi["poi_id"]: poi for poi in load_city_catalog(city)["pois"]}
        selected = [catalog[poi_id] for poi_id in sample["candidate_ids"]] + [sample["lodging"]]
        city_places[city] = selected
        for place in selected:
            poi_id = place["poi_id"]
            places[poi_id] = (city, place)
            locations[Coordinate(**place["coordinate"]).to_amap()] = (city, poi_id)

    def hit(place, city):
        return {"id": place["poi_id"], "name": place["name"], "address": place["address"], "city": f"{city}市"}

    def route_edge(origin: str, dest: str, mode: TransportMode, city: City | None = None):
        if case == "upstream_error":
            raise MapToolError("upstream_unavailable", "Simulated route service timeout")
        left, right = locations.get(origin), locations.get(dest)
        if left is None or right is None or left[0] != right[0] or (city is not None and left[0] != city):
            raise MapToolError("route_unavailable", "Fixture has no route between these endpoints")
        if mode == "driving":
            stored = samples[left[0]].get("driving_edges", {}).get(left[1], {}).get(right[1])
            if stored is not None:
                return stored
        return _estimated_edge(Coordinate.from_amap(origin), Coordinate.from_amap(dest), mode)

    async def call_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if name == "maps_text_search":
            keyword = arguments["keywords"]
            city = normalize_city(arguments["city"])
            return {"pois": [
                hit(p, city)
                for p in city_places.get(city, [])
                if keyword in p["name"] or keyword in p.get("aliases", [])
            ]}
        if name == "maps_around_search":
            center = locations.get(arguments["location"])
            if center is None:
                return {"pois": []}
            city, poi_id = center
            return {"pois": [hit(places[pid][1], city) for pid in samples[city]["nearby"].get(poi_id, [])]}
        if name == "maps_search_detail":
            match = places.get(arguments["id"])
            if not match:
                raise MapToolError("tool_error", "Fixture POI ID is unknown")
            city, place = match
            window = place.get("opening", {}).get("windows", [])
            hours = f'{window[0]["opens"]}-{window[0]["closes"]}' if window else ""
            if case == "missing_hours" and place["poi_id"] == samples[city]["must_visit_poi_id"]:
                hours = ""
            return {
                **hit(place, city),
                "location": Coordinate(**place["coordinate"]).to_amap(),
                "opentime2": hours,
            }
        if name == "maps_distance":
            result = []
            for index, origin in enumerate(arguments["origins"].split("|"), start=1):
                edge = route_edge(origin, arguments["destination"], "driving")
                result.append({
                    "origin_id": str(index),
                    "dest_id": "1",
                    "distance": str(edge["distance_m"]),
                    "duration": str(edge["duration_s"]),
                })
            return {"results": result}
        if name in ("maps_direction_walking", "maps_direction_transit_integrated"):
            mode = "walking" if name == "maps_direction_walking" else "transit"
            city = normalize_city(arguments["city"]) if mode == "transit" else None
            if mode == "transit" and (city is None or city != normalize_city(arguments["cityd"])):
                raise MapToolError("route_unavailable", "Fixture transit requires one supported city")
            edge = route_edge(arguments["origin"], arguments["destination"], mode, city)
            if mode == "walking":
                return {"route": {"paths": [{"distance": edge["distance_m"], "duration": edge["duration_s"]}]}}
            return {"distance": str(edge["distance_m"]), "transits": [{"duration": str(edge["duration_s"])}]}
        raise MapToolError("tool_error", f"Unsupported fixture tool: {name}")

    return MapTools(call_tool, "fixture")
