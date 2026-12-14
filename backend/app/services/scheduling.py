"""Shared scheduling facts; production proposal validation lives in validation.py.

The historical search oracle lives only in the test directory.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date

from backend.app.schemas.trips import CatalogPoi, DayConstraints, OpenHours
from backend.app.integrations.amap import TravelTime

MAX_STOPS_PER_DAY = 4
TravelMatrix = Mapping[tuple[str, str], TravelTime]


@dataclass(frozen=True)
class Visit:
    poi: CatalogPoi
    hours: tuple[OpenHours, ...]
    opening_source: str


@dataclass(frozen=True)
class DayProblem:
    index: int
    date: date
    constraints: DayConstraints
    visits: Mapping[str, Visit]
