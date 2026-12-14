"""Explicit dependency injection for tests; production always constructs live clients."""

from contextlib import asynccontextmanager

from backend.app.main import create_app as create_live_app
from backend.tests.pg_test import test_settings
from backend.tests.support.clients import FakeModelClient
from backend.tests.support.fixtures import DATA, fixture_tools


def create_app(settings=None, *, open_tools=None, initial_model=None, replan_model=None,
               planner_model=None, model_client=None):
    settings = settings or test_settings()

    @asynccontextmanager
    async def recorded_maps():
        yield fixture_tools(settings=settings)

    app = create_live_app(settings, open_tools=open_tools or recorded_maps,
        initial_model=initial_model, replan_model=replan_model, planner_model=planner_model,
        model_client=model_client or FakeModelClient())
    original = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(app):
        async with original(app):
            examples = {city: f"2027年1月16日起{city}玩三天，住{sample['lodging']['name']}，"
                + ("南京博物院必去，喜欢历史，行程轻松，预算1200元。" if city == "南京" else "苏州博物馆必去，公交地铁出行，行程轻松。")
                for city, sample in DATA["scenarios"].items()}
            app.state.examples.update(example_message=examples["南京"], examples=examples,
                lodging_examples={city: f"2027年1月16日起{city}玩三天，还没订酒店，请推荐住宿，喜欢历史，行程轻松。" for city in examples})
            yield
    app.router.lifespan_context = lifespan
    return app
