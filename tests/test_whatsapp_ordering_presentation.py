"""WhatsApp ordering presentation copy and catalog list builder."""

from src.services.whatsapp_ordering_presentation import (
    CATALOG_LIST_MIN_PRODUCTS,
    build_catalog_list_sections,
    format_cart_summary,
    format_checkout_confirmation,
    format_product_card_body,
    message_requests_cart_buttons,
    message_requests_checkout_buttons,
)


def test_format_cart_summary_includes_marker_and_total():
    cart = [{"name": "Pilau", "quantity": 2, "unit_price": 250}]
    text = format_cart_summary(cart, currency="KES")
    assert "Pilau" in text
    assert "KES 500" in text
    assert message_requests_cart_buttons(text)


def test_format_checkout_confirmation_structure():
    cart = [{"name": "Chai", "quantity": 1, "unit_price": 80}]
    text = format_checkout_confirmation(
        cart=cart,
        currency="KES",
        customer_name="Amina",
        customer_phone="254712345678",
        delivery_method="pickup",
    )
    assert "Order summary" in text
    assert "Amina" in text
    assert message_requests_checkout_buttons(text)


def test_product_card_body_has_price_and_header():
    header, body = format_product_card_body(
        name="Beef Stew",
        price=450,
        description="Slow cooked with spices.",
        currency="KES",
        order_type="food",
    )
    assert header == "Beef Stew"
    assert "KES 450" in body


def test_catalog_list_sections_for_multi_product():
    products = [
        {"id": "p1", "name": "Item One", "price": 100, "description": "A"},
        {"id": "p2", "name": "Item Two", "price": 200, "description": "B"},
        {"id": "p3", "name": "Item Three", "price": 300, "description": "C"},
        {"id": "p4", "name": "Item Four", "price": 400, "description": "C"},
    ]
    assert len(products) >= CATALOG_LIST_MIN_PRODUCTS
    sections = build_catalog_list_sections(products, "KES", order_type="retail")
    assert sections
    row_ids = [r["id"] for r in sections[0]["rows"]]
    assert row_ids[0].startswith("catalog_pick:")