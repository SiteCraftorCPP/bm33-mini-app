from __future__ import annotations

import csv
import hashlib
import io
import re
import unicodedata
from dataclasses import dataclass, field

import httpx


@dataclass(frozen=True)
class SheetDefinition:
    gid: str
    title: str
    category: str
    name_column: int
    option1_column: int
    option1_name: str
    option2_column: int | None
    option2_name: str
    stock_column: int
    price_column: int
    side: str = ""
    split_mixed: bool = False
    image_column: int | None = None


SHEETS: tuple[SheetDefinition, ...] = (
    SheetDefinition("367022394", "Клюшки левые", "Клюшки", 0, 1, "Флекс", 2, "Загиб", 3, 4, "L", image_column=5),
    SheetDefinition("2084297659", "Клюшки правые", "Клюшки", 0, 1, "Флекс", 2, "Загиб", 3, 4, "R", image_column=5),
    SheetDefinition("740178786", "Вратарские", "Вратарские", 0, 1, "Размер", 2, "Загиб", 3, 4, image_column=5),
    SheetDefinition("1252639504", "Коньки Shadow", "Коньки", 0, 1, "Размер", 2, "Fit", 3, 4, image_column=5),
    SheetDefinition("431205108", "Термобелье", "Термобельё", 0, 1, "Размер", None, "", 2, 3, image_column=4),
    SheetDefinition(
        "1187117524",
        "Перчатки, защита,одежда",
        "Защита и одежда",
        0,
        1,
        "Размер",
        2,
        "Цвет",
        3,
        4,
        split_mixed=True,
        image_column=5,
    ),
    SheetDefinition("1446201361", "Баулы и рюкзаки", "Баулы и рюкзаки", 0, 1, "Размер", None, "", 2, 3, image_column=4),
)


@dataclass
class ImportedVariant:
    id: str
    sheet_gid: str
    sheet_row: int
    stock_column: int
    option1_name: str
    option1_value: str
    option2_name: str
    option2_value: str
    side: str
    stock: int
    price: int

    @property
    def label(self) -> str:
        return " / ".join(
            value for value in (self.option1_value, self.option2_value, self.side) if value
        ) or "Стандарт"


@dataclass
class ImportedProduct:
    id: str
    name: str
    category: str
    sort_order: int
    image_url: str = ""
    variants: list[ImportedVariant] = field(default_factory=list)


class CatalogDataError(ValueError):
    pass


def _identity_text(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value or "").casefold().replace("ё", "е")
    normalized = normalized.replace("–", "-").replace("—", "-")
    return re.sub(r"\s+", " ", normalized).strip()


def canonical_product_name(name: str, category: str) -> str:
    cleaned = unicodedata.normalize("NFKC", name or "").strip()
    if category in {"Клюшки", "Вратарские"}:
        cleaned = re.sub(r"\s+\((?:левая|правая)\)\s*$", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s+[LR]\s*$", "", cleaned, flags=re.IGNORECASE)
    return re.sub(r"\s{2,}", " ", cleaned).strip()


def stick_catalog_identity(name: str, category: str) -> str:
    """One card for L+R even if «Pro» only on one вкладке."""
    base = canonical_product_name(name, category)
    if category == "Клюшки":
        return re.sub(r"\s+pro\s*$", "", base, flags=re.IGNORECASE).strip()
    return base


def merge_stored_image_urls(*values: str) -> str:
    """Keep all unique photo URLs (L/R sheets); proxy tries each."""
    seen: list[str] = []
    for raw in values:
        for part in re.split(r"[|\n]+", raw or ""):
            part = part.strip()
            if part and part not in seen:
                seen.append(part)
    return "|".join(seen)


def _product_side(name: str, default_side: str) -> str:
    if default_side:
        return default_side.upper()
    normalized = unicodedata.normalize("NFKC", name or "")
    if re.search(r"\(\s*левая\s*\)", normalized, flags=re.IGNORECASE):
        return "L"
    if re.search(r"\(\s*правая\s*\)", normalized, flags=re.IGNORECASE):
        return "R"
    match = re.search(r"\s([LR])(?=\s*(?:\(|$))", normalized, flags=re.IGNORECASE)
    return match.group(1).upper() if match else ""


def _canonical_option(value: str, option_name: str) -> str:
    normalized = _identity_text(value)
    if re.fullmatch(r"\d+[,.]\d+", normalized):
        normalized = normalized.replace(",", ".").rstrip("0").rstrip(".")
    if _identity_text(option_name) == "загиб":
        normalized = re.sub(r"^[pр]\s*", "", normalized)
    return normalized


def _semantic_id(prefix: str, *parts: str) -> str:
    payload = "\x1f".join(_identity_text(part) for part in parts)
    return f"{prefix}-{hashlib.sha256(payload.encode()).hexdigest()[:24]}"


def stable_product_id(category: str, name: str) -> str:
    return _semantic_id("product", category, stick_catalog_identity(name, category))


def stable_variant_id(
    *,
    category: str,
    product_name: str,
    option1_name: str,
    option1_value: str,
    option2_name: str,
    option2_value: str,
    side: str,
) -> str:
    return _semantic_id(
        "variant",
        category,
        stick_catalog_identity(product_name, category)
        if category == "Клюшки"
        else canonical_product_name(product_name, category),
        option1_name,
        _canonical_option(option1_value, option1_name),
        option2_name,
        _canonical_option(option2_value, option2_name),
        side.upper(),
    )


def extract_drive_file_id(raw: str) -> str | None:
    url = (raw or "").strip()
    if not url:
        return None
    match = re.search(r"drive\.google\.com/file/d/([^/]+)", url, flags=re.I)
    if match:
        return match.group(1)
    match = re.search(r"[?&]id=([^&]+)", url, flags=re.I)
    if match and "drive.google" in url.casefold():
        return match.group(1)
    if re.fullmatch(r"[\w-]{20,}", url):
        return url
    return None


def normalize_image_url(raw: str) -> str:
    text = (raw or "").strip()
    if not text:
        return ""

    image_formula = re.search(r'=IMAGE\s*\(\s*"([^"]+)"', text, flags=re.I)
    if image_formula:
        text = image_formula.group(1).strip()
    hyperlink = re.search(r'HYPERLINK\s*\(\s*"([^"]+)"', text, flags=re.I)
    if hyperlink:
        text = hyperlink.group(1).strip()

    file_id = extract_drive_file_id(text)
    if file_id:
        return f"https://drive.google.com/uc?export=download&id={file_id}"
    return text


def _is_yandex_disk_url(url: str) -> bool:
    lowered = (url or "").casefold()
    return "disk.yandex." in lowered or "yadi.sk/" in lowered


def _yandex_download_href(client: httpx.Client, public_url: str) -> str | None:
    try:
        response = client.get(
            "https://cloud-api.yandex.net/v1/disk/public/resources/download",
            params={"public_key": public_url.strip()},
            timeout=20.0,
        )
        response.raise_for_status()
        href = response.json().get("href")
    except (httpx.HTTPError, ValueError, AttributeError):
        return None
    return href if isinstance(href, str) and href.strip() else None


_IMAGE_FETCH_HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; ChesHockey/1.0)"}


def catalog_image_fetch_urls(stored: str) -> list[str]:
    """Resolve stored sheet URLs to fetchable image URLs (Drive, Yandex Disk, …)."""
    urls: list[str] = []
    with httpx.Client(timeout=25.0, follow_redirects=True, headers=_IMAGE_FETCH_HEADERS) as client:
        for chunk in re.split(r"[|\n]+", (stored or "").strip()):
            chunk = chunk.strip()
            if not chunk:
                continue
            if _is_yandex_disk_url(chunk):
                href = _yandex_download_href(client, chunk)
                if href and href not in urls:
                    urls.append(href)
                continue
            file_id = extract_drive_file_id(chunk)
            if file_id:
                for candidate in (
                    f"https://drive.google.com/uc?export=download&id={file_id}&confirm=t",
                    f"https://drive.google.com/uc?export=download&id={file_id}",
                    f"https://drive.google.com/uc?export=view&id={file_id}",
                ):
                    if candidate not in urls:
                        urls.append(candidate)
            elif chunk.startswith(("http://", "https://")) and chunk not in urls:
                urls.append(chunk)
    return urls


def drive_image_fetch_urls(stored: str) -> list[str]:
    return catalog_image_fetch_urls(stored)


def _number(value: str) -> int | None:
    cleaned = re.sub(r"[^\d,.-]", "", value or "").replace(",", ".")
    if not cleaned:
        return None
    try:
        return int(float(cleaned))
    except ValueError:
        return None


def _cell(row: list[str], index: int | None) -> str:
    if index is None or index >= len(row):
        return ""
    return row[index].strip()


def _category(definition: SheetDefinition, name: str) -> str:
    if definition.split_mixed and name.casefold().startswith("перчат"):
        return "Перчатки"
    return definition.category


def _skate_sheet_model_name(definition: SheetDefinition, raw_name: str) -> str | None:
    if definition.category != "Коньки":
        return None
    if re.match(r"^Размер\s", raw_name.strip(), flags=re.IGNORECASE):
        return definition.title
    return None


def parse_sheet(
    csv_text: str,
    definition: SheetDefinition,
    sort_offset: int = 0,
    import_warnings: list[str] | None = None,
) -> list[ImportedProduct]:
    rows = list(csv.reader(io.StringIO(csv_text.lstrip("\ufeff"))))
    products: list[ImportedProduct] = []
    current: ImportedProduct | None = None
    previous_name = ""
    seen_variants: dict[str, int] = {}

    for row_number, row in enumerate(rows, start=1):
        raw_name = _cell(row, definition.name_column)
        stock = _number(_cell(row, definition.stock_column))
        price = _number(_cell(row, definition.price_column))

        if raw_name.casefold() in {"название", "арт."} or stock is None or price is None:
            if raw_name and stock is None:
                previous_name = ""
                current = None
            continue

        if raw_name:
            category = _category(definition, raw_name)
            skate_model = _skate_sheet_model_name(definition, raw_name)
            if skate_model:
                previous_name = skate_model
                display_name = canonical_product_name(skate_model, category)
                product_id = stable_product_id(category, skate_model)
                image_raw = _cell(row, definition.image_column) if definition.image_column is not None else ""
                if current is None or current.id != product_id:
                    current = ImportedProduct(
                        id=product_id,
                        name=display_name,
                        category=category,
                        sort_order=sort_offset + len(products),
                        image_url=normalize_image_url(image_raw),
                    )
                    products.append(current)
                elif image_raw:
                    current.image_url = merge_stored_image_urls(
                        current.image_url,
                        normalize_image_url(image_raw),
                    )
            else:
                previous_name = raw_name
                display_name = canonical_product_name(raw_name, category)
                image_raw = ""
                if definition.image_column is not None:
                    image_raw = _cell(row, definition.image_column)
                current = ImportedProduct(
                    id=stable_product_id(category, raw_name),
                    name=display_name,
                    category=category,
                    sort_order=sort_offset + len(products),
                    image_url=normalize_image_url(image_raw),
                )
                products.append(current)
        elif (
            current is not None
            and definition.image_column is not None
        ):
            extra = normalize_image_url(_cell(row, definition.image_column))
            if extra:
                current.image_url = merge_stored_image_urls(current.image_url, extra)
        elif not previous_name or current is None:
            continue

        option1_value = _cell(row, definition.option1_column)
        option2_value = _cell(row, definition.option2_column)
        side = _product_side(previous_name, definition.side)
        variant_id = stable_variant_id(
            category=current.category,
            product_name=previous_name,
            option1_name=definition.option1_name,
            option1_value=option1_value,
            option2_name=definition.option2_name,
            option2_value=option2_value,
            side=side,
        )
        if variant_id in seen_variants:
            if import_warnings is not None:
                import_warnings.append(
                    f"Строка {row_number} «{definition.title}»: дубликат варианта "
                    f"«{previous_name} / {option1_value} / {option2_value} / {side}» "
                    f"(уже строка {seen_variants[variant_id]}) — строка пропущена"
                )
            continue
        seen_variants[variant_id] = row_number

        current.variants.append(
            ImportedVariant(
                id=variant_id,
                sheet_gid=definition.gid,
                sheet_row=row_number,
                stock_column=definition.stock_column + 1,
                option1_name=definition.option1_name,
                option1_value=option1_value,
                option2_name=definition.option2_name,
                option2_value=option2_value,
                side=side,
                stock=max(stock, 0),
                price=max(price, 0),
            )
        )

    return [product for product in products if product.variants]


def stick_catalog_warnings(imported: list[ImportedProduct]) -> list[str]:
    """Предупреждения по названиям клюшек (левая/правая вкладка, Pro, хват)."""
    raw_names: dict[str, set[str]] = {}
    sides: dict[str, set[str]] = {}
    ids_by_fuzzy: dict[str, set[str]] = {}

    for product in imported:
        if product.category != "Клюшки":
            continue
        canon = canonical_product_name(product.name, "Клюшки")
        merge_key = stick_catalog_identity(product.name, "Клюшки")
        raw_names.setdefault(merge_key, set()).add(canon)
        ids_by_fuzzy.setdefault(merge_key, set()).add(product.id)
        for variant in product.variants:
            if variant.side:
                sides.setdefault(merge_key, set()).add(variant.side.upper())

    warnings: list[str] = []
    for fuzzy, ids in sorted(ids_by_fuzzy.items()):
        if len(ids) > 1:
            warnings.append(
                f"«{fuzzy}»: в каталоге {len(ids)} разных карточки — "
                "на левой и правой вкладке должно быть одно имя (например, оба с «Pro»)"
            )
    for merge_key, names in sorted(raw_names.items()):
        if len(names) > 1:
            warnings.append(
                f"«{merge_key}»: разные подписи ({', '.join(sorted(names))}) — "
                "выровняйте название на обеих вкладках (желательно оба с «Pro»)"
            )
        hand = sides.get(merge_key, set())
        if hand == {"L"}:
            warnings.append(f"«{merge_key}»: только левый хват — нет строк на «Клюшки правые»?")
        elif hand == {"R"}:
            warnings.append(f"«{merge_key}»: только правый хват — нет строк на «Клюшки левые»?")
    return warnings


def demo_catalog() -> list[ImportedProduct]:
    samples = (
        ("demo-stick", "Bauer Fuse", "Клюшки", "Флекс", "70", "Загиб", "P92", "L", 12, 7500),
        ("demo-goalie", "Bauer Flylite", "Вратарские", "Размер", "27", "Загиб", "P31", "L", 2, 10500),
        ("demo-skates", "Bauer Shadow", "Коньки", "Размер", "8.0", "Fit", "2", "", 3, 30000),
        ("demo-base", "Термобельё CCM SR", "Термобельё", "Размер", "L", "", "", "", 14, 4500),
        ("demo-gloves", "Перчатки CCM FT8 Pro", "Перчатки", "Размер", "13", "Цвет", "Тёмно-синие", "", 4, 6500),
        ("demo-protect", "Нагрудник Bauer Hyperlite", "Защита и одежда", "Размер", "L", "", "", "", 4, 9000),
        ("demo-bag", "Баул Winloot", "Баулы и рюкзаки", "Размер", "SR", "", "", "", 3, 9500),
    )
    result: list[ImportedProduct] = []
    for order, sample in enumerate(samples):
        product_id, name, category, opt1n, opt1v, opt2n, opt2v, side, stock, price = sample
        stable_id = stable_product_id(category, name)
        result.append(
            ImportedProduct(
                id=stable_id,
                name=name,
                category=category,
                sort_order=order,
                variants=[
                    ImportedVariant(
                        id=stable_variant_id(
                            category=category,
                            product_name=name,
                            option1_name=opt1n,
                            option1_value=opt1v,
                            option2_name=opt2n,
                            option2_value=opt2v,
                            side=side,
                        ),
                        sheet_gid="demo",
                        sheet_row=order + 1,
                        stock_column=4,
                        option1_name=opt1n,
                        option1_value=opt1v,
                        option2_name=opt2n,
                        option2_value=opt2v,
                        side=side,
                        stock=stock,
                        price=price,
                    )
                ],
            )
        )
    return result
