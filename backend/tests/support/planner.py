"""Deterministic fake model for demos/tests, sharing the production Agent/validation loop.

This deliberately small greedy policy does not call the reference scheduler or the validator.
Its outputs are model responses, not evidence of live LLM planning quality.
"""

from backend.app.schemas.itineraries import DraftDay, ItineraryDraft, PlannerDecision
from backend.app.schemas.trips import clock_min, clock_text


def make_day(day, ids, edges, home):
    now = clock_min(day["constraints"]["start_at"])
    active = 0
    previous = home
    places = {p["poi_id"]: p for p in day["candidates"]}
    for pid in ids:
        if pid not in places or (previous, pid) not in edges:
            return None
        place = places[pid]
        minutes = edges[previous, pid]
        arrival = now + minutes
        start = None
        for window in sorted(place["opening_windows"], key=lambda w: w["opens"]):
            candidate = max(arrival, clock_min(window["opens"]))
            if candidate <= clock_min(window.get("last_entry") or window["closes"]) and candidate + place["stay_min"] <= clock_min(window["closes"]):
                start = candidate
                break
        if start is None:
            return None
        now = start + place["stay_min"]
        active += minutes + place["stay_min"]
        previous = pid
    if ids:
        if (previous, home) not in edges:
            return None
        now += edges[previous, home]
        active += edges[previous, home]
    if now > clock_min(day["constraints"]["return_by"]) or active > day["constraints"]["active_limit_min"]:
        return None
    return DraftDay(day_index=day["day_index"], date=day["date"], stops=list(ids))


class ScriptedPlanner:
    async def decide(self, context):
        allowed = context["allowed_actions"]
        if context["kind"] == "plan" and not context["attractions_ready"]:
            return PlannerDecision(action="research_attractions")
        if not context["draft"].get("lodging"):
            return PlannerDecision(action="recommend_lodging")
        if not context.get("routes_ready"):
            return PlannerDecision(action="get_travel_times")
        problem = context["problem"]
        days = problem["days"]
        home = problem["lodging_id"]
        edges = {(e["origin"], e["destination"]): e["minutes"] for e in problem["travel_edges"]}
        if context["kind"] == "replan":
            drafted = []
            for day in days:
                available = {p["poi_id"] for p in day["candidates"]}
                required = set(day["required_ids"])
                ids = [pid for pid in day["original_ids"] if pid in available]
                ids.extend(pid for pid in sorted(required) if pid not in ids)
                extras = [p["poi_id"] for p in day["candidates"] if p["poi_id"] not in ids]
                needs_replacement = bool(day["affected_ids"]) and not problem["move"]
                if needs_replacement and not extras:
                    if not context["attractions_ready"]:
                        return PlannerDecision(action="research_attractions", keywords="博物馆")
                    return PlannerDecision(action="finish", message="没有找到满足当天条件的替代路线。")
                # Fake-model policy: keep a replacement while dropping optional original stops.
                # The validator never makes these choices, and live runs use the model's own proposal.
                draft = None
                for replacement in extras if needs_replacement else [None]:
                    proposed = [*ids, *([replacement] if replacement else [])]
                    protected = required | ({replacement} if replacement else set())
                    draft = make_day(day, proposed, edges, home) if len(proposed) <= 4 else None
                    while draft is None and (optional := [pid for pid in proposed if pid not in protected]):
                        proposed.remove(optional[-1])
                        draft = make_day(day, proposed, edges, home)
                    if draft is not None:
                        break
                if draft is None:
                    return PlannerDecision(action="ask", message="当前开放时间、停留和返程约束存在冲突，请调整条件。")
                drafted.append(draft)
            return PlannerDecision(action="submit", itinerary=ItineraryDraft(days=drafted, reason="离线示例规划。"))

        groups = {day["day_index"]: [] for day in days}
        places = {p["poi_id"]: p for day in days for p in day["candidates"]}
        required = problem["required_ids"]
        def dates_for(pid):
            return [day for day in days if any(p["poi_id"] == pid for p in day["candidates"])]
        order = sorted(required, key=lambda pid: (len(dates_for(pid)), pid))
        order += sorted((pid for pid in places if pid not in required), key=lambda pid: (
            -sum(any(pref in tag or tag in pref for tag in places[pid].get("interests", []))
                 for pref in problem.get("preferences", [])), pid))
        for pid in order:
            placed = False
            for day in sorted(dates_for(pid), key=lambda d: (0 if pid in required and d["day_index"] == 2 else 1, len(groups[d["day_index"]]), d["day_index"])):
                group = groups[day["day_index"]]
                if len(group) < 4 and make_day(day, [*group, pid], edges, home) is not None:
                    group.append(pid)
                    placed = True
                    break
            if not placed and pid in required:
                return PlannerDecision(action="ask", message="必去景点无法放入当前时间安排，请调整日期或要求。")
        drafted = [make_day(day, groups[day["day_index"]], edges, home) for day in days]
        if not any(group for group in groups.values()):
            return PlannerDecision(action="finish", message="没有找到可访问的行程。")
        return PlannerDecision(action="submit", itinerary=ItineraryDraft(days=drafted, reason="离线示例按已核实资料提出分天与顺序。"))
