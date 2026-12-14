"""Application services exposed as FastAPI dependencies."""

from typing import Annotated

from fastapi import Depends, Request

from backend.app.services.sessions import Sessions


def get_sessions(request: Request) -> Sessions:
    """获取当前应用的会话与工作流执行服务。"""
    return request.app.state.sessions


TripSessions = Annotated[Sessions, Depends(get_sessions)]
