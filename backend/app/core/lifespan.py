"""Initialize and close application-scoped resources."""

import asyncio
import logging
from contextlib import asynccontextmanager, suppress
from pathlib import Path

import aiosqlite
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from backend.app.core.config import Settings
from backend.app.workflows.graph import build_graph
from backend.app.agents.planner.intent import ChatIntentExtractor, ChatJsonClient
from backend.app.agents.planner.policy import ChatReplanner, DemoPlanningExtractor, ScriptedReplanner
from backend.app.integrations.fixture import load_city_fixture, load_city_catalog
from backend.app.integrations.maps import maps_for
from backend.app.services.sessions import Sessions
from backend.app.services.operations import Operations
from backend.app.storage.operations import OperationStore
from backend.app.services.weather import WeatherMonitor


def application_lifespan(settings=None, *, open_tools=None, initial_model=None, replan_model=None):
    @asynccontextmanager
    async def lifespan(app):
        active = settings or Settings.from_env()
        active.validate()
        logging.getLogger("httpx").setLevel(logging.WARNING)
        logging.getLogger("httpx2").setLevel(logging.WARNING)
        logging.getLogger("mcp.client.streamable_http").setLevel(logging.CRITICAL)
        if active.db_path != ":memory:":
            Path(active.db_path).parent.mkdir(parents=True, exist_ok=True)
        lodging = load_city_fixture("南京")["lodging"]
        name = lodging["name"] if active.data_mode == "fixture" else "南京新街口中央商城轻居酒店"
        suzhou_name = (
            load_city_fixture("苏州")["lodging"]["name"] if active.data_mode == "fixture"
            else "苏州观前街平江路亚朵S酒店"
        )
        examples = {
            "南京": f"2027年1月16日到18日南京玩三天，住{name}，喜欢历史，南京博物院必去，行程轻松，预算1200元。",
            "苏州": f"2027年1月16日到18日苏州玩三天，住{suzhou_name}，苏州博物馆必去，公交地铁出行，行程轻松。",
        }
        places = {
            city: [{"poi_id": item["poi_id"], "name": item["name"], **item["coordinate"]}
                   for item in load_city_catalog(city)["pois"]]
            for city in examples
        }
        proxy = active.amap_js_service_host or ("/_AMapService" if active.amap_js_security_code else None)
        app.state.demo = {
            "example_message": examples["南京"], "places": places["南京"],
            "examples": examples, "city_places": places,
            "lodging_examples": {city: f"2027年1月16日起{city}玩三天，还没订酒店，请推荐住宿，喜欢历史，行程轻松。" for city in examples},
            "map": {"key": active.amap_js_key, "service_host": proxy.rstrip("/")}
            if active.amap_js_key and proxy else None,
        }
        if active.model_mode == "live":
            initial = initial_model or ChatIntentExtractor(active.model_url, active.model_key, active.model_id,
                                                           direct=active.direct)
            policy = replan_model or ChatReplanner(ChatJsonClient(
                active.model_url, active.model_key, active.model_id, direct=active.direct
            ))
        else:
            initial = initial_model or DemoPlanningExtractor(
                name, [name, *lodging["aliases"], "新街口酒店"], suzhou_lodging=suzhou_name,
            )
            policy = replan_model or ScriptedReplanner()
        async with AsyncSqliteSaver.from_conn_string(active.db_path) as checkpointer:
            specialist_client = ChatJsonClient(active.model_url, active.model_key, active.model_id, direct=active.direct) if active.model_mode == "live" else None
            graph = build_graph(checkpointer, open_tools or maps_for(active), initial, policy,
                                fixture=active.data_mode == "fixture", step_limit=active.step_limit,
                                specialist_client=specialist_client, agent_step_limit=active.agent_step_limit)
            app.state.sessions = Sessions(active, graph)
            app.state.operations = Operations(app.state.sessions, OperationStore(active.db_path))
            app.state.travel_services_tools = open_tools or maps_for(active)
            async with aiosqlite.connect(active.db_path) as connection:
                monitor = WeatherMonitor(connection, app.state.sessions, active)
                await monitor.setup()
                app.state.weather = monitor
                task = asyncio.create_task(monitor.run())
                try:
                    yield
                finally:
                    await app.state.operations.close()
                    task.cancel()
                    with suppress(asyncio.CancelledError):
                        await task

    return lifespan
