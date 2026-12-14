"""Tasks and evidence exchanged by the planner and its specialists.

定义主 Agent（规划师）与专职子 Agent（景点调查、住宿推荐）之间的任务下发、
候选证据回传以及用户住宿选择提交的数据契约。
"""

from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class Evidence(BaseModel):
    """单条资料来源凭证（来源 URL/标识、核对日期与核验字段列表）。"""

    source: str
    checked_on: date | None = None
    fields: list[str] = Field(default_factory=list)


class SpecialistTask(BaseModel):
    """主 Agent 派发给专职 Agent 的单次调查任务边界与步数预算。"""

    model_config = ConfigDict(extra="forbid")
    task_id: str
    parent_task_id: str
    role: Literal["attractions", "lodging"]
    city: Literal["南京", "苏州"]
    dates: list[date]
    requirements: list[str] = Field(default_factory=list)
    preferred_area: str | None = None
    step_limit: int = Field(default=5, ge=1)


class CandidateEvidence(BaseModel):
    """专职 Agent 调研后返回的结构化候选（含坐标、证据与待核实缺项）。"""

    poi_id: str
    name: str
    lng: float = Field(ge=-180, le=180)
    lat: float = Field(ge=-90, le=90)
    address: str = ""
    exposure: Literal["indoor", "mixed", "outdoor", "unknown"] = "unknown"
    opening: dict | None = None
    visit_duration_min: int = Field(default=60, gt=0)
    reason: str
    evidence: list[Evidence] = Field(default_factory=list)
    missing_fields: list[str] = Field(default_factory=list)


class ResearchStep(BaseModel):
    """子 Agent 内部单步决策或工具调用的追踪记录。"""

    action: str
    summary: str
    tool_name: str | None = None
    duration_ms: int = 0
    status: str = "ok"


class SpecialistResult(BaseModel):
    """专职 Agent 结束子图后交回主图的完整结果与内部检索缓存。"""

    task_id: str
    role: Literal["attractions", "lodging"] | None = None
    purpose: str = ""
    status: Literal["completed", "needs_clarification", "no_results", "upstream_unavailable"]
    candidates: list[CandidateEvidence] = Field(default_factory=list)
    issues: list[str] = Field(default_factory=list)
    searches: dict = Field(default_factory=dict)
    details: dict = Field(default_factory=dict)
    trace: list[ResearchStep] = Field(default_factory=list)
    steps_used: int = 0


class LodgingSelection(BaseModel):
    """用户在前端选中推荐住宿后通过 resume 提交的选择动作载荷。"""

    model_config = ConfigDict(extra="forbid")
    action: Literal["select"]
    candidate_id: str = Field(min_length=1)
