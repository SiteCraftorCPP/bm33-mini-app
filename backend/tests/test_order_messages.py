from app.bot.order_messages import (
    _client_contact_row,
    format_order_text,
    order_action_markup,
    order_text_entities,
)
from app.models import Order, OrderItem


def test_format_order_text_uses_dashes_not_bullets() -> None:
    order = Order(
        id=1,
        telegram_user_id=1,
        customer_name="тест",
        phone="+7",
        total=7500,
        status="new",
    )
    order.items.append(
        OrderItem(
            variant_id="v1",
            product_name="Bauer Fuse",
            variant_label="20 / 28 / R",
            quantity=1,
            unit_price=7500,
        )
    )
    text = format_order_text(order)
    assert "•" not in text
    assert "Bauer Fuse - 20 / 28 / R x 1" in text
    assert "tg://" not in text
    assert "https://t.me/+79990001122" in format_order_text(
        Order(
            id=2,
            telegram_user_id=9,
            customer_name="Юлия",
            phone="+79990001122",
            total=1,
            status="new",
        )
    )
    entities = order_text_entities(order, text)
    assert entities[0].type == "text_mention"
    assert entities[0].user.id == 1
    assert "—" not in text


def test_order_markup_hides_buttons_after_accept() -> None:
    accepted = order_action_markup(
        1, "accepted", "https://x.ru", telegram_user_id=42, telegram_username=""
    )
    assert accepted is not None
    assert accepted.inline_keyboard[0][0].text != "💬 Написать клиенту"
    card = format_order_text(
        Order(id=1, telegram_user_id=42, customer_name="a", phone="+7", total=1, status="accepted")
    )
    assert "tg://" not in card
    assert order_text_entities(
        Order(id=1, telegram_user_id=42, customer_name="a", phone="+7", total=1, status="accepted"),
        card,
    )[0].type == "text_mention"
    assert "Состав" in accepted.inline_keyboard[0][0].text
    assert order_action_markup(1, "cancelled", "https://x.ru") is None
    contacted = order_action_markup(
        1, "contacted", "https://x.ru", telegram_user_id=1, telegram_username="client"
    )
    assert contacted is not None
    assert len(contacted.inline_keyboard) == 4
    assert contacted.inline_keyboard[0][0].url == "https://t.me/client"
    new = order_action_markup(1, "new", "https://x.ru", telegram_user_id=5)
    assert new is not None
    assert len(new.inline_keyboard) == 3


def test_client_contact_row_username() -> None:
    row = _client_contact_row("makar", "")
    assert row[0].url == "https://t.me/makar"
