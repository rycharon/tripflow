"""Local sandbox products used for reproducible booking demonstrations."""

from backend.app.schemas.bookings import Product


PRODUCTS = {
    item.id: item for item in (
        Product(id="demo-hotel", name="演示酒店标准间（1 晚）", kind="lodging",
                unit_price_fen=29_900, capacity_per_date=4),
        Product(id="demo-rail", name="演示跨城车票（单程）", kind="transport",
                unit_price_fen=8_900, capacity_per_date=8),
        Product(id="demo-ticket", name="演示景点门票（单人）", kind="attraction",
                unit_price_fen=3_500, capacity_per_date=10),
    )
}
