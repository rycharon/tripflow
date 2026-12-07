"""Travel lookups and local sandbox reservations."""

from datetime import UTC, date as TravelDate, datetime
from functools import lru_cache
from math import ceil
from typing import Annotated, Literal
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field

from .state import CatalogPoi, City, normalize_city
from .tools.amap import Coordinate, MapToolError
from .tools.fixture import load_city_catalog
from .travel_sandbox import (
    PRODUCTS,
    AmountConfirmation,
    Booking,
    BookingAction,
    BookingRequest,
    BookingStore,
    Product,
    SandboxConflict,
)


router = APIRouter(prefix="/api/travel-services", tags=["travel-services"])

AMAP = "高德地图"
RAIL = "https://kyfw.12306.cn/otn/view/queryPublicIndex.html"
RAIL_GUIDE = "https://kyfw.12306.cn/mormhweb/zxdt/202304/t20230415_39211.html"
SUZHOU_MUSEUM = "https://visitsz.wglj.suzhou.com.cn/venue-detail.aspx?Id=37"
SUZHOU_GARDEN_PRICES = "https://ylj.suzhou.gov.cn/szsylj/mpjg/202001/39bba6fde81849fdb6f907dcdf7b9c05.shtml"
REVIEW_DATE = "2026-12-03"

AREA_HOTELS = {
    "南京": (
        ("2100054", "全季南京新街口酒店", "秦淮区淮海路50号", "新街口商圈，方便地铁换乘。"),
        ("8000355", "怡莱南京夫子庙张府园酒店", "秦淮区中山南路344号", "张府园地铁站附近，方便前往夫子庙。"),
    ),
    "苏州": (
        ("8000424", "全季苏州观前街乐桥地铁站酒店", "姑苏区人民路1168号", "乐桥地铁站附近，方便游览观前街。"),
        ("2150085", "漫心苏州观前街酒店", "姑苏区大井巷9号", "观前街商圈，适合作为古城游览起点。"),
    ),
}

TRANSPORT_ANCHORS = {
    "南京": ("南京博物院", Coordinate(118.825064, 32.040802), "https://www.amap.com/place/B001907TGR"),
    "苏州": ("苏州博物馆（本馆）", Coordinate(120.627856, 31.322948), "https://www.amap.com/place/B020001285"),
}


class Source(BaseModel):
    kind: Literal["official_reference", "live_map", "map_reference"]
    name: str
    url: str
    checked_on: str | None = None
    retrieved_at: datetime | None = None


class Link(BaseModel):
    label: str
    url: str


class Price(BaseModel):
    status: Literal["unknown", "published"] = "unknown"
    amount_fen: int | None = None
    range_fen: tuple[int, int] | None = None
    currency: Literal["CNY"] = "CNY"
    source: str | None = None
    scope: str | None = None


class Availability(BaseModel):
    status: Literal["unknown"] = "unknown"
    source: str | None = None


class Option(BaseModel):
    id: str
    name: str
    description: str
    address: str | None = None
    opening_hours: str | None = None
    opening_status: Literal["official_schedule", "map_unverified", "unknown"] = "unknown"
    regular_open_on_date: bool | None = None
    duration_min: int | None = None
    distance_km: float | None = None
    price: Price = Field(default_factory=Price)
    availability: Availability = Field(default_factory=Availability)
    sources: list[Source] = Field(default_factory=list)
    links: list[Link] = Field(default_factory=list)


class Results(BaseModel):
    data_mode: Literal["fixture", "live"]
    status: Literal["ok", "partial", "no_results", "upstream_unavailable"]
    date: TravelDate | None = None
    options: list[Option]
    notes: list[str]
    links: list[Link] = Field(default_factory=list)


class Catalog(BaseModel):
    mode: Literal["sandbox"] = "sandbox"
    products: list[Product]


def error(status, code, message):
    from .main import ApiError

    return ApiError(status, code, message)


def city_name(value: str) -> City:
    city = normalize_city(value)
    if city is None:
        raise error(422, "UNSUPPORTED_CITY", "当前可查询南京和苏州。")
    return city


def official(name: str, url: str, checked_on: str | None = REVIEW_DATE) -> Source:
    return Source(kind="official_reference", name=name, url=url, checked_on=checked_on)


def map_search(city: str, keyword: str) -> Link:
    return Link(label="打开高德地图查询", url="https://uri.amap.com/search?" + urlencode({
        "keyword": keyword, "city": city, "src": "TripFlow", "callnative": "0",
    }))


def map_poi(poi_id: str) -> Source:
    return Source(kind="live_map", name=AMAP, url=f"https://www.amap.com/place/{quote(poi_id, safe='')}",
                  retrieved_at=datetime.now(UTC))


def data_mode(request: Request) -> Literal["fixture", "live"]:
    return request.app.state.sessions.settings.data_mode


def map_tools(request: Request):
    from .main import maps_for

    injected = getattr(request.app.state, "travel_services_tools", None)
    return injected or maps_for(request.app.state.sessions.settings)


Area = Annotated[str, Query(max_length=40)]
CityQuery = Annotated[str, Query(max_length=12)]


@router.get("/lodging")
async def lodging(request: Request, city: CityQuery = "南京", area: Area = "", date: TravelDate | None = None) -> Results:
    city, area = city_name(city), area.strip()
    mode = data_mode(request)
    options = []
    for hotel_id, name, address, description in AREA_HOTELS[city]:
        if area and area not in f"{name}{address}{description}":
            continue
        url = f"https://m.huazhu.com/Hotel/Detail/{hotel_id}"
        options.append(Option(
            id=hotel_id, name=name, address=address, description=description,
            sources=[official("华住酒店官方门店页", url)],
            links=[Link(label="酒店官方查询", url=url)],
        ))

    link = map_search(city, f"{area}酒店")
    notes = ["价格和房态随入住日期、房型变化，请在门店官方渠道核实。"]
    status = "ok" if options else "no_results"
    if mode == "live":
        try:
            async with map_tools(request)() as tools:
                hits = await tools.lookup_poi(f"{area}酒店", city)
            for hit in hits:
                if "酒店" not in hit.name and not any(word in hit.name for word in ("宾馆", "民宿", "客栈")):
                    continue
                # The official option already links directly to the merchant where available.
                if any(option.name in hit.name or hit.name in option.name for option in options):
                    continue
                source = map_poi(hit.poi_id)
                options.append(Option(id=hit.poi_id, name=hit.name, address=hit.address,
                                      description="高德地点搜索结果，可查门店联系方式。", sources=[source],
                                      links=[Link(label="高德门店页", url=source.url)]))
                if len(options) == 5:
                    break
            status = "ok" if options else "no_results"
        except MapToolError:
            status = "partial" if options else "upstream_unavailable"
            notes.append("高德地点查询暂不可用。")
    if mode == "fixture" and not options:
        notes.append("本地参考目录没有匹配的商圈，可用高德入口查看。")
    return Results(data_mode=mode, status=status, date=date, options=options, notes=notes, links=[link])


@router.get("/transport")
async def transport(request: Request, origin: CityQuery = "南京", destination: CityQuery = "苏州",
                    date: TravelDate | None = None) -> Results:
    origin, destination = city_name(origin), city_name(destination)
    if origin == destination:
        raise error(422, "IDENTICAL_CITIES", "请为跨城交通选择不同的出发地和目的地。")
    mode = data_mode(request)
    options = [
        Option(id="intercity-rail", name=f"城际铁路 · {origin}站 → {destination}站",
               description="可优先按中心城区车站查询。车次、发车时间、票价和余票由 12306 按日期提供。",
               sources=[official("12306 沪宁城际公告", RAIL_GUIDE)], links=[Link(label="查车次与余票", url=RAIL)]),
        Option(id="high-speed-rail", name="高铁 · 南京南站与苏州北站", description=(
            f"查询 {origin + ('南站' if origin == '南京' else '北站')} → "
            f"{destination + ('南站' if destination == '南京' else '北站')}。比较候选车次时计入两端接驳。"
        ), sources=[official("12306 车站服务", "https://mobile.12306.cn/weixin/resources/weixin/lounge.html")],
               links=[Link(label="查车次与余票", url=RAIL)]),
    ]
    origin_name, start, start_source = TRANSPORT_ANCHORS[origin]
    destination_name, finish, finish_source = TRANSPORT_ANCHORS[destination]
    route_url = "https://uri.amap.com/navigation?" + urlencode({
        "from": f"{start.to_amap()},{origin_name}", "to": f"{finish.to_amap()},{destination_name}",
        "mode": "car", "src": "TripFlow", "callnative": "0",
    })
    driving = Option(
        id="driving", name=f"驾车 · {origin_name} → {destination_name}",
        description="以市区地标作起终点参考。耗时受实时路况影响，油费和过路费待核实。",
        sources=[Source(kind="map_reference", name=AMAP, url=url, checked_on=REVIEW_DATE)
                 for url in (start_source, finish_source)],
        links=[Link(label="打开高德驾车路线", url=route_url)],
    )
    notes = ["铁路方案为查票建议，实际班次、时刻与价格请在 12306 按日期核实。"]
    status = "ok"
    if mode == "live":
        try:
            async with map_tools(request)() as tools:
                leg = (await tools.get_travel_times({"origin": start}, finish))["origin"]
            driving.duration_min = ceil(leg.duration_s / 60)
            driving.distance_km = round(leg.distance_m / 1000, 1)
            driving.sources.append(Source(kind="live_map", name=AMAP, url=route_url, retrieved_at=datetime.now(UTC)))
        except MapToolError:
            status = "partial"
            notes.append("高德实时驾车耗时暂不可用，可从路线入口查询。")
    else:
        notes.append("离线模式下可查看路线入口。预计驾车耗时由实时高德路线提供。")
    return Results(data_mode=mode, status=status, date=date, options=[*options, driving], notes=notes)


@lru_cache(maxsize=2)
def venue_catalog(city: City) -> tuple[CatalogPoi, ...]:
    return tuple(CatalogPoi.model_validate(poi) for poi in load_city_catalog(city)["pois"])


VENUE_PRICES = {
    "B001907TGR": (0, "基本陈列免费，临时展演可能另收费。", "https://www.njmuseum.org.cn/es/visitIndex"),
    "B00190B8ZD": (2500, "文旅局公布的二进区域成人票参考价。",
                   "https://wlj.nanjing.gov.cn/whcg/bwg/njsbwg/201807/t20180731_1078652.html"),
    "B00190536A": (3000, "文旅局公布的白天成人参观参考价，夜场另计。",
                   "https://wlj.nanjing.gov.cn/whcg/bwg/njstptglsbwg/"),
    "B020001285": (0, "本馆免费，需按当日规则预约。", SUZHOU_MUSEUM),
}

SUZHOU_SEASONAL_FEES = {
    "B020001R2Q": (7000, 8000),
    "B020001B0C": (3000, 4000),
    "B02000IUPA": (3000, 4000),
    "B020001IYY": (1500, 2000),
    "B02000IFFA": (4500, 5500),
}
GARDEN_PEAK_MONTHS = (4, 5, 7, 8, 9, 10)


def venue_option(poi: CatalogPoi, date: TravelDate | None) -> Option:
    option = Option(
        id=poi.poi_id, name=poi.name, address=poi.address, description="节假日及临时调整请核对场馆最新公告。",
    )
    if opening := poi.opening:
        windows = [window for window in opening.windows if date is None or window.applies(date)]
        weekly = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
        entries = []
        for window in windows:
            days = "、".join(weekly[day - 1] for day in window.days)
            hours = f"{days} {window.opens}–{window.closes}"
            if date is None and window.season:
                hours = f"{window.season.from_mmdd} 至 {window.season.until_mmdd} {hours}"
            if window.last_entry:
                hours += f"（{window.last_entry} 停止入场）"
            entries.append(hours)
        if date is None and opening.closed_weekdays:
            entries.append("、".join(weekly[day - 1] for day in opening.closed_weekdays) + "通常闭馆")
        option.opening_hours = "；".join(entries) or "常规闭馆"
        option.opening_status = "official_schedule"
        option.regular_open_on_date = bool(windows) if date else None
        option.sources.append(official("场馆或文旅主管部门公开信息", opening.source_url, opening.checked_on.isoformat()))
        option.links.append(Link(label="查场馆公开信息", url=opening.source_url))
    if (price := VENUE_PRICES.get(poi.poi_id)) is not None:
        amount, scope, price_url = price
        option.price = Price(status="published", amount_fen=amount, source="场馆或文旅主管部门", scope=scope)
        if not opening or price_url != opening.source_url:
            option.sources.append(official("公开票价来源", price_url))
            option.links.append(Link(label="查公开票价", url=price_url))
    if seasonal := SUZHOU_SEASONAL_FEES.get(poi.poi_id):
        low, high = seasonal
        amount = (high if date.month in GARDEN_PEAK_MONTHS else low) if date else None
        option.price = Price(status="published", amount_fen=amount, range_fen=seasonal, source="苏州市园林局",
                             scope="普通日场参考票价。旺季为 4、5、7、8、9、10 月，优惠及夜场另查。")
        option.sources.append(official("苏州市园林局门票价格", SUZHOU_GARDEN_PRICES))
        option.links.append(Link(label="查官方园林票价", url=SUZHOU_GARDEN_PRICES))
        option.links.append(Link(label="查园林预约指引", url="https://ylj.suzhou.gov.cn/szsylj/ryxz/nav_list.shtml"))
    return option


@router.get("/attractions")
async def attractions(request: Request, city: CityQuery = "南京", query: Area = "",
                      date: TravelDate | None = None) -> Results:
    city, query = city_name(city), query.strip()
    mode = data_mode(request)
    options = [venue_option(poi, date) for poi in venue_catalog(city)
               if not query or any(query in name for name in [poi.name, *poi.aliases])]
    link = map_search(city, query or "景点")
    notes = ["开放时段和票价来自已记录的公开参考。节假日、临时变更和可预约名额请核对场馆公告。"]
    status = "ok" if options else "no_results"
    if not options and query and mode == "live":
        try:
            async with map_tools(request)() as tools:
                hit = next((hit for hit in await tools.lookup_poi(query, city) if query in hit.name), None)
                if hit is not None:
                    details = await tools.get_poi_details(hit.poi_id)
                    if details.city.removesuffix("市") == city:
                        source = map_poi(hit.poi_id)
                        hours = details.opening_hours_text if isinstance(details.opening_hours_text, str) else None
                        options.append(Option(
                            id=hit.poi_id, name=details.name, address=details.address,
                            description="高德地点资料。开放时段和预约信息请向场馆核实。",
                            opening_hours=hours, opening_status="map_unverified" if hours else "unknown",
                            sources=[source], links=[Link(label="高德场馆页", url=source.url)],
                        ))
                        status = "ok"
        except MapToolError:
            status = "upstream_unavailable"
            notes.append("高德场馆查询暂不可用。")
    if not options and status == "no_results":
        notes.append("没有匹配的场馆资料，可尝试场馆全称或从高德入口查找。")
    return Results(data_mode=mode, status=status, date=date, options=options, notes=notes, links=[link])


async def sandbox_store(request: Request) -> BookingStore:
    settings = request.app.state.sessions.settings
    store = getattr(request.app.state, "travel_sandbox", None)
    if store is None:
        store = BookingStore(settings.db_path)
        request.app.state.travel_sandbox = store
    return store


Sandbox = Annotated[BookingStore, Depends(sandbox_store)]


@router.get("/sandbox/catalog")
def catalog() -> Catalog:
    return Catalog(products=list(PRODUCTS.values()))


@router.post("/sandbox/bookings", status_code=201)
def create_booking(body: BookingRequest, store: Sandbox) -> Booking:
    try:
        return store.create(body)
    except KeyError:
        raise error(404, "SANDBOX_PRODUCT_NOT_FOUND", "找不到该沙箱商品。") from None
    except SandboxConflict as conflict:
        raise error(409, conflict.code, str(conflict)) from None


@router.get("/sandbox/bookings/{booking_id}")
def get_booking(booking_id: str, store: Sandbox) -> Booking:
    try:
        return store.get(booking_id)
    except KeyError:
        raise error(404, "SANDBOX_BOOKING_NOT_FOUND", "找不到该沙箱订单。") from None


def transition(store: BookingStore, booking_id: str, action: BookingAction, total: int | None = None) -> Booking:
    try:
        return store.update(booking_id, action, total)
    except KeyError:
        raise error(404, "SANDBOX_BOOKING_NOT_FOUND", "找不到该沙箱订单。") from None
    except SandboxConflict as conflict:
        raise error(409, conflict.code, str(conflict)) from None


@router.post("/sandbox/bookings/{booking_id}/confirm")
def confirm_booking(booking_id: str, body: AmountConfirmation, store: Sandbox) -> Booking:
    return transition(store, booking_id, "confirm", body.confirmed_total_fen)


@router.post("/sandbox/bookings/{booking_id}/pay")
def pay_booking(booking_id: str, body: AmountConfirmation, store: Sandbox) -> Booking:
    return transition(store, booking_id, "pay", body.confirmed_total_fen)


@router.post("/sandbox/bookings/{booking_id}/cancel")
def cancel_booking(booking_id: str, store: Sandbox) -> Booking:
    return transition(store, booking_id, "cancel")
