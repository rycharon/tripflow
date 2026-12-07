"""Regression checks for idempotency and request-independent run recovery."""

import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from uuid import uuid4

from fastapi import Request
from fastapi.testclient import TestClient

from backend.app.api.routes.agui import AgentRun, agui_run
from backend.app.main import Settings, create_app
from backend.app.schemas.trips import TripDraft
from backend.app.integrations.fixture import load_city_fixture
from backend.app.agents.planner.intent import ScriptedExtractor


class OperationApiTests(unittest.TestCase):
    def test_retries_share_one_commit_and_reusing_a_key_with_different_input_conflicts(self):
        with TestClient(create_app(Settings(db_path=":memory:"))) as client:
            message = client.get("/api/demo").json()["example_message"]
            body = {"operation_id": uuid4().hex, "message": message}
            first = client.post("/api/trips", json=body)
            duplicate = client.post("/api/trips", json=body)
            self.assertEqual(first.status_code, 201)
            self.assertEqual(first.json(), duplicate.json())
            data = first.json()
            self.assertEqual(len(data["messages"]), 2)
            self.assertEqual(client.get(f"/api/trips/{data['thread_id']}/state").json(), data)
            view = client.get(f"/api/operations/{body['operation_id']}").json()
            self.assertEqual((view["thread_id"], view["run_id"]), (data["thread_id"], data["run"]["run_id"]))
            self.assertEqual(view["status"], "completed")
            events = client.get(f"/api/operations/{body['operation_id']}/events").json()
            self.assertEqual([event["event_seq"] for event in events], [1, 2])
            self.assertEqual(len({event["event_id"] for event in events}), 2)
            self.assertEqual(events[-1]["event_seq"], data["event_cursor"])
            self.assertEqual(client.post("/api/trips", json={**body, "message": "不同需求"}).status_code, 409)

    def test_agui_lifecycle_uses_the_same_business_ids_as_the_snapshot(self):
        with TestClient(create_app(Settings(db_path=":memory:"))) as client:
            key = uuid4().hex
            body = {"threadId": "client-placeholder", "runId": "client-run",
                    "messages": [{"role": "user", "content": client.get("/api/demo").json()["example_message"]}],
                    "forwardedProps": {"action": "create", "operation_id": key}}
            response = client.post("/api/agui", json=body)
            events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
            snapshot = next(event["snapshot"] for event in events if event["type"] == "STATE_SNAPSHOT")
            for event in (events[0], events[-1]):
                self.assertEqual(event["threadId"], snapshot["thread_id"])
                self.assertEqual(event["runId"], snapshot["run"]["run_id"])
            again = client.post("/api/agui", json=body)
            self.assertIn(snapshot["thread_id"], again.text)
            self.assertEqual(client.get(f"/api/operations/{key}").json()["snapshot"], snapshot)


class GateExtractor:
    def __init__(self):
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def extract(self, message, current):
        self.entered.set()
        await self.release.wait()
        return sample_draft()


def sample_draft():
    return TripDraft(destination="南京", start_date="2027-01-16", days=3,
                     lodging=load_city_fixture("南京")["lodging"]["name"], pace="relaxed")


async def prepare(app, operation_id):
    body = AgentRun(threadId="browser", runId="transport", messages=[{"role": "user", "content": "南京三日游"}],
                    forwardedProps={"action": "create", "operation_id": operation_id})
    return await agui_run(body, Request({"type": "http", "app": app}))


class OperationLifetimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_closing_sse_after_first_event_does_not_cancel_the_workflow(self):
        model = GateExtractor()
        app = create_app(Settings(db_path=":memory:"), initial_model=model)
        async with app.router.lifespan_context(app):
            operation_id = uuid4().hex
            response = await prepare(app, operation_id)
            event = await response.body_iterator.__anext__()
            self.assertIn("RUN_STARTED", event)
            await response.body_iterator.aclose()
            await asyncio.wait_for(model.entered.wait(), 3)
            view = app.state.operations.view(operation_id)
            self.assertEqual(view.status, "running")
            model.release.set()
            result = await app.state.operations.wait(operation_id)
            self.assertEqual(result.run.status, "completed")
            self.assertEqual(result.version, 1)

    async def test_restart_before_first_event_recovers_without_creating_another_thread(self):
        with TemporaryDirectory() as directory:
            settings = Settings(db_path=str(Path(directory) / "checkpoints.sqlite3"))
            model = GateExtractor()
            app = create_app(settings, initial_model=model)
            operation_id = uuid4().hex
            async with app.router.lifespan_context(app):
                await prepare(app, operation_id)
                await asyncio.wait_for(model.entered.wait(), 3)
                original = app.state.operations.view(operation_id)
            restarted = create_app(settings, initial_model=ScriptedExtractor([sample_draft()]))
            async with restarted.router.lifespan_context(restarted):
                manager = restarted.state.operations
                self.assertEqual(manager.view(operation_id).status, "interrupted")
                before = await manager.read_snapshot(original.thread_id)
                self.assertEqual(before.run.status, "running")
                self.assertEqual(manager.view(operation_id).status, "interrupted")
                await manager.recover(operation_id)
                await manager.recover(operation_id)
                final = await manager.wait(operation_id)
                self.assertEqual(final.thread_id, original.thread_id)
                self.assertEqual(final.run.run_id, original.run_id)
                self.assertEqual(final.version, 1)
                self.assertEqual(len(final.messages), 2)
                self.assertEqual(manager.view(operation_id).status, "completed")
