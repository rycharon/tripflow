"""Run the Phase 0 Amap or offline fixture checks from the repository root."""

import argparse
import asyncio
import json
import logging
import os
from dataclasses import asdict
from pathlib import Path
from time import perf_counter

from backend.app.tools.amap import MapToolError, MapTools, amap_tools, connect_amap
from backend.app.tools.fixture import CASES, fixture_tools

LIVE_ANCHOR = "南京新街口中央商城轻居酒店"
FIXTURE_ANCHOR = "新街口演示酒店"
ATTRACTIONS = ("南京博物院", "六朝博物馆", "江宁织造博物馆")
REQUIRED_TOOLS = {
    "maps_text_search", "maps_search_detail", "maps_around_search", "maps_distance"
}


async def measure(tools: MapTools, anchor_name: str, expected_route_error: bool):
    points = {}
    details_with_opening_hours = 0
    for name in (anchor_name, *ATTRACTIONS):
        hits = await tools.lookup_poi(name)
        hit = next((item for item in hits if item.name == name), None)
        if hit is None:
            raise MapToolError("poi_not_found", f"No exact POI match for {name}")
        detail = await tools.get_poi_details(hit.poi_id)
        if detail.city != "南京市":
            raise MapToolError("wrong_city", f"{detail.name} is outside the target city")
        points[name] = detail
        if detail.opening_hours_text is not None:
            details_with_opening_hours += 1

    center = points[ATTRACTIONS[0]].coordinate
    nearby = await tools.search_nearby(center, "博物馆")
    result = {
        "source": tools.source,
        "transport_mode": "driving",
        "details_with_opening_hours": details_with_opening_hours,
        "pois": {name: asdict(detail) for name, detail in points.items()},
        "nearby_sample": [asdict(hit) for hit in nearby[:3]],
    }
    started = perf_counter()
    columns = {}
    try:
        for name, dest in points.items():
            if columns and tools.source == "amap":
                # Amap rejected the fourth back-to-back column in a live check.
                await asyncio.sleep(0.4)
            origins = {value.poi_id: value.coordinate for label, value in points.items() if label != name}
            legs = await tools.get_travel_times(origins, dest.coordinate)
            columns[dest.poi_id] = {poi_id: asdict(leg) for poi_id, leg in legs.items()}
    except MapToolError as exc:
        if not expected_route_error or exc.code != "upstream_unavailable":
            raise
        result["route_error"] = exc.code
        return result
    if expected_route_error:
        raise AssertionError("The fixture did not return the expected route failure")
    result["matrix"] = {
        "request_count": len(columns),
        "leg_count": sum(len(column) for column in columns.values()),
        "elapsed_ms": round((perf_counter() - started) * 1000),
        "columns_by_destination": columns,
    }
    return result


async def run(args):
    if args.mode == "fixture":
        data = await measure(
            fixture_tools(args.case), FIXTURE_ANCHOR, args.case == "upstream_error"
        )
        data["case"] = args.case
        return data

    from dotenv import dotenv_values

    dotenv_config = dotenv_values(args.env_file) if args.env_file.is_file() else {}
    key = os.getenv("AMAP_API_KEY") or dotenv_config.get("AMAP_API_KEY")
    if not key:
        raise MapToolError("missing_key", "Configure AMAP_API_KEY or provide an env file")
    async with asyncio.timeout(45):
        async with connect_amap(key, direct=args.direct) as session:
            names = sorted(tool.name for tool in (await session.list_tools()).tools)
            if not REQUIRED_TOOLS.issubset(names):
                raise MapToolError("missing_tools", "Required Amap tools are unavailable")
            result = await measure(amap_tools(session), LIVE_ANCHOR, False)
            result["tools"] = names
            return result


def leaf_errors(exc: BaseException) -> list[BaseException]:
    if isinstance(exc, BaseExceptionGroup):
        return [item for inner in exc.exceptions for item in leaf_errors(inner)]
    return [exc]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("live", "fixture"), default="fixture")
    parser.add_argument("--case", choices=CASES, default="normal")
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    parser.add_argument("--direct", action="store_true", help="Connect without environment proxies")
    args = parser.parse_args()

    # Transport logs can include the query string containing the Web Service Key.
    logging.disable(logging.CRITICAL)
    try:
        result = asyncio.run(run(args))
    except Exception as exc:
        errors = leaf_errors(exc)
        if len(errors) == 1 and isinstance(errors[0], MapToolError):
            error = errors[0]
            payload = {"error": error.code, "message": str(error)}
        else:
            payload = {
                "error": "probe_failed",
                "exception_types": [type(error).__name__ for error in errors],
            }
        print(json.dumps(payload, ensure_ascii=False))
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
