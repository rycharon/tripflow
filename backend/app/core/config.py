"""Application configuration loaded at startup."""

import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import dotenv_values


@dataclass(frozen=True)
class Settings:
    data_mode: str = "fixture"
    model_mode: str = "scripted"
    db_path: str = ".tripflow/checkpoints.sqlite3"
    step_limit: int = 5
    agent_step_limit: int = 24
    amap_key: str | None = field(default=None, repr=False)
    model_url: str | None = None
    model_key: str | None = field(default=None, repr=False)
    model_id: str | None = None
    direct: bool = False
    amap_js_key: str | None = field(default=None, repr=False)
    amap_js_service_host: str | None = None
    amap_js_security_code: str | None = field(default=None, repr=False)
    weather_interval: float = 900
    workflow_timeout: float = 90

    @classmethod
    def from_env(cls):
        path = Path(os.getenv("TRIPFLOW_ENV_FILE", ".env"))
        values = dotenv_values(path) if path.is_file() else {}

        def value(name, default=None):
            return os.getenv(name) or values.get(name) or default

        return cls(
            data_mode=value("TRIPFLOW_DATA_MODE", "fixture"),
            model_mode=value("TRIPFLOW_MODEL_MODE", "scripted"),
            db_path=value("TRIPFLOW_DB_PATH", ".tripflow/checkpoints.sqlite3"),
            step_limit=int(value("TRIPFLOW_STEP_LIMIT", "5")),
            agent_step_limit=int(value("TRIPFLOW_AGENT_STEP_LIMIT", "24")),
            amap_key=value("AMAP_API_KEY"), model_url=value("LLM_BASE_URL"), model_key=value("LLM_API_KEY"),
            model_id=value("LLM_MODEL_ID"), direct=value("TRIPFLOW_DIRECT", "0") == "1",
            amap_js_key=value("TRIPFLOW_AMAP_JS_KEY"),
            amap_js_service_host=value("TRIPFLOW_AMAP_JS_SERVICE_HOST"),
            amap_js_security_code=value("TRIPFLOW_AMAP_JS_SECURITY_CODE"),
            weather_interval=float(value("TRIPFLOW_WEATHER_INTERVAL", "900")),
            workflow_timeout=float(value("TRIPFLOW_WORKFLOW_TIMEOUT", "90")),
        )

    def validate(self):
        if self.data_mode not in ("live", "fixture") or self.model_mode not in ("live", "scripted"):
            raise ValueError("Invalid TripFlow data or model mode")
        if self.step_limit < 1 or self.agent_step_limit < 1:
            raise ValueError("TripFlow step limits must be positive")
        if not 0 < self.weather_interval < float("inf") or not 0 < self.workflow_timeout < float("inf"):
            raise ValueError("TripFlow timing configuration must be finite and positive")
        if self.data_mode == "live" and not self.amap_key:
            raise ValueError("AMAP_API_KEY is required for live data")
        if self.model_mode == "live" and not all((self.model_url, self.model_key, self.model_id)):
            raise ValueError("LLM_BASE_URL, LLM_API_KEY and LLM_MODEL_ID are required for the live model")
        if self.amap_js_key and self.amap_js_service_host:
            proxy = urlsplit(self.amap_js_service_host)
            if (not proxy.hostname or proxy.scheme not in ("http", "https")
                    or proxy.username or proxy.password or proxy.query or proxy.fragment
                    or proxy.path.rstrip("/") != "/_AMapService"):
                raise ValueError("Use an Amap JS proxy URL ending in /_AMapService")
