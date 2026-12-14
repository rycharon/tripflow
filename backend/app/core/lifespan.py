"""Initialize the live model, Amap provider and durable PostgreSQL workflow."""

import logging
from contextlib import asynccontextmanager

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

from backend.app.agents.planner.intent import ChatIntentExtractor
from backend.app.agents.planner.policy import ChatReplanner
from backend.app.core.config import Settings
from backend.app.core.examples import example_requests
from backend.app.integrations.llm import ChatJsonClient
from backend.app.integrations.maps import maps_for
from backend.app.services.sessions import Sessions
from backend.app.storage.messages import MessageStore
from backend.app.storage.pg import create_pg_pool, ensure_schema, ensure_windows_selector_loop
from backend.app.workflows.graph import build_graph


def application_lifespan(settings=None, *, open_tools=None, initial_model=None,
                         replan_model=None, planner_model=None, model_client=None):
    @asynccontextmanager
    async def lifespan(app):
        ensure_windows_selector_loop()
        active = settings or Settings.from_env()
        active.validate()
        for logger in ("httpx", "httpx2"):
            logging.getLogger(logger).setLevel(logging.WARNING)
        logging.getLogger("mcp.client.streamable_http").setLevel(logging.CRITICAL)
        ensure_schema(active)
        app.state.examples = example_requests(active)
        client = model_client or ChatJsonClient(active.model_url, active.model_key, active.model_id, direct=active.direct,
            max_output_tokens=active.context_output_reserve, enable_thinking=active.model_enable_thinking)
        pool = None
        try:
            pool = await create_pg_pool(active)
            checkpointer = AsyncPostgresSaver(pool)
            await checkpointer.setup()
            graph = build_graph(checkpointer, open_tools or maps_for(active),
                initial_model or ChatIntentExtractor(client, active), replan_model or ChatReplanner(client, active),
                step_limit=active.step_limit, agent_step_limit=active.agent_step_limit,
                specialist_client=client, planner_model=planner_model, settings=active)
            app.state.pg_pool = pool
            app.state.sessions = Sessions(active, graph, MessageStore(active))
            yield
        finally:
            if pool is not None:
                await pool.close()
            if model_client is None:
                await client.aclose()
    return lifespan
