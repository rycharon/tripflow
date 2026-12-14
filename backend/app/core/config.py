"""Application configuration loaded at startup."""

import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote_plus

from dotenv import dotenv_values


@dataclass(frozen=True)
class Settings:
    pg_host: str = "127.0.0.1"
    pg_port: int = 5432
    pg_user: str = "postgres"
    pg_password: str = field(default="", repr=False)
    pg_database: str = "tripflow"
    step_limit: int = 5
    agent_step_limit: int = 24
    amap_key: str | None = field(default=None, repr=False)
    model_url: str | None = None
    model_key: str | None = field(default=None, repr=False)
    model_id: str | None = None
    model_enable_thinking: bool = False
    embedding_url: str | None = None
    embedding_key: str | None = field(default=None, repr=False)
    embedding_model: str | None = None
    embedding_dim: int = 1536
    direct: bool = False
    workflow_timeout: float = 90
    context_budget_tokens: int = 20000
    context_output_reserve: int = 4096
    context_recent_messages: int = 6

    @property
    def pg_dsn(self) -> str:
        user = quote_plus(self.pg_user)
        password = quote_plus(self.pg_password)
        return f"postgresql://{user}:{password}@{self.pg_host}:{self.pg_port}/{self.pg_database}"

    @classmethod
    def from_env(cls, env_file: str | Path | None = None):
        path = Path(env_file or os.getenv("TRIPFLOW_ENV_FILE", ".env"))
        values = dotenv_values(path) if path.is_file() else {}

        def value(name, default=None):
            return os.getenv(name) or values.get(name) or default

        return cls(
            pg_host=value("TRIPFLOW_PG_HOST", "127.0.0.1"),
            pg_port=int(value("TRIPFLOW_PG_PORT", "5432")),
            pg_user=value("TRIPFLOW_PG_USER", "postgres"),
            pg_password=value("TRIPFLOW_PG_PASSWORD", ""),
            pg_database=value("TRIPFLOW_PG_DATABASE", "tripflow"),
            step_limit=int(value("TRIPFLOW_STEP_LIMIT", "5")),
            agent_step_limit=int(value("TRIPFLOW_AGENT_STEP_LIMIT", "24")),
            amap_key=value("AMAP_API_KEY"),
            model_url=value("LLM_BASE_URL"),
            model_key=value("LLM_API_KEY"),
            model_id=value("LLM_MODEL_ID"),
            model_enable_thinking=value("LLM_ENABLE_THINKING", "0") == "1",
            embedding_url=value("EMBEDDING_BASE_URL"),
            embedding_key=value("EMBEDDING_API_KEY"),
            embedding_model=value("EMBEDDING_MODEL_ID"),
            embedding_dim=int(value("TRIPFLOW_EMBEDDING_DIM", "1536")),
            direct=value("TRIPFLOW_DIRECT", "0") == "1",
            workflow_timeout=float(value("TRIPFLOW_WORKFLOW_TIMEOUT", "90")),
            context_budget_tokens=int(value("TRIPFLOW_CONTEXT_BUDGET", "20000")),
            context_output_reserve=int(value("TRIPFLOW_CONTEXT_OUTPUT_RESERVE", "4096")),
            context_recent_messages=int(value("TRIPFLOW_CONTEXT_RECENT_MESSAGES", "6")),
        )

    def validate(self):
        if not self.pg_host or not self.pg_user or not self.pg_database or not 1 <= self.pg_port <= 65535:
            raise ValueError("Invalid TripFlow PostgreSQL configuration")
        if self.step_limit < 1 or self.agent_step_limit < 1:
            raise ValueError("TripFlow step limits must be positive")
        if self.context_recent_messages < 1 or self.context_output_reserve < 1 or self.context_budget_tokens <= self.context_output_reserve + 512:
            raise ValueError("Invalid TripFlow context budget")
        if not 0 < self.workflow_timeout < float("inf"):
            raise ValueError("TripFlow workflow timeout must be finite and positive")
        if not self.amap_key:
            raise ValueError("AMAP_API_KEY is required for live data")
        if not all((self.model_url, self.model_key, self.model_id)):
            raise ValueError("LLM_BASE_URL, LLM_API_KEY and LLM_MODEL_ID are required for the live model")
