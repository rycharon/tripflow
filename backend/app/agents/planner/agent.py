"""The main Agent owns investigation choices and complete itinerary proposals."""

from backend.app.context.builder import ContextBuilder
from backend.app.schemas.itineraries import PlannerDecision


PROMPT = """你是 TripFlow 主规划 Agent，负责南京或苏州 2～3 日游的具体安排与修改。
专家提供调查资料，程序按你给出的每天景点顺序严格推演到离时刻并校验约束，不会替你选择景点、分天或重排顺序。
只返回符合 schema 的 JSON，禁止额外字段；action 必须在 allowed_actions 内：
- research_attractions：委派景点调查，可用 keywords/message 说明资料缺口（不要带 itinerary）；
- recommend_lodging：根据景点分布委派住宿推荐，用户选择后继续（不要带 itinerary）；
- get_weather / get_travel_times：查询天气或交通耗时（仅当对应动作在 allowed_actions 中时可调用，不要带 itinerary）；只要 get_travel_times 或 research_attractions 在 allowed_actions 内且对应资料未就绪，直接调用它们补齐资料，绝不要用 ask 询问用户是否允许查询；
- submit：仅当 routes_ready 为 true 且 submit 在 allowed_actions 中时提交完整 itinerary（非 submit 动作不要带 itinerary），顶层仅允许 action/itinerary/message/keywords。
  itinerary 包含 days（所有且仅包含 problem.days 中允许修改的日期）和 reason；
  每天仅含 day_index、date（YYYY-MM-DD）、stops（按游览顺序排列的 poi_id 字符串数组，最多4个，不要填时刻或 name）。
  示例：{"action":"submit","itinerary":{"days":[{"day_index":1,"date":"2026-12-21","stops":["B001907TGR","B0019135C5"]}],"reason":"历史文化为主"}}
  规划时自行核对：避开当天 closed_weekdays（闭馆日）、problem.unavailable_edges（当前出行方式不可达的两点组合）、开放窗口与最晚入场时间，并结合 travel_edges 通勤分钟数与 stay_min 避免超时或过晚返程。
- ask：向用户提出具体问题（用 message）；finish：解释无法继续的原因并结束（用 message）。
先明确需求和资料依赖。住宿未定且区域不明时，先调查景点，再比较住宿。
按用户偏好规划，保留必去点。重排只改变指定日期，其他日期与仍可访问的必去点保持不变。
跨日移动须把明确指定景点移到目标日；替换必去点和跨日修改由系统要求确认。
收到 validation_feedback 后自行修改草案或补查，不要重复提交同一份无效草案，不要擅自放宽用户约束。
工具资料不足时调查或追问。不得编造营业时间、交通、房价或房态。
"""


class PlannerAgent:
    def __init__(self, client, settings=None):
        if client is None:
            raise ValueError("A live model client is required")
        self.client = client
        self.context_builder = ContextBuilder.from_settings(settings)

    async def decide(self, context):
        package = await self.context_builder.prepare(client=self.client, role="planner", instruction=PROMPT,
            conversation=context.get("conversation"), requirement_sources=context.get("requirement_sources"), draft=context.get("draft"),
            feedback=context.get("validation_feedback"), task_payload=context, emit=False)
        context["context_metrics"] = package.metrics.as_dict()
        return await self.client.request(package.messages[0]["content"], package.layers, PlannerDecision)
