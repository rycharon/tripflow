"""Normalized map values shared by providers and planning services."""

from dataclasses import dataclass
from typing import Literal

TransportMode = Literal["driving", "walking", "transit"]


@dataclass(frozen=True)
class Coordinate:
    lng: float
    lat: float

    def __post_init__(self):
        if not (-180 <= self.lng <= 180 and -90 <= self.lat <= 90):
            raise ValueError("Coordinate is out of range")

    @classmethod
    def from_amap(cls, value: str) -> "Coordinate":
        lng, lat = value.split(",")
        return cls(float(lng), float(lat))

    def to_amap(self) -> str:
        return f"{self.lng:.6f},{self.lat:.6f}"


@dataclass(frozen=True)
class PoiHit:
    poi_id: str
    name: str
    address: str
    source: str


@dataclass(frozen=True)
class PoiDetails:
    poi_id: str
    name: str
    address: str
    city: str
    coordinate: Coordinate
    opening_hours_text: str | None
    source: str


@dataclass(frozen=True)
class TravelTime:
    distance_m: int
    duration_s: int
    source: str
