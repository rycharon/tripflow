"""Open the live Amap MCP provider; upstream failures never fall back to simulated data."""

import asyncio
from contextlib import AsyncExitStack, asynccontextmanager

from backend.app.integrations.amap import MapToolError, amap_tools, connect_amap


def maps_for(settings):
    """生成绑定当前配置的数据源工厂函数 `open_tools()`。"""
    @asynccontextmanager
    async def open_tools():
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
