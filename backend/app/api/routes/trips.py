"""Trip planning, state, replanning and approval endpoints."""

from fastapi import APIRouter, Request

from backend.app.api.dependencies import TripSessions
from backend.app.schemas.workflow import MessageRequest, ReplanRequest, ResumeRequest, Snapshot

router = APIRouter(prefix="/api", tags=["trips"])


@router.get("/health")
async def health(sessions: TripSessions):
    return {"status": "ok", "model": sessions.settings.model_id, "map_provider": "amap"}


@router.get("/examples")
async def examples(request: Request):
    return request.app.state.examples


@router.post("/trips", status_code=201, response_model=Snapshot)
async def plan_trip(request: MessageRequest, sessions: TripSessions):
    return await sessions.create(request.message, user_id=request.user_id or "default")


@router.get("/trips/{thread_id}/state", response_model=Snapshot)
async def state(thread_id: str, sessions: TripSessions):
    return await sessions.get(thread_id)


@router.post("/trips/{thread_id}/replan", response_model=Snapshot)
async def replan(thread_id: str, request: ReplanRequest, sessions: TripSessions):
    return await sessions.replan(thread_id, request)


@router.post("/trips/{thread_id}/resume", response_model=Snapshot)
async def resume(thread_id: str, request: ResumeRequest, sessions: TripSessions):
    return await sessions.resume(thread_id, request)
