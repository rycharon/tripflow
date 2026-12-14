"""PostgreSQL test database helpers for TripFlow test suites."""

from dataclasses import replace
import json
from pathlib import Path

from backend.app.core.config import Settings
from backend.app.storage.pg import connect_pg, ensure_schema, ensure_windows_selector_loop, jsonb

ensure_windows_selector_loop()

RUNTIME_TABLES = (
    "session_messages",
    "user_memories",
    "user_preferences",
    "eval_traces",
    "checkpoints",
    "checkpoint_blobs",
    "checkpoint_writes",
)


def test_settings(**overrides) -> Settings:
    base = Settings.from_env()
    values = {"pg_database": "tripflow_test", "amap_key": "test-map-key",
        "model_url": "https://model.test/v1", "model_key": "test-model-key", "model_id": "test-model"}
    values.update(overrides)
    return replace(base, **values)


_seeded = set()


def ensure_test_catalog(settings=None):
    settings = settings or test_settings()
    if settings.pg_database != "tripflow_test":
        raise ValueError("Test data may only be seeded into tripflow_test")
    key = (settings.pg_host, settings.pg_port, settings.pg_database)
    if key in _seeded:
        return
    ensure_schema(settings)
    data = json.loads((Path(__file__).parent / "data" / "travel_catalog.json").read_text(encoding="utf-8"))
    with connect_pg(settings, autocommit=True) as conn:
        with conn.cursor() as cur:
            for city, catalog in data["catalogs"].items():
                cur.execute("INSERT INTO cities(city,metadata) VALUES (%s,%s) ON CONFLICT(city) DO UPDATE SET metadata=EXCLUDED.metadata",
                    (city, jsonb({k:v for k,v in catalog.items() if k != "pois"})))
                for order, poi in enumerate(catalog["pois"]):
                    cur.execute("""INSERT INTO pois(poi_id,city,name,address,lng,lat,aliases,exposure,visit_duration_min,
                        duration_source,location_source,location_url,interests,opening,sort_order)
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                        ON CONFLICT(poi_id) DO UPDATE SET opening=EXCLUDED.opening""",
                        (poi["poi_id"],city,poi["name"],poi["address"],poi["coordinate"]["lng"],poi["coordinate"]["lat"],
                         jsonb(poi["aliases"]),poi["exposure"],poi["visit_duration_min"],poi["duration_source"],
                         poi["location_source"],poi.get("location_url"),jsonb(poi["interests"]),jsonb(poi.get("opening")),order))
            for lodging in data["lodging"]:
                cur.execute("""INSERT INTO lodging_catalog(id,city,name,address,description,sort_order)
                    VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT(id) DO NOTHING""",
                    tuple(lodging[k] for k in ("id","city","name","address","description","sort_order")))
    _seeded.add(key)


def reset_runtime_tables(settings: Settings | None = None) -> Settings:
    target = settings or test_settings()
    if target.pg_database != "tripflow_test":
        raise ValueError("Test cleanup is restricted to tripflow_test")
    ensure_test_catalog(target)
    ensure_schema(target)
    with connect_pg(target, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_schema='public'"
            )
            existing = {row["table_name"] for row in cur.fetchall()}
            for table in RUNTIME_TABLES:
                if table in existing:
                    cur.execute(f'TRUNCATE TABLE "{table}"')
    return target


def clean_test_db(**overrides) -> Settings:
    return reset_runtime_tables(test_settings(**overrides))
