"""Field-level PostgreSQL preferences; historical user_memories stays untouched."""

from backend.app.core.config import Settings
from backend.app.memory.preferences import PREFERENCE_FIELDS, PreferenceOperation
from backend.app.storage.pg import connect_pg, jsonb


class PreferenceStore:
    def __init__(self, settings: Settings | None = None):
        self.settings = settings or Settings.from_env()

    def get(self, user_id: str) -> dict:
        with connect_pg(self.settings, autocommit=True) as conn:
            rows = conn.execute("SELECT field, value, source_thread_id, source_quote, updated_at "
                "FROM user_preferences WHERE user_id=%s", (user_id,)).fetchall()
        return {row["field"]: {"value": row["value"],
            "source_thread_id": row["source_thread_id"], "source_quote": row["source_quote"],
            "updated_at": row["updated_at"].isoformat()} for row in rows if row["field"] in PREFERENCE_FIELDS}

    def set(self, user_id: str, field: str, value, *, source_thread_id: str, source_quote: str) -> None:
        value = PreferenceOperation(field=field, operation="set", value=value, source_quote=source_quote).value
        with connect_pg(self.settings, autocommit=True) as conn:
            conn.execute("""INSERT INTO user_preferences(user_id,field,value,source_thread_id,source_quote)
                VALUES (%s,%s,%s,%s,%s) ON CONFLICT(user_id,field) DO UPDATE SET
                value=EXCLUDED.value,source_thread_id=EXCLUDED.source_thread_id,
                source_quote=EXCLUDED.source_quote,updated_at=NOW()
                WHERE (user_preferences.value,user_preferences.source_thread_id,user_preferences.source_quote)
                IS DISTINCT FROM (EXCLUDED.value,EXCLUDED.source_thread_id,EXCLUDED.source_quote)""",
                (user_id, field, jsonb(value), source_thread_id, source_quote))

    def delete(self, user_id: str, field: str) -> None:
        if field not in PREFERENCE_FIELDS:
            raise ValueError("Unsupported preference field")
        with connect_pg(self.settings, autocommit=True) as conn:
            conn.execute("DELETE FROM user_preferences WHERE user_id=%s AND field=%s", (user_id, field))
