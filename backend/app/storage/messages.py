"""Lightweight PostgreSQL conversation message ledger keyed by thread_id."""

from backend.app.core.config import Settings
from backend.app.schemas.contracts import ConversationMessage
from backend.app.storage.pg import connect_pg


class MessageStore:
    def __init__(self, settings: Settings | None = None):
        self.settings = settings or Settings.from_env()

    def append(self, thread_id: str, role: str, content: str) -> None:
        if not content:
            return
        with connect_pg(self.settings, autocommit=False) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT COALESCE(MAX(seq), 0) + 1 AS next_seq FROM session_messages WHERE thread_id=%s",
                    (thread_id,),
                )
                seq = cur.fetchone()["next_seq"]
                cur.execute(
                    "INSERT INTO session_messages(thread_id, seq, role, content) VALUES (%s, %s, %s, %s)",
                    (thread_id, seq, role, content),
                )
            conn.commit()

    def list(self, thread_id: str, after: int = 0) -> list[ConversationMessage]:
        with connect_pg(self.settings, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT seq, role, content FROM session_messages WHERE thread_id=%s AND seq>%s ORDER BY seq ASC",
                    (thread_id, after),
                )
                rows = cur.fetchall()
        return [
            ConversationMessage(id=f"{thread_id}:{row['seq']}:{row['role']}", seq=row["seq"], role=row["role"], content=row["content"])
            for row in rows
        ]
