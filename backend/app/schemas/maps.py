"""Normalized map values shared by providers and planning services.

定义高德 MCP 与离线 MySQL 样例共同输出的标准化地图值对象（坐标、检索命中、详情、通勤耗时）。
"""

from dataclasses import dataclass
from typing import Literal

TransportMode = Literal["driving", "walking", "transit"]


@dataclass(frozen=True)
class Coordinate:
    """GCJ-02 经纬度坐标，支持与高德 `lng,lat` 字符串互转。"""

    lng: float
    lat: float

    def __post_init__(self):
        if not (-180 <= self.lng <= 180 and -90 <= self.lat <= 90):
            raise ValueError("Coordinate is out of range")

    @classmethod
    def from_amap(cls, value: str) -> "Coordinate":
        """将高德返回的 `"经度,纬度"` 文本解析为 Coordinate。"""
        lng, lat = value.split(",")
        return cls(float(lng), float(lat))

    def to_amap(self) -> str:
        """格式化为高德 API 要求的 6 位小数坐标串。"""
        return f"{self.lng:.6f},{self.lat:.6f}"


@dataclass(frozen=True)
class PoiHit:
    """地点关键词搜索或周边搜索的轻量命中条目（不含坐标，需详情接口补全）。"""

    poi_id: str
    name: str
    address: str
    source: str


@dataclass(frozen=True)
class PoiDetails:
    """地点详情查询结果（含精确坐标、城市与原始营业时间文本）。"""

    poi_id: str
    name: str
    address: str
    city: str
    coordinate: Coordinate
    opening_hours_text: str | None
    source: str


@dataclass(frozen=True)
class TravelTime:
    """单条有向路段的距离（米）与通勤耗时（秒）。"""

    distance_m: int
    duration_s: int
    source: str
