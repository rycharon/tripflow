"""Trip planning, state, replanning and approval endpoints."""

from fastapi import APIRouter, Request

from backend.app.api.dependencies import TripOperations, TripSessions
from backend.app.schemas.contracts import OperationCommand, OperationView, RunEvent
from backend.app.schemas.workflow import MessageRequest, ReplanRequest, ResumeRequest, Snapshot

router = APIRouter(prefix="/api", tags=["trips"])


@router.get("/health")
async def health(sessions: TripSessions):
    active = sessions.settings
    return {"status": "ok", "data_mode": active.data_mode, "model_mode": active.model_mode}


@router.get("/demo")
async def demo(request: Request):
    return request.app.state.demo


@router.post("/trips", status_code=201, response_model=Snapshot)
async def plan_trip(request: MessageRequest, operations: TripOperations):
    return await operations.execute(OperationCommand(action="create", message=request.message), request.operation_id)


@router.get("/trips/{thread_id}/state", response_model=Snapshot)
async def state(thread_id: str, operations: TripOperations):
    return await operations.read_snapshot(thread_id)


@router.post("/trips/{thread_id}/replan", response_model=Snapshot)
async def replan(thread_id: str, request: ReplanRequest, operations: TripOperations):
    return await operations.execute(OperationCommand(action="replan", thread_id=thread_id,
        message=request.message, expected_version=request.expected_version), request.operation_id)


@router.post("/trips/{thread_id}/resume", response_model=Snapshot)
async def resume(thread_id: str, request: ResumeRequest, operations: TripOperations):
    return await operations.execute(OperationCommand(action="resume", thread_id=thread_id,
        **request.model_dump(exclude={"operation_id"}, mode="json")), request.operation_id)


@router.get("/operations/{operation_id}", response_model=OperationView)
async def operation_state(operation_id: str, operations: TripOperations):
    return operations.view(operation_id)


@router.get("/operations/{operation_id}/events", response_model=list[RunEvent])
async def operation_events(operation_id: str, operations: TripOperations):
    operations.record(operation_id)
    return operations.store.events(operation_id)


@router.post("/operations/{operation_id}/recover", response_model=OperationView)
async def recover_operation(operation_id: str, operations: TripOperations):
    return await operations.recover(operation_id)
