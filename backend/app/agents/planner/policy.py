"""Live structured extraction of user-requested itinerary changes.

真实模型解析下雨、闭馆、延误和跨日移动的明确变更。
"""

from typing import Protocol

from backend.app.agents.planner.intent import ChatJsonClient
from backend.app.schemas.trips import TripDraft
from backend.app.schemas.workflow import ChangePatch
from backend.app.context.builder import ContextBuilder
from backend.app.memory.preferences import ChangeExtraction, PREFERENCE_INSTRUCTION


PARSE_PROMPT = """提取用户这轮旅行变更的明确内容，只输出 JSON 对象。已有变更用于理解补充内容。
type 为 rain（下雨）、closure（闭馆）、delay（出发延误）或 move（明确要求移动行程中的景点至其他日期）。
affected_day 是从 1 开始的原日期序号；move 还需 destination_day 表示目标日期序号。
target_poi 是明确闭馆或要移动的景点名称或 POI ID。只要用户提到了具体景点名称（如“把南京博物院从第2天移到第1天”或“第2天南京博物院闭馆”），target_poi 必须填入该景点名称（如“南京博物院”），不得省略。move 必须由用户明确要求，不能自行推测。
delay 的 start_at 为明确提供的最早出发时间 HH:mm；如果只给出延误时长，填写正整数 delay_minutes。
出发时间和返程时间是不同字段。未提供出发时刻和延误时长时省略这两个字段。
return_by 为精确的 HH:mm。用户说早点回但没有时刻时设置 unresolved_return=true；
拿到精确时间时同时设置 unresolved_return=false。indoor_only 仅用于整天只逛室内。
replacement_indoor_only 用于只要求替代景点在室内。明确要求户外可行可用 false。
confirmed_openings 可记录用户核实的场馆开放窗口，每项有 poi_name、date、opens、closes，可选 last_entry。confirmed_indoor_pois 可记下用户确认为室内的景点名称数组。
日期必须有年份，格式 YYYY-MM-DD，对照已有行程匹配其所属的第几天。日期在行程外时设置 affected_day=0。当日、这里、那个等指代不明确时省略相应字段，程序会追问。
只输出这一轮提供的变化。不要自行推测闭馆景点、日期或返程时间。"""

class ReplanModel(Protocol):
    async def parse(self, message: str, current: dict, day_summary: list[dict], *, conversation=None) -> ChangePatch: ...


class ChatReplanner:
    def __init__(self, client: ChatJsonClient, settings=None):
        self.client = client
        self.context_builder = ContextBuilder.from_settings(settings)

    async def parse(self, message: str, current: dict, day_summary: list[dict], *, conversation=None) -> ChangePatch:
        package = await self.context_builder.prepare(client=self.client, role="change_parser",
            instruction=PARSE_PROMPT + PREFERENCE_INSTRUCTION + "\n本次明确修改的兴趣、节奏、交通、住宿偏好放入 trip_requirements 对象；只提取当前旅行的明确变化。",
            conversation=conversation, task_payload={"user_message": message, "current_change": current, "days": day_summary})
        return await self.client.request(package.messages[0]["content"], package.layers, ChangeExtraction)
