"""PostgreSQL (+ pgvector) connection helpers and schema initialization."""

from __future__ import annotations

import asyncio
import json
import sys
from contextlib import contextmanager
from typing import Any

import psycopg
from pgvector.psycopg import register_vector, register_vector_async
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from backend.app.core.config import Settings


def ensure_windows_selector_loop() -> None:
    """psycopg async requires SelectorEventLoop on Windows."""
    if sys.platform == "win32":
        policy = asyncio.get_event_loop_policy()
        if not isinstance(policy, asyncio.WindowsSelectorEventLoopPolicy):
            asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())


def schema_statements(embedding_dim: int = 1536) -> tuple[str, ...]:
    return (
        "CREATE EXTENSION IF NOT EXISTS vector",
        """
        CREATE TABLE IF NOT EXISTS cities (
            city TEXT PRIMARY KEY,
            metadata JSONB NOT NULL DEFAULT '{}'::jsonb
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS pois (
            poi_id TEXT PRIMARY KEY,
            city TEXT NOT NULL,
            name TEXT NOT NULL,
            address TEXT NOT NULL DEFAULT '',
            lng DOUBLE PRECISION NOT NULL,
            lat DOUBLE PRECISION NOT NULL,
            aliases JSONB NOT NULL DEFAULT '[]'::jsonb,
            exposure TEXT NOT NULL DEFAULT 'unknown',
            visit_duration_min INT NOT NULL DEFAULT 60,
            duration_source TEXT NOT NULL DEFAULT 'project_estimate',
            location_source TEXT NOT NULL DEFAULT 'amap',
            location_url TEXT NULL,
            interests JSONB NOT NULL DEFAULT '[]'::jsonb,
            opening JSONB NULL,
            sort_order INT NOT NULL DEFAULT 0
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_pois_city_order ON pois (city, sort_order, poi_id)",
        """
        CREATE TABLE IF NOT EXISTS lodging_catalog (
            id TEXT PRIMARY KEY,
            city TEXT NOT NULL,
            name TEXT NOT NULL,
            address TEXT NOT NULL,
            description TEXT NOT NULL,
            sort_order INT NOT NULL DEFAULT 0
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_lodging_city_order ON lodging_catalog (city, sort_order, id)",
        """
        CREATE TABLE IF NOT EXISTS session_messages (
            thread_id TEXT NOT NULL,
            seq INT NOT NULL,
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (thread_id, seq)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS user_preferences (
            user_id TEXT NOT NULL,
            field TEXT NOT NULL CHECK (field IN ('preferences','pace','transport_mode','lodging_preference')),
            value JSONB NOT NULL,
            source_thread_id TEXT NOT NULL,
            source_quote TEXT NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (user_id, field)
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS user_memories (
            memory_id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL DEFAULT 'default',
            memory_type TEXT NOT NULL,
            content TEXT NOT NULL,
            structured JSONB NOT NULL DEFAULT '{{}}'::jsonb,
            embedding vector({embedding_dim}) NULL,
            search_tsv tsvector GENERATED ALWAYS AS (to_tsvector('simple', coalesce(content, '') || ' ' || coalesce(structured::text, ''))) STORED,
            confidence DOUBLE PRECISION NOT NULL DEFAULT 0.8,
            source_thread_id TEXT NULL,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_user_memories_user ON user_memories (user_id, updated_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_user_memories_tsv ON user_memories USING GIN (search_tsv)",
        "CREATE INDEX IF NOT EXISTS idx_user_memories_vec ON user_memories USING hnsw (embedding vector_cosine_ops)",
        """
        CREATE TABLE IF NOT EXISTS eval_traces (
            eval_id TEXT PRIMARY KEY,
            case_id TEXT NOT NULL,
            arm TEXT NOT NULL,
            passed BOOLEAN NOT NULL,
            metrics JSONB NOT NULL DEFAULT '{}'::jsonb,
            judge_scores JSONB NULL,
            trace JSONB NOT NULL DEFAULT '[]'::jsonb,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
    )


def admin_dsn(settings: Settings, database: str = "postgres") -> str:
    from urllib.parse import quote_plus
    user = quote_plus(settings.pg_user)
    password = quote_plus(settings.pg_password)
    return f"postgresql://{user}:{password}@{settings.pg_host}:{settings.pg_port}/{database}"


def ensure_schema(settings: Settings) -> None:
    if not settings.pg_database.replace("_", "").isalnum():
        raise ValueError(f"Unsupported PostgreSQL database name: {settings.pg_database}")
    with psycopg.connect(admin_dsn(settings), autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (settings.pg_database,))
            if cur.fetchone() is None:
                cur.execute(f'CREATE DATABASE "{settings.pg_database}"')
    with psycopg.connect(settings.pg_dsn, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("CREATE EXTENSION IF NOT EXISTS vector")
        register_vector(conn)
        with conn.cursor() as cur:
            for stmt in schema_statements(settings.embedding_dim):
                cur.execute(stmt)


def connect_pg(settings: Settings, *, autocommit: bool = False) -> psycopg.Connection:
    conn = psycopg.connect(settings.pg_dsn, autocommit=autocommit, row_factory=dict_row)
    register_vector(conn)
    return conn


@contextmanager
def pg_transaction(settings: Settings):
    with connect_pg(settings, autocommit=False) as conn:
        with conn.cursor() as cur:
            yield cur
        conn.commit()


async def _configure_async_conn(conn: psycopg.AsyncConnection) -> None:
    await register_vector_async(conn)


async def create_pg_pool(settings: Settings, *, min_size: int = 1, max_size: int = 10) -> AsyncConnectionPool:
    pool = AsyncConnectionPool(
        conninfo=settings.pg_dsn,
        min_size=min_size,
        max_size=max_size,
        open=False,
        configure=_configure_async_conn,
        kwargs={"autocommit": True, "row_factory": dict_row},
    )
    await pool.open()
    return pool


def jsonb(value: Any) -> Jsonb:
    return Jsonb(value)


def decode_json(value: Any, default: Any = None) -> Any:
    if value is None:
        return default
    if isinstance(value, str):
        return json.loads(value)
    return value
