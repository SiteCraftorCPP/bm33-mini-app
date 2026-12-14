from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.models import Order, Variant

log = logging.getLogger("ches-hockey.moysklad")

API = "https://api.moysklad.ru/api/remap/1.2"


class MoySkladError(RuntimeError):
    pass


def lot_price(product: dict[str, Any]) -> int:
    """Себестоимость партии в копейках: закупочная цена карточки товара."""
    return int(((product.get("buyPrice") or {}).get("value") or 0))


def stock_row_code(row: dict[str, Any], by_href: dict[str, str]) -> str:
    code = str(row.get("externalCode") or row.get("article") or "")
    if code:
        return code
    href = str((row.get("meta") or {}).get("href") or "").split("?", 1)[0]
    return by_href.get(href, "")


def stock_deltas(current: dict[str, int], target: dict[str, int]) -> tuple[dict[str, int], dict[str, int]]:
    """Return (enter, loss) quantities so MoySklad physical stock matches the sheet."""
    enters: dict[str, int] = {}
    losses: dict[str, int] = {}
    for key, want in target.items():
        have = current.get(key, 0)
        if want > have:
            enters[key] = want - have
        elif have > want:
            losses[key] = have - want
    return enters, losses


@dataclass
class _Refs:
    organization: dict[str, Any]
    store: dict[str, Any]
    price_type: dict[str, Any]
    currency: dict[str, Any]


class MoySklad:
    def __init__(self, token: str, client: httpx.AsyncClient | None = None) -> None:
        self.token = token.strip()
        self._client = client
        self._owns_client = client is None
        self._refs: _Refs | None = None
        self._products: dict[str, dict[str, Any]] | None = None

    async def __aenter__(self) -> MoySklad:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=60.0)
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()

    async def _request(self, method: str, path: str, *, json: Any = None, params: dict | None = None) -> Any:
        assert self._client is not None
        response = None
        for attempt in range(6):
            response = await self._client.request(
                method,
                f"{API}{path}",
                headers={
                    "Authorization": f"Bearer {self.token}",
                    "Accept-Encoding": "gzip",
                    "Content-Type": "application/json",
                },
                json=json,
                params=params,
            )
            if response.status_code != 429:
                break
            await asyncio.sleep(min(3 * (attempt + 1), 15))
        if method in {"POST", "PUT", "DELETE"}:
            await asyncio.sleep(0.2)
        assert response is not None
        if response.status_code >= 400:
            raise MoySkladError(f"{method} {path} → {response.status_code}: {response.text[:500]}")
        if response.status_code == 204 or not response.content:
            return None
        return response.json()

    async def _paged(self, path: str, params: dict | None = None) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        offset = 0
        while True:
            query = dict(params or {})
            query.update({"limit": 1000, "offset": offset})
            payload = await self._request("GET", path, params=query)
            chunk = payload.get("rows") or []
            rows.extend(chunk)
            size = int((payload.get("meta") or {}).get("size") or len(rows))
            offset += len(chunk)
            if not chunk or offset >= size:
                return rows

    async def refs(self) -> _Refs:
        if self._refs is not None:
            return self._refs
        organizations = await self._paged("/entity/organization")
        stores = await self._paged("/entity/store")
        if not organizations or not stores:
            raise MoySkladError("В МойСклад нет организации или склада")
        settings = await self._request("GET", "/context/companysettings")
        price_types = settings.get("priceTypes") or []
        if not price_types:
            raise MoySkladError("В МойСклад нет типа цены")
        currencies = await self._paged("/entity/currency")
        currency = next((row for row in currencies if row.get("isoCode") == "RUB"), None)
        if currency is None and currencies:
            currency = currencies[0]
        if currency is None:
            raise MoySkladError("В МойСклад нет валюты")
        self._refs = _Refs(organizations[0], stores[0], price_types[0], currency)
        return self._refs

    async def products_by_external_code(self) -> dict[str, dict[str, Any]]:
        if self._products is None:
            rows = await self._paged("/entity/product")
            self._products = {
                str(row.get("externalCode") or ""): row
                for row in rows
                if row.get("externalCode")
            }
        return self._products

    def _sale_price(self, rubles: int) -> dict[str, Any]:
        assert self._refs is not None
        return {
            "value": int(rubles) * 100,
            "currency": {"meta": self._refs.currency["meta"]},
            "priceType": {"meta": self._refs.price_type["meta"]},
        }

    async def ensure_folders(self, names: list[str]) -> dict[str, dict[str, Any]]:
        existing = {str(row.get("name") or ""): row for row in await self._paged("/entity/productfolder")}
        for name in names:
            if not name or name in existing:
                continue
            existing[name] = await self._request("POST", "/entity/productfolder", json={"name": name})
        return existing

    async def ensure_products(self, specs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        await self.refs()
        folders = await self.ensure_folders([str(spec.get("category") or "") for spec in specs])
        existing = await self.products_by_external_code()
        to_create: list[dict[str, Any]] = []
        for spec in specs:
            code = spec["externalCode"]
            current = existing.get(code)
            body = {
                "name": spec["name"][:255],
                "externalCode": code,
                "article": code[:255],
                "description": spec.get("description") or "",
                "salePrices": [self._sale_price(spec["price"])],
            }
            folder = folders.get(str(spec.get("category") or ""))
            if folder is not None:
                body["productFolder"] = {"meta": folder["meta"]}
            if current is None:
                to_create.append(body)
                continue
            current_price = 0
            for price in current.get("salePrices") or []:
                if (price.get("priceType") or {}).get("id") == self._refs.price_type.get("id") or not current_price:
                    current_price = int(price.get("value") or 0)
            folder_name = str(spec.get("category") or "")
            if (
                current.get("name") != body["name"]
                or current_price != body["salePrices"][0]["value"]
                or (folder_name and current.get("pathName") != folder_name)
            ):
                updated = await self._request("PUT", f"/entity/product/{current['id']}", json=body)
                existing[code] = updated
        for start in range(0, len(to_create), 100):
            created = await self._request("POST", "/entity/product", json=to_create[start : start + 100])
            rows = created if isinstance(created, list) else [created]
            for row in rows:
                existing[str(row["externalCode"])] = row
        self._products = existing
        return existing

    async def quantities_by_external_code(self) -> dict[str, int]:
        refs = await self.refs()
        products = await self.products_by_external_code()
        by_href = {row["meta"]["href"].split("?", 1)[0]: code for code, row in products.items()}
        store_href = refs.store["meta"]["href"]
        rows = await self._paged("/report/stock/all", params={"filter": f"store={store_href}"})
        quantities: dict[str, int] = {}
        for row in rows:
            code = stock_row_code(row, by_href)
            if code not in products:
                continue
            quantities[code] = int(float(row.get("quantity") or 0))
        return quantities

    async def _stock_doc(self, path: str, quantities: dict[str, int]) -> None:
        if not quantities:
            return
        refs = await self.refs()
        products = await self.products_by_external_code()
        positions = []
        for code, quantity in quantities.items():
            product = products.get(code)
            if product is None or quantity <= 0:
                continue
            positions.append(
                {
                    "quantity": quantity,
                    "price": lot_price(product),
                    "assortment": {"meta": product["meta"]},
                }
            )
        for start in range(0, len(positions), 100):
            await self._request(
                "POST",
                path,
                json={
                    "organization": {"meta": refs.organization["meta"]},
                    "store": {"meta": refs.store["meta"]},
                    "description": "Ches Hockey Mini App",
                    "positions": positions[start : start + 100],
                },
            )

    async def apply_stock(self, target: dict[str, int]) -> None:
        current = await self.quantities_by_external_code()
        enters, losses = stock_deltas(current, target)
        await self._stock_doc("/entity/enter", enters)
        await self._stock_doc("/entity/loss", losses)

    async def _find_counterparty(self, phone: str) -> dict[str, Any] | None:
        digits = "".join(ch for ch in phone if ch.isdigit())
        for probe in (phone, digits, f"+{digits}" if digits else phone):
            if not probe:
                continue
            rows = await self._paged(
                "/entity/counterparty",
                params={"filter": f"phone={probe}", "limit": 1},
            )
            if rows:
                return rows[0]
        if digits:
            rows = await self._paged("/entity/counterparty", params={"search": digits, "limit": 5})
            for row in rows:
                if digits in "".join(ch for ch in str(row.get("phone") or "") if ch.isdigit()):
                    return row
        return None

    async def ensure_counterparty(self, *, name: str, phone: str, telegram: str) -> dict[str, Any]:
        found = await self._find_counterparty(phone)
        if found is not None:
            return found
        return await self._request(
            "POST",
            "/entity/counterparty",
            json={
                "name": name[:255] or phone,
                "phone": phone,
                "description": telegram,
            },
        )

    async def _find_by_external(self, path: str, external_code: str) -> dict[str, Any] | None:
        encoded = quote(external_code, safe="")
        payload = await self._request("GET", f"{path}?filter=externalCode={encoded}&limit=1")
        rows = payload.get("rows") or []
        return rows[0] if rows else None

    def _positions(self, order: Order, products: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
        subtotal = sum(item.unit_price * item.quantity for item in order.items)
        discount_pct = 0.0
        if subtotal > 0 and order.discount > 0:
            discount_pct = min(100.0, round(order.discount * 100 / subtotal, 2))
        positions = []
        for item in order.items:
            product = products.get(item.variant_id)
            if product is None:
                raise MoySkladError(f"В МойСклад нет товара {item.product_name} ({item.variant_id})")
            positions.append(
                {
                    "quantity": item.quantity,
                    "price": int(item.unit_price) * 100,
                    "discount": discount_pct,
                    "assortment": {"meta": product["meta"]},
                }
            )
        return positions

    def _order_description(self, order: Order) -> str:
        username = f"@{order.telegram_username}" if order.telegram_username else ""
        lines = [
            f"Mini App заказ №{order.id}",
            f"Телефон: {order.phone}",
            f"Город: {order.city}",
            f"Доставка: {order.delivery}",
            f"Telegram: {username} id {order.telegram_user_id}",
        ]
        if order.comment:
            lines.append(f"Комментарий: {order.comment}")
        if order.promo_code:
            lines.append(f"Промокод: {order.promo_code}, скидка {order.discount} ₽")
        lines.append("Накладную СДЭК создавайте в этом заказе.")
        return "\n".join(lines)

    async def push_order(self, order: Order) -> tuple[str, str]:
        refs = await self.refs()
        products = await self.ensure_products(
            [
                {
                    "externalCode": item.variant_id,
                    "name": f"{item.product_name} / {item.variant_label}",
                    "price": item.unit_price,
                    "description": "Заказ Mini App",
                }
                for item in order.items
            ]
        )
        agent = await self.ensure_counterparty(
            name=order.customer_name,
            phone=order.phone,
            telegram=f"telegram {order.telegram_user_id} @{order.telegram_username}",
        )
        external = f"miniapp-{order.id}"
        body = {
            "name": str(order.id),
            "externalCode": external,
            "description": self._order_description(order),
            "organization": {"meta": refs.organization["meta"]},
            "agent": {"meta": agent["meta"]},
            "store": {"meta": refs.store["meta"]},
            "positions": self._positions(order, products),
        }
        existing = await self._find_by_external("/entity/customerorder", external)
        if existing is None:
            document = await self._request("POST", "/entity/customerorder", json=body)
        else:
            document = await self._request("PUT", f"/entity/customerorder/{existing['id']}", json=body)
        demand_code = f"miniapp-demand-{order.id}"
        demand_body = {
            "name": f"отгрузка {order.id}",
            "externalCode": demand_code,
            "description": self._order_description(order),
            "organization": {"meta": refs.organization["meta"]},
            "agent": {"meta": agent["meta"]},
            "store": {"meta": refs.store["meta"]},
            "customerOrder": {"meta": document["meta"]},
            "positions": self._positions(order, products),
        }
        existing_demand = await self._find_by_external("/entity/demand", demand_code)
        if existing_demand is None:
            demand = await self._request("POST", "/entity/demand", json=demand_body)
        else:
            demand = await self._request("PUT", f"/entity/demand/{existing_demand['id']}", json=demand_body)
        return str(document["id"]), str(demand["id"])

    async def cancel_demand(self, order_id: int) -> None:
        demand = await self._find_by_external("/entity/demand", f"miniapp-demand-{order_id}")
        if demand is None:
            return
        await self._request("DELETE", f"/entity/demand/{demand['id']}")
        order = await self._find_by_external("/entity/customerorder", f"miniapp-{order_id}")
        if order is not None:
            await self._request(
                "PUT",
                f"/entity/customerorder/{order['id']}",
                json={"description": f"{order.get('description') or ''}\nОтменён в Mini App".strip()},
            )


def variant_specs(db: Session) -> tuple[list[dict[str, Any]], dict[str, int]]:
    variants = db.scalars(select(Variant).options(selectinload(Variant.product))).all()
    specs: list[dict[str, Any]] = []
    target: dict[str, int] = {}
    for variant in variants:
        if not variant.product.active:
            continue
        specs.append(
            {
                "externalCode": variant.id,
                "name": f"{variant.product.name} / {variant.label}",
                "price": variant.price,
                "description": variant.product.category,
                "category": variant.product.category,
            }
        )
        target[variant.id] = max(int(variant.stock), 0)
    return specs, target


async def mirror_catalog(db: Session, token: str) -> None:
    if not token.strip():
        return
    specs, target = variant_specs(db)
    if not specs:
        return
    async with MoySklad(token) as client:
        await client.ensure_products(specs)
        await client.apply_stock(target)
    log.info("MoySklad mirror: %s variants", len(specs))


async def push_accepted_order(db: Session, token: str, order_id: int) -> None:
    if not token.strip():
        return
    order = db.scalar(select(Order).where(Order.id == order_id).options(selectinload(Order.items)))
    if order is None:
        return
    async with MoySklad(token) as client:
        order_ms, demand_ms = await client.push_order(order)
    order.moysklad_order_id = order_ms
    order.moysklad_demand_id = demand_ms
    db.commit()
    log.info("MoySklad order %s demand %s for miniapp %s", order_ms, demand_ms, order_id)


async def cancel_accepted_order(token: str, order_id: int) -> None:
    if not token.strip():
        return
    async with MoySklad(token) as client:
        await client.cancel_demand(order_id)
