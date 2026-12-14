"""Deterministic test parsers; no production mode or configuration exposes them."""
from collections import deque
from collections.abc import Iterable
import re
from datetime import date
from backend.app.integrations.llm import IntentExtractionError
from backend.app.schemas.trips import TripDraft
from backend.app.schemas.workflow import ChangePatch

class ScriptedExtractor:
    """Predefined model responses used for deterministic offline checks."""

    def __init__(self, patches: Iterable[TripDraft]):
        self._patches = deque(patches)

    async def extract(self, message: str, current: TripDraft, **kwargs) -> TripDraft:
        if not self._patches:
            raise IntentExtractionError("script_exhausted", "没有与本次输入对应的固定提取结果。")
        return self._patches.popleft()


DAY_NUMBER = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4}
MOVE_WORDS = r"(?:移动到|移到|移至|改到|挪到|调到|换到|安排到|放到|移去|换一天)"


def _day_number(raw):
    return int(raw) if raw.isascii() else DAY_NUMBER[raw]


def _named_stop(message, day_summary, day_index):
    matches = []
    for day in day_summary:
        for stop in day["stops"]:
            name = stop["name"]
            labels = {name, re.split(r"[（(]", name, maxsplit=1)[0].strip(), stop["poi_id"]}
            labels.update(re.findall(r"[（(]([^）)]+)[）)]", name))
            if any(label and label in message for label in labels):
                matches.append((day["day"], stop["poi_id"]))
    scoped = [match for match in matches if match[0] == day_index]
    return scoped or matches


class DemoPlanningExtractor:
    """Read the fixed demo's supported phrases without model credentials.

    免 Key 演示专用正则需求提取器，从固定示例句式中抽取城市、日期、天数、住宿和偏好。
    """

    def __init__(self, lodging_name: str, aliases: list[str], suzhou_lodging: str = "苏州观前街演示酒店"):
        self.lodging_name = lodging_name
        self.aliases = aliases
        self.suzhou_lodging = suzhou_lodging

    async def extract(self, message: str, current: TripDraft, **kwargs) -> TripDraft:
        fields = {}
        mentioned = [city for city in ("南京", "苏州") if city in message]
        if mentioned:
            fields["destination"] = max(mentioned, key=message.rfind)
        destination = fields.get("destination", current.destination)
        if any(word in message for word in ("公交", "地铁")):
            fields["transport_mode"] = "transit"
        elif any(word in message for word in ("步行", "走路", "徒步")):
            fields["transport_mode"] = "walking"
        elif any(word in message for word in ("自驾", "驾车", "开车")):
            fields["transport_mode"] = "driving"
        if match := re.search(r"(\d{4})年(\d{1,2})月(\d{1,2})日", message):
            try:
                fields["start_date"] = date(*map(int, match.groups()))
            except ValueError:
                pass
        if match := re.search(r"(?:玩|去|游|共|，)([1-9]|[一二两三四])天", message):
            fields["days"] = _day_number(match[1])
        if destination == "苏州" and (self.suzhou_lodging in message or "观前街演示酒店" in message):
            fields["lodging"] = self.suzhou_lodging
        elif destination != "苏州" and any(alias in message for alias in self.aliases):
            fields["lodging"] = self.lodging_name
        museum = "苏州博物馆" if destination == "苏州" else "南京博物院"
        if museum in message and "必去" in message:
            fields["must_visit_names"] = [museum]
        if "历史" in message:
            fields["preferences"] = ["历史"]
        if "轻松" in message:
            fields["pace"] = "relaxed"
        if any(word in message for word in ("经济型", "舒适型", "豪华", "民宿", "交通方便", "近地铁")):
            fields["lodging_preference"] = message
        if match := re.search(r"预算\s*(\d+(?:\.\d{1,2})?)", message):
            fields["budget_limit"] = match[1]
        return TripDraft.model_validate(fields)


class ScriptedReplanner:
    """离线固定重排策略：用正则解析变更意图，并在候选集中按优先级尝试组合或发起补搜。"""

    async def parse(self, message: str, current: dict, day_summary: list[dict], **kwargs) -> ChangePatch:
        fields = {}
        is_move = re.search(MOVE_WORDS, message)
        days = list(re.finditer(r"第\s*(\d+|[一二两三四])\s*天", message))
        if is_move and (days or "换一天" in message):
            fields["type"] = "move"
        elif any(word in message for word in ("延误", "推迟出发", "晚出发")):
            fields["type"] = "delay"
        elif any(word in message for word in ("闭馆", "关闭", "停业")):
            fields["type"] = "closure"
        elif any(word in message for word in ("下雨", "暴雨", "雨天")):
            fields["type"] = "rain"
        event_type = fields.get("type") or current.get("type")
        if days:
            if event_type == "move" and len(days) >= 2:
                fields["affected_day"], fields["destination_day"] = map(_day_number, (days[0][1], days[1][1]))
            elif event_type == "move" and (is_move and days[0].start() > is_move.start()
                                          or current.get("affected_day") is not None
                                          and current.get("destination_day") is None):
                fields["destination_day"] = _day_number(days[0][1])
            else:
                fields["affected_day"] = _day_number(days[0][1])
        if event_type in ("closure", "move"):
            matches = _named_stop(message, day_summary, fields.get("affected_day") or current.get("affected_day"))
            if len(matches) == 1:
                fields["target_poi"] = matches[0][1]
            elif not matches and event_type == "closure":
                rest = message[days[0].end():].lstrip("的，： ") if days else message
                if match := re.search(r"([^，。的\s]+?)(?:临时闭馆|临时关闭|闭馆|关闭)", rest):
                    if match[1] not in ("景点", "这个景点", "那个景点", "这个", "那个"):
                        fields["target_poi"] = match[1]
        clock = re.compile(r"([0-2]?\d)[:：]([0-5]\d)")
        if event_type == "delay":
            departure = re.search(rf"(?:最早|改为|改到)\s*{clock.pattern}", message)
            if departure is None:
                departure = re.search(rf"{clock.pattern}\s*(?:才能|再)?出发", message)
            hours = re.search(r"(\d+)\s*(?:个)?小时", message)
            minutes = re.search(r"(\d+)\s*分钟", message)
            if departure is None and not hours and not minutes and not any(word in message for word in ("回", "返回")):
                departure = clock.search(message)
            if departure:
                fields["start_at"] = f"{int(departure[1]):02d}:{departure[2]}"
            elif hours or minutes:
                duration = (int(hours[1]) * 60 if hours else 0) + (int(minutes[1]) if minutes else 0)
                if duration > 0:
                    fields["delay_minutes"] = duration
        return_time = (re.search(rf"{clock.pattern}\s*(?:前|前必须)?\s*(?:回|返回)", message)
                       if event_type == "delay" else clock.search(message))
        if return_time:
            fields["return_by"] = f"{int(return_time[1]):02d}:{return_time[2]}"
            fields["unresolved_return"] = False
        elif any(word in message for word in ("早点回", "提前回", "早一点回")):
            fields["unresolved_return"] = True
        if any(word in message for word in ("当天只安排室内", "只去室内", "全换成室内")):
            fields["indoor_only"] = True
        elif "室内" in message:
            fields["replacement_indoor_only"] = True
        return ChangePatch.model_validate(fields)
