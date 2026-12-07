"""Small durable operation ledger, independent of LangGraph checkpoints."""

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from threading import Lock
from uuid import uuid4


class OperationStore:
    def __init__(self, checkpoint_path: str):
        self.lock = Lock()
        if checkpoint_path == ":memory:":
            self.path = ":memory:"
        else:
            path = Path(checkpoint_path)
            self.path = str(path.with_name(path.name + ".operations.sqlite3"))
            path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        with self.transaction() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS operations (
                    operation_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, run_id TEXT NOT NULL,
                    fingerprint TEXT NOT NULL, command TEXT NOT NULL, status TEXT NOT NULL,
                    snapshot TEXT, error TEXT, environment TEXT NOT NULL DEFAULT '{}'
                );
                CREATE INDEX IF NOT EXISTS operations_thread ON operations(thread_id, status);
                CREATE TABLE IF NOT EXISTS session_metadata (
                    thread_id TEXT PRIMARY KEY, revision INTEGER NOT NULL, messages TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS operation_events (
                    event_id TEXT PRIMARY KEY, operation_id TEXT NOT NULL, thread_id TEXT NOT NULL,
                    run_id TEXT NOT NULL, event_seq INTEGER NOT NULL, state_revision INTEGER NOT NULL,
                    type TEXT NOT NULL
                );
            """)
            columns = {row["name"] for row in db.execute("PRAGMA table_info(operations)")}
            if "environment" not in columns:
                db.execute("ALTER TABLE operations ADD COLUMN environment TEXT NOT NULL DEFAULT '{}'")
            db.execute("UPDATE operations SET status='interrupted' WHERE status IN ('queued','running')")

    @contextmanager
    def transaction(self):
        with self.lock, self.db:
            yield self.db

    def close(self):
        self.db.close()

    @staticmethod
    def decode(row):
        if row is None:
            return None
        record = dict(row)
        for field in ("command", "snapshot", "error", "environment"):
            record[field] = json.loads(record[field]) if record[field] else None
        return record

    def get(self, operation_id):
        with self.transaction() as db:
            return self.decode(db.execute("SELECT * FROM operations WHERE operation_id=?", (operation_id,)).fetchone())

    def active(self, thread_id):
        with self.transaction() as db:
            return db.execute("SELECT operation_id FROM operations WHERE thread_id=? AND status IN ('queued','running','interrupted')",
                              (thread_id,)).fetchone()

    def reserve(self, operation_id, thread_id, run_id, fingerprint, command, environment):
        with self.transaction() as db:
            db.execute("INSERT INTO operations(operation_id,thread_id,run_id,fingerprint,command,status,environment) VALUES (?,?,?,?,?,'queued',?)",
                       (operation_id, thread_id, run_id, fingerprint, json.dumps(command, ensure_ascii=False), json.dumps(environment)))

    def status(self, operation_id, status):
        with self.transaction() as db:
            db.execute("UPDATE operations SET status=? WHERE operation_id=?", (status, operation_id))
            if status == "queued":
                db.execute("UPDATE operations SET error=NULL,snapshot=NULL WHERE operation_id=?", (operation_id,))

    def revision(self, thread_id):
        with self.transaction() as db:
            return self.metadata(db, thread_id)[0]

    @staticmethod
    def metadata(db, thread_id):
        row = db.execute("SELECT * FROM session_metadata WHERE thread_id=?", (thread_id,)).fetchone()
        return (row["revision"], json.loads(row["messages"])) if row else (0, [])

    @staticmethod
    def append_message(messages, operation_id, role, content):
        identity = f"{operation_id}:{role}"
        if content and all(item["id"] != identity for item in messages):
            messages.append({"id": identity, "role": role, "content": content})

    @staticmethod
    def save_metadata(db, thread_id, revision, messages):
        db.execute("INSERT INTO session_metadata VALUES (?,?,?) ON CONFLICT(thread_id) DO UPDATE SET revision=excluded.revision,messages=excluded.messages",
                   (thread_id, revision, json.dumps(messages, ensure_ascii=False)))

    @staticmethod
    def add_event(db, record, kind, revision):
        seq = db.execute("SELECT COALESCE(MAX(event_seq),0)+1 FROM operation_events WHERE run_id=?", (record["run_id"],)).fetchone()[0]
        db.execute("INSERT INTO operation_events VALUES (?,?,?,?,?,?,?)", (
            uuid4().hex, record["operation_id"], record["thread_id"], record["run_id"], seq, revision, kind,
        ))
        return seq

    def started(self, record, message):
        with self.transaction() as db:
            revision, messages = self.metadata(db, record["thread_id"])
            self.append_message(messages, record["operation_id"], "user", message)
            revision += 1
            self.save_metadata(db, record["thread_id"], revision, messages)
            db.execute("UPDATE operations SET status='running' WHERE operation_id=?", (record["operation_id"],))
            self.add_event(db, record, "RUN_STARTED", revision)

    def finish(self, record, snapshot=None, error=None, reply=""):
        with self.transaction() as db:
            revision, messages = self.metadata(db, record["thread_id"])
            revision += 1
            self.append_message(messages, record["operation_id"], "assistant", reply)
            self.save_metadata(db, record["thread_id"], revision, messages)
            cursor = self.add_event(db, record, "RUN_ERROR" if error else "STATE_SNAPSHOT", revision)
            if snapshot is not None:
                snapshot = {**snapshot, "state_revision": revision, "event_cursor": cursor, "messages": messages}
            db.execute("UPDATE operations SET status=?,snapshot=?,error=? WHERE operation_id=?", (
                "failed" if error else "completed", json.dumps(snapshot, ensure_ascii=False) if snapshot else None,
                json.dumps(error, ensure_ascii=False) if error else None, record["operation_id"],
            ))
        return snapshot

    def enrich(self, snapshot):
        with self.transaction() as db:
            revision, messages = self.metadata(db, snapshot["thread_id"])
            cursor = db.execute("SELECT COALESCE(MAX(event_seq),0) FROM operation_events WHERE run_id=?", (snapshot["run"]["run_id"],)).fetchone()[0]
        return {**snapshot, "state_revision": revision, "event_cursor": cursor, "messages": messages}

    def events(self, operation_id):
        with self.transaction() as db:
            return [dict(row) for row in db.execute("SELECT * FROM operation_events WHERE operation_id=? ORDER BY event_seq", (operation_id,))]
