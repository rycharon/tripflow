"""Frozen inputs and fixture fault profiles for the paired evaluation."""

import json
from collections import Counter
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from backend.app.tools.amap import Coordinate, MapToolError, PoiDetails, PoiHit
from backend.app.tools.fixture import fixture_tools
from backend.app.workflow_state import ChangePatch, Decision


class Expected(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Literal["completed", "awaiting_confirmation", "needs_clarification", "upstream_unavailable", "no_feasible_plan"]
    final_status: Literal["completed", "cancelled"] | None = None
    removed_required: list[str] = Field(default_factory=list)
    issue: str | None = None
    reason_any: list[str] = Field(default_factory=list)


class Case(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    description: str
    message: str
    change: ChangePatch
    follow_up: Literal["approve", "reject"] | None = None
    tool_case: Literal["normal", "timeout", "empty", "unverified"] = "normal"
    expect: Expected
    script: list[Decision]


def load_cases():
    records = json.loads(Path(__file__).with_name("cases.json").read_text(encoding="utf-8"))
    cases = [Case.model_validate(record) for record in records]
    if len({case.id for case in cases}) != len(cases):
        raise ValueError("Duplicate evaluation case ID")
    for case in cases:
        if case.change.affected_day not in (1, 2, 3):
            raise ValueError(f"Bad seeded day for {case.id}")
        if bool(case.follow_up) != bool(case.expect.final_status):
            raise ValueError(f"Follow-up and final status must agree in {case.id}")
    return cases


class EvaluationMaps:
    """Count calls and deterministically replay venue results or failures."""

    def __init__(self, tool_case: str):
        self.source = "fixture"
        self.calls = Counter()
        self._maps = fixture_tools()
        self._case = tool_case

    async def search_nearby(self, center, keywords, radius_m):
        self.calls["search_nearby"] += 1
        if self._case == "timeout":
            raise MapToolError("upstream_unavailable", "固定样例模拟周边搜索超时，缺少替代候选数据。")
        if self._case == "empty":
            return []
        if self._case == "unverified":
            return [PoiHit("eval_venue", "东城体验馆", "评测样例地址", self.source)]
        return await self._maps.search_nearby(center, keywords, radius_m)

    async def get_poi_details(self, poi_id):
        self.calls["get_poi_details"] += 1
        if self._case == "unverified" and poi_id == "eval_venue":
            return PoiDetails(poi_id, "东城体验馆", "评测样例地址", "南京市",
                              Coordinate(118.827, 32.041), None, self.source)
        return await self._maps.get_poi_details(poi_id)

    async def get_travel_times(self, origins, destination):
        self.calls["get_travel_times"] += 1
        return await self._maps.get_travel_times(origins, destination)
