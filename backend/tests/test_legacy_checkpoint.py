"""Restore checkpoints produced by the pre-refactor application."""

import gzip
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from fastapi.testclient import TestClient
from backend.app.main import Settings, create_app


FIXTURES = Path(__file__).parent / "fixtures"


class LegacyCheckpointTests(unittest.TestCase):
    def test_legacy_approval_and_clarification_resume_without_replanning_other_days(self):
        expected = json.loads((FIXTURES / "legacy-v1.json").read_text(encoding="utf-8"))
        with TemporaryDirectory() as directory:
            database = Path(directory) / "legacy.sqlite3"
            with closing(sqlite3.connect(database)) as connection:
                connection.executescript(gzip.decompress((FIXTURES / "legacy-v1.sql.gz").read_bytes()).decode())
            with TestClient(create_app(Settings(db_path=str(database)))) as client:
                pending = expected["pending"]
                path = f"/api/trips/{pending['thread_id']}"
                loaded = client.get(path + "/state").json()
                self.assertEqual(loaded["trip"], expected["original"]["trip"])
                self.assertEqual(loaded["run"]["pending"], pending["run"]["pending"])
                approved = client.post(path + "/resume", json={
                    "run_id": pending["run"]["run_id"],
                    "request_id": pending["run"]["pending"]["request_id"],
                    "expected_version": 1, "response": {"action": "approve"},
                })
                self.assertEqual(approved.status_code, 200, approved.text)
                self.assertEqual(approved.json()["version"], 2)
                for day in (0, 2):
                    self.assertEqual(approved.json()["trip"]["days"][day], pending["trip"]["days"][day])

                clarification = expected["clarification"]
                answered = client.post(f"/api/trips/{clarification['thread_id']}/resume", json={
                    "run_id": clarification["run"]["run_id"],
                    "request_id": clarification["run"]["pending"]["request_id"],
                    "expected_version": 0,
                    "response": {"action": "answer", "text": "2027年1月16日起玩三天，住新街口演示酒店"},
                })
                self.assertEqual(answered.status_code, 200, answered.text)
                self.assertEqual(answered.json()["run"]["status"], "completed")
