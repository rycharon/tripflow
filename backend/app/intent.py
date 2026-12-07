"""Extract only explicitly stated changes to the planning draft."""

import asyncio
import json
from collections import deque
from collections.abc import Iterable
from typing import Protocol, TypeVar
from urllib.parse import urlsplit

import httpx2
from pydantic import BaseModel

from .state import TripDraft


class IntentExtractionError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class IntentExtractor(Protocol):
    async def extract(self, message: str, current: TripDraft) -> TripDraft: ...


class ScriptedExtractor:
    """Predefined model responses used for deterministic offline checks."""

    def __init__(self, patches: Iterable[TripDraft]):
        self._patches = deque(patches)

    async def extract(self, message: str, current: TripDraft) -> TripDraft:
        if not self._patches:
            raise IntentExtractionError("script_exhausted", "没有与本次输入对应的固定提取结果。")
        return self._patches.popleft()


SYSTEM_PROMPT = """从用户消息中提取城市短途旅游规划的需求变更。只返回一个 JSON 对象。
JSON 字段如下，省略未提供或无法确认的字段：
destination：目的地城市，如南京、苏州。start_date：包含年份的 YYYY-MM-DD。days：天数。
lodging：住宿地点完整名称。lodging_address：用户提供的住宿地址。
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


Output = TypeVar("Output", bound=BaseModel)


class ChatJsonClient:
    """Validate OpenAI-compatible JSON output before it reaches the planner."""

    def __init__(self, base_url: str, api_key: str, model: str, *, direct: bool = False):
        parsed = urlsplit(base_url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("LLM_BASE_URL must be an HTTPS API base URL without credentials or query")
        self._url = base_url.rstrip("/") + "/chat/completions"
        self._api_key = api_key
        self.model = model
        self._direct = direct

    async def request(self, system_prompt: str, payload: dict, output: type[Output]) -> Output:
        prompt = json.dumps(payload, ensure_ascii=False)
        headers = {"Authorization": f"Bearer {self._api_key}"}
        request = {
            "model": self.model,
            "response_format": {"type": "json_object"},
            "messages": [{"role": "system", "content": system_prompt},
                         {"role": "user", "content": prompt}],
        }
        for attempt in range(2):
            try:
                async with httpx2.AsyncClient(trust_env=not self._direct, follow_redirects=False, timeout=35) as client:
                    response = await client.post(self._url, headers=headers, json=request)
                    response.raise_for_status()
            except httpx2.HTTPStatusError as error:
                raise IntentExtractionError("model_http_error",
                                            f"模型服务返回 HTTP {error.response.status_code}。") from None
            except httpx2.RequestError as error:
                retryable = isinstance(error, (httpx2.ConnectError, httpx2.TimeoutException))
                if attempt == 0 and retryable:
                    await asyncio.sleep(1.0)
                    continue
                raise IntentExtractionError("model_unavailable",
                                            f"模型服务暂时不可用。{type(error).__name__}") from None
            break
        try:
            content = response.json()["choices"][0]["message"]["content"]
            return output.model_validate_json(content)
        except (ValueError, KeyError, IndexError, TypeError):
            raise IntentExtractionError("invalid_model_output", "模型返回的数据不符合结构约定。") from None


class ChatIntentExtractor(ChatJsonClient):
    async def extract(self, message: str, current: TripDraft) -> TripDraft:
        return await self.request(
            SYSTEM_PROMPT,
            {"current_draft": current.model_dump(mode="json", exclude_none=True), "user_message": message},
            TripDraft,
        )
