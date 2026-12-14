"""Live structured intent extraction.

初次规划需求提取器：把自然语言需求解析为增量 `TripDraft` 补丁，
通过共享的真实模型客户端提取需求。
"""

from typing import Protocol

from backend.app.integrations.llm import ChatJsonClient, IntentExtractionError
from backend.app.schemas.trips import TripDraft
from backend.app.context.builder import ContextBuilder
from backend.app.memory.preferences import IntentExtraction, PREFERENCE_INSTRUCTION


class IntentExtractor(Protocol):
    async def extract(self, message: str, current: TripDraft, *, conversation=None) -> TripDraft: ...


SYSTEM_PROMPT = """从用户消息中提取城市短途旅游规划的需求变更。只返回一个 JSON 对象。
JSON 字段如下，省略未提供或无法确认的字段：
destination：目的地城市，如南京、苏州。start_date：包含年份的 YYYY-MM-DD。days：天数。
lodging：住宿地点完整名称。lodging_address：用户提供的住宿地址。
lodging_preference：用户提出的住宿类型、商圈或每晚预算等偏好。
用户尚未订酒店、希望推荐酒店时，省略lodging字段或将其设为null，禁止输出空字符串。
经济型酒店、交通方便等泛化偏好放在lodging_preference。
transport_mode：用户明确要求的市内出行方式，驾车或打车为 driving，步行为 walking，公交或地铁为 transit。未指定时省略。
must_visit_names：明确说必去的景点名称数组。preferences：兴趣标签数组。
pace：relaxed（轻松）、moderate（适中）或 intensive（紧凑）。
budget_limit：预算上限元数。budget_scope：明确仅限市内门票、通勤和餐饮时为 local，
明确覆盖整趟费用时为 trip，口径不清楚就省略。
expenses：费用明细数组，每项有 category、amount、estimated。
category 仅可为 tickets、local_transport、meals、lodging、intercity。
confirmed_openings：用户明确提供的景点营业时间数组，每项有 poi_name、date、
opens、closes，可选 last_entry。时间用 HH:mm。
不要编造年份、酒店地址、预算、营业时间或实际消费。定好年份后可按起始和结束日期计算天数。
现有草案用来理解这次补充的指代。只返回本次的变化；若修改列表，返回修改后的完整列表。
"""



class ChatIntentExtractor:
    """调用 OpenAI 兼容 JSON 接口，从自然语言提取结构化需求字段。"""

    def __init__(self, client: ChatJsonClient, settings=None):
        self.client = client
        self.context_builder = ContextBuilder.from_settings(settings)

    async def extract(self, message: str, current: TripDraft, *, conversation=None) -> TripDraft:
        package = await self.context_builder.prepare(client=self.client, role="intent",
            instruction=SYSTEM_PROMPT + PREFERENCE_INSTRUCTION, conversation=conversation,
            task_payload={"current_draft": current.model_dump(mode="json", exclude_none=True), "user_message": message})
        return await self.client.request(package.messages[0]["content"], package.layers, IntentExtraction)
