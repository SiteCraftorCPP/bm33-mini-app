import httpx
import pytest

from app.integrations.moysklad import MoySklad, stock_deltas


def test_stock_row_matches_external_code_not_href_query() -> None:
    from app.integrations.moysklad import stock_row_code

    code = stock_row_code(
        {
            "externalCode": "variant-abc",
            "meta": {"href": "https://api.moysklad.ru/api/remap/1.2/entity/product/x?expand=supplier"},
            "quantity": 8564,
        },
        {},
    )
    assert code == "variant-abc"


def test_lot_price_uses_buy_price() -> None:
    from app.integrations.moysklad import lot_price

    assert lot_price({"buyPrice": {"value": 380000}}) == 380000
    assert lot_price({}) == 0


def test_stock_deltas() -> None:
    enters, losses = stock_deltas({"a": 2, "b": 5}, {"a": 4, "b": 1, "c": 3})
    assert enters == {"a": 2, "c": 3}
    assert losses == {"b": 4}


@pytest.mark.asyncio
async def test_push_order_creates_counterparty_and_documents() -> None:
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        path = request.url.path
        if path.endswith("/entity/organization"):
            return httpx.Response(200, json={"rows": [{"meta": {"href": "org"}, "id": "org"}], "meta": {"size": 1}})
        if path.endswith("/entity/store"):
            return httpx.Response(200, json={"rows": [{"meta": {"href": "store"}, "id": "store"}], "meta": {"size": 1}})
        if path.endswith("/context/companysettings"):
            return httpx.Response(200, json={"priceTypes": [{"meta": {"href": "price"}, "id": "price"}]})
        if path.endswith("/entity/currency"):
            return httpx.Response(
                200,
                json={"rows": [{"meta": {"href": "rub"}, "isoCode": "RUB"}], "meta": {"size": 1}},
            )
        if path.endswith("/entity/productfolder") and request.method == "GET":
            return httpx.Response(200, json={"rows": [], "meta": {"size": 0}})
        if path.endswith("/entity/product") and request.method == "GET":
            return httpx.Response(200, json={"rows": [], "meta": {"size": 0}})
        if path.endswith("/entity/product") and request.method == "POST":
            return httpx.Response(
                200,
                json=[{"id": "p1", "externalCode": "var-1", "meta": {"href": "product/p1"}}],
            )
        if path.endswith("/entity/counterparty") and request.method == "GET":
            return httpx.Response(200, json={"rows": [], "meta": {"size": 0}})
        if path.endswith("/entity/counterparty") and request.method == "POST":
            return httpx.Response(200, json={"id": "c1", "meta": {"href": "counterparty/c1"}})
        if "customerorder" in path and request.method == "GET":
            return httpx.Response(200, json={"rows": [], "meta": {"size": 0}})
        if path.endswith("/entity/customerorder") and request.method == "POST":
            return httpx.Response(200, json={"id": "o1", "meta": {"href": "customerorder/o1"}})
        if "demand" in path and request.method == "GET":
            return httpx.Response(200, json={"rows": [], "meta": {"size": 0}})
        if path.endswith("/entity/demand") and request.method == "POST":
            return httpx.Response(200, json={"id": "d1", "meta": {"href": "demand/d1"}})
        return httpx.Response(500, json={"error": path})

    class Item:
        variant_id = "var-1"
        product_name = "Catalyst"
        variant_label = "70 / P92 / L"
        quantity = 1
        unit_price = 10000

    class Order:
        id = 7
        customer_name = "Иван"
        phone = "+79990001122"
        telegram_user_id = 1
        telegram_username = "ivan"
        city = "Москва"
        delivery = "СДЭК"
        comment = ""
        promo_code = ""
        discount = 0
        items = [Item()]

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http:
        async with MoySklad("token", client=http) as api:
            order_id, demand_id = await api.push_order(Order())
    assert order_id == "o1"
    assert demand_id == "d1"
    assert ("POST", "/api/remap/1.2/entity/customerorder") in calls
    assert ("POST", "/api/remap/1.2/entity/demand") in calls
