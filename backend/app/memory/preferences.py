"""Explicit, source-backed preference changes and one effective-requirements merge."""

import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from backend.app.schemas.trips import TripDraft
from backend.app.schemas.workflow import ChangePatch

PREFERENCE_FIELDS = ("preferences", "pace", "transport_mode", "lodging_preference")
DEFAULT_REQUIREMENTS = {"preferences": [], "pace": "moderate", "transport_mode": "driving"}


class PreferenceOperation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    field: Literal["preferences", "pace", "transport_mode", "lodging_preference"]
    operation: Literal["set", "delete"]
    value: Any = None
    source_quote: str = Field(min_length=1, max_length=2000)

    @model_validator(mode="after")
    def valid_value(self):
        if self.operation == "delete":
            if self.value is not None:
                raise ValueError("delete must not carry a value")
            return self
        if self.field == "preferences":
            if not isinstance(self.value, list) or not all(isinstance(v, str) and v.strip() for v in self.value):
                raise ValueError("preferences must be a list of nonempty strings")
        elif not isinstance(self.value, str) or not self.value.strip():
            raise ValueError("preference must be a nonempty string")
        if self.value is None:
            raise ValueError("set requires a value")
        self.value = getattr(TripDraft.model_validate({self.field: self.value}), self.field)
        return self


class IntentExtraction(TripDraft):
    # Invalid memory operations must not erase otherwise valid trip requirements.
    preference_operations: list[Any] = Field(default_factory=list, max_length=12)


class ChangeExtraction(ChangePatch):
    trip_requirements: TripDraft = Field(default_factory=TripDraft)
    preference_operations: list[Any] = Field(default_factory=list, max_length=12)


PREFERENCE_INSTRUCTION = """
同时识别用户在本轮原话中明确提出的跨旅行默认偏好，放入 preference_operations 数组。
每项为 {field, operation: "set"|"delete", value(仅set), source_quote}。
仅支持 preferences、pace、transport_mode、lodging_preference。set 是完整替换，不追加。
只有“平时、通常、一直、以后、今后、默认、请记住”等明确长期表达才可 set；
“忘记/删除我的默认偏好”等表达才 delete。source_quote 必须逐字摘自本轮 user_message，
并包括该长期含义。否定记忆要求或普通的“喜欢历史”不产生长期操作。
一次性日期、城市、酒店和预算不保存。系统默认值和历史摘要不是新的用户授权。
仅修改长期默认时，不把该值填入本次需求字段；本次明确要求单独提取。
例：“以后紧凑一点，但这次轻松”=>长期 pace=intensive，本次 pace=relaxed。
没有长期操作就返回空数组。删除长期偏好不代表删除本次已确认要求。
"""


def validated_operations(raw: list[Any], message: str) -> tuple[list[PreferenceOperation], list[str]]:
    accepted, rejected = [], []
    for item in raw:
        try:
            op = PreferenceOperation.model_validate(item)
            quote = op.source_quote
            if quote not in message:
                raise ValueError("原话不在当前用户消息中")
            if op.operation == "set":
                if not re.search(r"平时|通常|一直|一向|以后|今后|长期|默认|记住|记下|保存.*偏好", quote):
                    raise ValueError("缺少明确的长期作用域")
                if re.search(r"不要记|别记|不用记|不保存|不要保存|无需记", quote):
                    raise ValueError("用户没有要求保存")
                if re.search(r"这次|本次|这趟|此次", quote) and not re.search(r"平时|通常|一直|一向|以后|今后|长期", quote):
                    raise ValueError("仅针对本次旅行的表达")
            elif not re.search(r"忘记|删除|清除|移除|取消.*默认|不再.*默认", quote):
                raise ValueError("缺少明确的删除要求")
            accepted.append(op)
        except (ValueError, TypeError) as error:
            rejected.append(str(error))
    return accepted, rejected


def effective_requirements(explicit: dict, preferences: dict, confirmed: dict | None = None) -> tuple[dict, dict]:
    values, sources = dict(DEFAULT_REQUIREMENTS), {key: "default" for key in DEFAULT_REQUIREMENTS}
    for field in PREFERENCE_FIELDS:
        if field in preferences:
            values[field] = preferences[field]["value"]
            sources[field] = "preference"
    for source, fields in (("confirmed", confirmed or {}), ("current", explicit)):
        for field, value in fields.items():
            if value is not None or source == "confirmed" and field in PREFERENCE_FIELDS:
                values[field] = value
                sources[field] = source
    return TripDraft.model_validate(values).model_dump(mode="json"), sources
