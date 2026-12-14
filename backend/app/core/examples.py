"""Editable example requests; all their results are obtained from live services."""

from datetime import datetime, timedelta, timezone

from backend.app.storage.catalog import load_city_catalog


def example_requests(settings):
    start = datetime.now(timezone(timedelta(hours=8))).date() + timedelta(days=7)
    prefix = f"{start.year}年{start.month}月{start.day}日起"
    examples = {
        "南京": prefix + "南京玩三天，住南京新街口中央商城轻居酒店，喜欢历史，南京博物院必去，行程轻松，预算1200元。",
        "苏州": prefix + "苏州玩三天，住苏州观前街平江路亚朵S酒店，苏州博物馆必去，公交地铁出行，行程轻松。",
    }
    places = {city: [{"poi_id": p["poi_id"], "name": p["name"], **p["coordinate"]}
        for p in load_city_catalog(city, settings)["pois"]] for city in examples}
    return {"example_message": examples["南京"], "examples": examples,
        "lodging_examples": {city: prefix + f"{city}玩三天，还没订酒店，请推荐住宿，喜欢历史，行程轻松。" for city in examples},
        "places": places["南京"], "city_places": places, "map": None}
