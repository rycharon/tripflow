"""Application services exposed as FastAPI dependencies."""

from typing import Annotated

from fastapi import Depends, Request

from backend.app.services.sessions import Sessions
from backend.app.services.operations import Operations


def get_sessions(request: Request) -> Sessions:
    return request.app.state.sessions


TripSessions = Annotated[Sessions, Depends(get_sessions)]


def get_operations(request: Request) -> Operations:
    return request.app.state.operations


TripOperations = Annotated[Operations, Depends(get_operations)]
