"""FastAPI entry points for single-process TripFlow sessions."""

import asyncio
import logging
import os
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import aiosqlite
from dotenv import dotenv_values
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.types import Command

from .agui import router as agui_router
from .graph import build_graph
from .intent import ChatIntentExtractor, ChatJsonClient
from .map_proxy import router as map_proxy_router
from .replan_model import ChatReplanner, DemoPlanningExtractor, ScriptedReplanner
from .tools.amap import MapToolError, amap_tools, connect_amap
from .state import Issue
from .tools.fixture import fixture_tools, load_city_catalog, load_city_fixture
from .travel_services import router as travel_services_router
from .weather import WeatherMonitor, router as weather_router
from .workflow_state import MessageRequest, ReplanRequest, ResumeRequest, Run, Snapshot


FRONTEND = Path(__file__).resolve().parents[2] / "frontend"


@dataclass(frozen=True)
class Settings:
    data_mode: str = "fixture"
    model_mode: str = "scripted"
    db_path: str = ".tripflow/checkpoints.sqlite3"
    step_limit: int = 5
    amap_key: str | None = field(default=None, repr=False)
    model_url: str | None = None
    model_key: str | None = field(default=None, repr=False)
    model_id: str | None = None
    direct: bool = False
    amap_js_key: str | None = field(default=None, repr=False)
    amap_js_service_host: str | None = None
    amap_js_security_code: str | None = field(default=None, repr=False)
    weather_interval: float = 900
    workflow_timeout: float = 90

    @classmethod
    def from_env(cls):
        path = Path(os.getenv("TRIPFLOW_ENV_FILE", ".env"))
        values = dotenv_values(path) if path.is_file() else {}

        def value(name, default=None):
            return os.getenv(name) or values.get(name) or default

        return cls(
            data_mode=value("TRIPFLOW_DATA_MODE", "fixture"),
            model_mode=value("TRIPFLOW_MODEL_MODE", "scripted"),
            db_path=value("TRIPFLOW_DB_PATH", ".tripflow/checkpoints.sqlite3"),
            step_limit=int(value("TRIPFLOW_STEP_LIMIT", "5")),
            amap_key=value("AMAP_API_KEY"), model_url=value("LLM_BASE_URL"), model_key=value("LLM_API_KEY"),
            model_id=value("LLM_MODEL_ID"), direct=value("TRIPFLOW_DIRECT", "0") == "1",
            amap_js_key=value("TRIPFLOW_AMAP_JS_KEY"),
            amap_js_service_host=value("TRIPFLOW_AMAP_JS_SERVICE_HOST"),
            amap_js_security_code=value("TRIPFLOW_AMAP_JS_SECURITY_CODE"),
            weather_interval=float(value("TRIPFLOW_WEATHER_INTERVAL", "900")),
            workflow_timeout=float(value("TRIPFLOW_WORKFLOW_TIMEOUT", "90")),
        )

    def validate(self):
        if self.data_mode not in ("live", "fixture") or self.model_mode not in ("live", "scripted"):
            raise ValueError("Invalid TripFlow data or model mode")
        if self.step_limit < 1:
            raise ValueError("TRIPFLOW_STEP_LIMIT must be positive")
        if not 0 < self.weather_interval < float("inf") or not 0 < self.workflow_timeout < float("inf"):
            raise ValueError("TripFlow timing configuration must be finite and positive")
        if self.data_mode == "live" and not self.amap_key:
            raise ValueError("AMAP_API_KEY is required for live data")
        if self.model_mode == "live" and not all((self.model_url, self.model_key, self.model_id)):
            raise ValueError("LLM_BASE_URL, LLM_API_KEY and LLM_MODEL_ID are required for the live model")
        if self.amap_js_key and self.amap_js_service_host:
            proxy = urlsplit(self.amap_js_service_host)
            if (not proxy.hostname or proxy.scheme not in ("http", "https")
                    or proxy.username or proxy.password or proxy.query or proxy.fragment
                    or proxy.path.rstrip("/") != "/_AMapService"):
                raise ValueError("Use an Amap JS proxy URL ending in /_AMapService")


def maps_for(settings):
    @asynccontextmanager
    async def open_tools():
        if settings.data_mode == "fixture":
            yield fixture_tools()
            return
        failure = None
        async with AsyncExitStack() as stack:
            try:
                async with asyncio.timeout(20):
                    session = await stack.enter_async_context(
                        connect_amap(settings.amap_key, direct=settings.direct)
                    )
            except Exception as error:
                raise MapToolError("upstream_unavailable", f"高德连接暂不可用。{type(error).__name__}") from None
            try:
                yield amap_tools(session)
            except MapToolError as error:
                # Keep domain failures outside the MCP transport's task group.
                failure = error
        if failure is not None:
            raise failure
    return open_tools


class ApiError(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status = status
        self.code = code


def conflict(message):
    return ApiError(409, "STATE_CONFLICT", message)


class Sessions:
    def __init__(self, settings, graph):
        self.settings = settings
        self.graph = graph
        self.busy = set()

    def config(self, thread_id):
        return {"configurable": {"thread_id": thread_id}, "recursion_limit": 2 * self.settings.step_limit + 15}

    @asynccontextmanager
    async def writing(self, thread_id):
        if thread_id in self.busy:
            raise conflict("该会话正在写入，请稍后刷新。")
        self.busy.add(thread_id)
        try:
            yield
        finally:
            self.busy.discard(thread_id)

    async def execute(self, thread_id, command, starting_run=None):
        config = self.config(thread_id)
        try:
            async with asyncio.timeout(self.settings.workflow_timeout):
                await self.graph.ainvoke(command, config, durability="sync")
        except TimeoutError:
            checkpoint = await self.graph.aget_state(config)
            current = checkpoint.values.get("run")
            if current and (not starting_run or current["run_id"] == starting_run["run_id"]):
                run = Run.model_validate(current)
                if (not checkpoint.next and run.status != "running") or checkpoint.interrupts:
                    return
            else:
                run = Run.model_validate(starting_run)
            issue = Issue(code="workflow_timeout", message="处理超时，已保留已提交的行程。请稍后重试。")
            run = run.model_copy(update={"status": "upstream_unavailable", "pending": None, "issues": [issue]})
            patch = dict(command) if isinstance(command, dict) and not checkpoint.values else {}
            patch["run"] = run.model_dump(mode="json")
            await self.graph.aupdate_state(config, patch, as_node="commit")

    async def load(self, thread_id, *, recover=False):
        config = self.config(thread_id)
        checkpoint = await self.graph.aget_state(config)
        if not checkpoint.values.get("run"):
            raise ApiError(404, "THREAD_NOT_FOUND", "找不到此行程会话。")
        state = checkpoint.values
        if recover:
            if (state["data_mode"], state["model_mode"]) != (self.settings.data_mode, self.settings.model_mode):
                raise conflict("当前服务模式与会话不同，请使用原模式恢复。")
            if checkpoint.next and not checkpoint.interrupts:
                await self.execute(thread_id, None)
                checkpoint = await self.graph.aget_state(config)
        return checkpoint

    @staticmethod
    def view(thread_id, checkpoint):
        return Snapshot.model_validate({"thread_id": thread_id, **checkpoint.values})

    async def get(self, thread_id):
        return self.view(thread_id, await self.load(thread_id))

    async def create(self, message):
        thread_id = uuid4().hex
        start = {
            "version": 0, "trip": None, "draft": {}, "message": message, "travel_cache": {}, "closures": {},
            "data_mode": self.settings.data_mode, "model_mode": self.settings.model_mode,
            "run": Run(run_id=uuid4().hex, kind="plan").model_dump(mode="json"),
        }
        async with self.writing(thread_id):
            await self.execute(thread_id, start, start["run"])
            return await self.get(thread_id)

    @staticmethod
    def check_version(state, version):
        if version != state["version"]:
            raise conflict("行程版本已经变化，请刷新后再试。")

    async def replan(self, thread_id, request):
        async with self.writing(thread_id):
            checkpoint = await self.load(thread_id, recover=True)
            state = checkpoint.values
            self.check_version(state, request.expected_version)
            if state["trip"] is None or checkpoint.next:
                raise conflict("当前会话没有已提交行程，或仍有请求待处理。")
            start = {
                "message": request.message, "base_version": state["version"],
                "run": Run(run_id=uuid4().hex, kind="replan").model_dump(mode="json"),
                "change": {}, "decision": {}, "decision_steps": 0, "searches": {}, "details": {},
                "submitted": [], "approved_request": None,
            }
            await self.execute(thread_id, start, start["run"])
            result = await self.get(thread_id)
            return self._check_change_result(result)

    @staticmethod
    def _check_change_result(result):
        for issue in result.run.issues:
            if issue.code in ("invalid_day", "invalid_destination_day", "poi_not_in_day"):
                raise ApiError(422, "VALIDATION_ERROR", issue.message)
        return result

    async def resume(self, thread_id, request):
        async with self.writing(thread_id):
            checkpoint = await self.load(thread_id, recover=True)
            state = checkpoint.values
            self.check_version(state, request.expected_version)
            run = Run.model_validate(state["run"])
            pending = run.pending
            if (pending is None or not checkpoint.interrupts or request.run_id != run.run_id
                    or request.request_id != pending.request_id):
                raise conflict("本次确认或追问已经结束，或请求 ID 已过期。")
            valid_actions = ("answer", "cancel") if pending.type == "clarification" else ("approve", "reject")
            if request.response.action not in valid_actions:
                raise ApiError(422, "VALIDATION_ERROR", "回复操作与当前待处理请求不符。")
            await self.execute(thread_id, Command(resume=request.response.model_dump(mode="json")))
            return self._check_change_result(await self.get(thread_id))


def create_app(settings=None, *, open_tools=None, initial_model=None, replan_model=None):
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
            graph = build_graph(checkpointer, open_tools or maps_for(active), initial, policy,
                                fixture=active.data_mode == "fixture", step_limit=active.step_limit)
            app.state.sessions = Sessions(active, graph)
            app.state.travel_services_tools = open_tools or maps_for(active)
            async with aiosqlite.connect(active.db_path) as connection:
                monitor = WeatherMonitor(connection, app.state.sessions, active)
                await monitor.setup()
                app.state.weather = monitor
                task = asyncio.create_task(monitor.run())
                try:
                    yield
                finally:
                    task.cancel()
                    with suppress(asyncio.CancelledError):
                        await task

    app = FastAPI(title="TripFlow", lifespan=lifespan)
    app.include_router(travel_services_router)
    app.include_router(weather_router)
    app.include_router(map_proxy_router)
    app.include_router(agui_router)
    app.mount("/copilot/assets", StaticFiles(directory=FRONTEND / "copilot" / "dist" / "assets", check_dir=False),
              name="copilot-assets")

    @app.get("/copilot", include_in_schema=False)
    @app.get("/copilot/", include_in_schema=False)
    async def copilot():
        return FileResponse(FRONTEND / "copilot" / "index.html")
    app.mount("/assets", StaticFiles(directory=FRONTEND / "assets"), name="assets")

    @app.get("/", include_in_schema=False)
    async def home():
        return FileResponse(FRONTEND / "index.html")

    @app.get("/api/demo")
    async def demo():
        return app.state.demo

    def error_response(status, code, message):
        return JSONResponse(status_code=status, content={"error": {"code": code, "message": message}})

    @app.exception_handler(ApiError)
    async def failed_request(request, error):
        return error_response(error.status, error.code, str(error))

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request, error):
        fields = [".".join(str(part) for part in item["loc"]) for item in error.errors()]
        return error_response(422, "VALIDATION_ERROR", f"请检查请求字段：{'、'.join(fields)}。")

    @app.exception_handler(Exception)
    async def internal_error(request, error):
        return error_response(500, "INTERNAL_ERROR", "工作流执行异常，请刷新会话后重试。")

    @app.get("/api/health")
    async def health():
        active = app.state.sessions.settings
        return {"status": "ok", "data_mode": active.data_mode, "model_mode": active.model_mode}

    @app.post("/api/trips", status_code=201, response_model=Snapshot)
    async def plan_trip(request: MessageRequest):
        return await app.state.sessions.create(request.message)

    @app.get("/api/trips/{thread_id}/state", response_model=Snapshot)
    async def state(thread_id: str):
        return await app.state.sessions.get(thread_id)

    @app.post("/api/trips/{thread_id}/replan", response_model=Snapshot)
    async def replan(thread_id: str, request: ReplanRequest):
        return await app.state.sessions.replan(thread_id, request)

    @app.post("/api/trips/{thread_id}/resume", response_model=Snapshot)
    async def resume(thread_id: str, request: ResumeRequest):
        return await app.state.sessions.resume(thread_id, request)

    return app


app = create_app()
