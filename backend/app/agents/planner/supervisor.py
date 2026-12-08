"""Choose the next business action using only the planner's task context."""

from typing import Literal

from pydantic import BaseModel, ConfigDict


class PlanningDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["investigate_attractions", "recommend_lodging", "schedule", "ask"]
    message: str | None = None


PROMPT = """你是行程规划主 Agent，管理南京或苏州2至3日游。
你可委派景点调查、委派住宿推荐、提交候选试排、追问用户。只返回action与可选message的JSON。
action必须在allowed_actions中。景点专家负责工具调查与来源，住宿专家负责比较位置，
住宿地点由用户选择，排程器负责时间窗与通勤校验。
优先处理用户必去景点与明确偏好，资料不足时委派专家。收到排程反馈后可以重新调查。
已核实资料可以复用，避免重复委派。缺少足以影响决策的信息才ask，并具体说明缺项。
不要编造营业时间、酒店、房价或修改用户明确要求。"""


class PlanningSupervisor:
    def __init__(self, client=None):
        self.client = client

    async def choose(self, context):
        if self.client is not None:
            return await self.client.request(PROMPT, context, PlanningDecision)
        if context.get("feedback"):
            return PlanningDecision(action="ask", message=context["feedback"][0]["message"] + " 请补充可替代景点，或调整日期、必去要求和交通方式。")
        if not context["attractions_ready"]:
            return PlanningDecision(action="investigate_attractions")
        if not context["draft"].get("lodging"):
            return PlanningDecision(action="recommend_lodging")
        return PlanningDecision(action="schedule")
