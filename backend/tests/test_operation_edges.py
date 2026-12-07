"""Recovery and read-consistency regressions at operation boundaries."""

import asyncio
import json
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend.app.core.errors import ApiError
from backend.app.main import Settings, create_app
from backend.app.schemas.contracts import OperationCommand
from backend.tests.test_operations import sample_draft
from backend.tests.test_sessions import CLOSURE, PLAN


class FailOnceExtractor:
    def __init__(self):
        self.calls = 0

    async def extract(self, message, current):
        self.calls += 1
        if self.calls == 1:
            raise RuntimeError("Temporary unexpected provider failure")
        return sample_draft()


class OperationBoundaryTests(IsolatedAsyncioTestCase):
    async def test_explicit_recovery_can_continue_a_failed_unfinished_checkpoint(self):
        model = FailOnceExtractor()
        app = create_app(Settings(db_path=":memory:"), initial_model=model)
        async with app.router.lifespan_context(app):
            operations = app.state.operations
            operation_id = "recover-unfinished-failure"
            with self.assertLogs("backend.app.services.operations", level="ERROR"):
                await operations.start(OperationCommand(action="create", message="南京三日游"), operation_id)
                with self.assertRaises(ApiError):
                    await operations.wait(operation_id)

            failed = operations.view(operation_id)
            checkpoint = await operations.sessions.load(failed.thread_id)
            self.assertEqual(checkpoint.next, ("plan",))
            await operations.recover(operation_id)
            final = await operations.wait(operation_id)
            self.assertEqual(final.thread_id, failed.thread_id)
            self.assertEqual(final.run.run_id, failed.run_id)
            self.assertEqual(final.version, 1)
            self.assertEqual(final.run.status, "completed")
            self.assertEqual(len(final.messages), 2)
            self.assertEqual(model.calls, 2)

    async def test_concurrent_read_does_not_assign_new_revision_to_old_graph_state(self):
        app = create_app(Settings(db_path=":memory:"))
        async with app.router.lifespan_context(app):
            operations = app.state.operations
            original = await operations.execute(OperationCommand(action="create", message=PLAN))
            captured = asyncio.Event()
            release = asyncio.Event()
            real_get = operations.sessions.get
            pause_next_read = True

            async def delayed_get(thread_id):
                nonlocal pause_next_read
                snapshot = await real_get(thread_id)
                if pause_next_read:
                    pause_next_read = False
                    captured.set()
                    await release.wait()
                return snapshot

            with patch.object(operations.sessions, "get", side_effect=delayed_get):
                reading = asyncio.create_task(operations.read_snapshot(original.thread_id))
                await asyncio.wait_for(captured.wait(), 3)
                final = await operations.execute(OperationCommand(
                    action="replan", thread_id=original.thread_id,
                    message=CLOSURE, expected_version=original.version,
                ))
                release.set()
                observed = await asyncio.wait_for(reading, 3)

            self.assertEqual(observed.state_revision, final.state_revision)
            self.assertEqual(observed.run.run_id, final.run.run_id)
            self.assertEqual(observed.run.status, final.run.status)
            self.assertEqual(observed.messages, final.messages)


class OperationValidationTests(TestCase):
    def test_agui_rejects_boolean_versions_consistently_with_rest(self):
        with TestClient(create_app(Settings(db_path=":memory:"))) as client:
            original = client.post("/api/trips", json={"message": PLAN}).json()
            response = client.post("/api/agui", json={
                "threadId": original["thread_id"],
                "runId": "malformed-version-request",
                "messages": [{"role": "user", "content": CLOSURE}],
                "forwardedProps": {"action": "replan", "expected_version": True},
            })
            events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
            self.assertIn("RUN_ERROR", [event["type"] for event in events])
            self.assertNotIn("STATE_SNAPSHOT", [event["type"] for event in events])
            current = client.get(f"/api/trips/{original['thread_id']}/state").json()
            self.assertEqual(current["run"]["run_id"], original["run"]["run_id"])
