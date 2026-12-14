"""PostgreSQL-backed verified POI and lodging reference data."""

from __future__ import annotations

from typing import Any

from backend.app.core.config import Settings
from backend.app.schemas.trips import CatalogPoi, City
from backend.app.storage.pg import connect_pg, decode_json


class CatalogStore:
    def __init__(self, settings: Settings | None = None):
        self.settings = settings or Settings.from_env()

    def _query_all(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        with connect_pg(self.settings, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute(sql, params)
                return list(cur.fetchall())

    def _query_one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        with connect_pg(self.settings, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute(sql, params)
                return cur.fetchone()

    def city_catalog_payload(self, city: City) -> dict[str, Any]:
        city_row = self._query_one("SELECT metadata FROM cities WHERE city=%s", (city,))
        metadata = decode_json(city_row["metadata"], {}) if city_row else {"city": city}
        rows = self._query_all(
            """
            SELECT poi_id, name, address, lng, lat, aliases, exposure, visit_duration_min,
                   duration_source, location_source, location_url, interests, opening
            FROM pois
            WHERE city=%s
            ORDER BY sort_order ASC, poi_id ASC
            """,
            (city,),
        )
        pois = []
        for row in rows:
            item: dict[str, Any] = {
                "poi_id": row["poi_id"],
                "name": row["name"],
                "address": row["address"],
                "aliases": decode_json(row["aliases"], []),
                "coordinate": {"lng": row["lng"], "lat": row["lat"]},
                "exposure": row["exposure"],
                "visit_duration_min": row["visit_duration_min"],
                "duration_source": row["duration_source"],
                "location_source": row["location_source"],
                "interests": decode_json(row["interests"], []),
            }
            if row["location_url"]:
                item["location_url"] = row["location_url"]
            if row["opening"] is not None:
                item["opening"] = decode_json(row["opening"])
            pois.append(item)
        return {**metadata, "pois": pois}

    def city_catalog(self, city: City) -> list[CatalogPoi]:
        return [CatalogPoi.model_validate(item) for item in self.city_catalog_payload(city)["pois"]]

    def city_lodging_options(self, city: City, area: str = "") -> list[dict[str, str]]:
        rows = self._query_all(
            "SELECT id, name, address, description FROM lodging_catalog WHERE city=%s ORDER BY sort_order ASC, id ASC",
            (city,),
        )
        area = area.strip()
        return [
            dict(row) for row in rows
            if not area or area in f"{row['name']}{row['address']}{row['description']}"
        ]

    def search_pois(self, city: City, query: str = "", exposure: str | None = None, limit: int = 12) -> list[dict[str, Any]]:
        rows = self._query_all(
            """
            SELECT poi_id, city, name, address, lng, lat, aliases, exposure, visit_duration_min, interests, opening
            FROM pois
            WHERE city=%s
            ORDER BY sort_order ASC, poi_id ASC
            """,
            (city,),
        )
        q = query.strip().casefold()
        matches = []
        for row in rows:
            if exposure and row["exposure"] != exposure:
                continue
            aliases = decode_json(row["aliases"], [])
            interests = decode_json(row["interests"], [])
            haystack = " ".join([row["name"], row["address"], *aliases, *interests]).casefold()
            if q and q not in haystack:
                continue
            matches.append({
                "poi_id": row["poi_id"],
                "city": row["city"],
                "name": row["name"],
                "address": row["address"],
                "lng": row["lng"],
                "lat": row["lat"],
                "exposure": row["exposure"],
                "visit_duration_min": row["visit_duration_min"],
                "interests": interests,
                "has_verified_opening": row["opening"] is not None,
            })
            if len(matches) >= limit:
                break
        return matches

    def get_poi(self, poi_id: str) -> dict[str, Any] | None:
        row = self._query_one(
            """
            SELECT poi_id, city, name, address, lng, lat, aliases, exposure, visit_duration_min, interests, opening
            FROM pois WHERE poi_id=%s
            """,
            (poi_id,),
        )
        if row is None:
            return None
        return {
            "poi_id": row["poi_id"],
            "city": row["city"],
            "name": row["name"],
            "address": row["address"],
            "lng": row["lng"],
            "lat": row["lat"],
            "aliases": decode_json(row["aliases"], []),
            "exposure": row["exposure"],
            "visit_duration_min": row["visit_duration_min"],
            "interests": decode_json(row["interests"], []),
            "opening": decode_json(row["opening"]),
        }


def load_city_catalog(city: City, settings: Settings | None = None) -> dict[str, Any]:
    """Load curated opening windows and sources, independent of map/model providers."""
    return CatalogStore(settings).city_catalog_payload(city)
