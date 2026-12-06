"""
Customer-facing WhatsApp copy and layout for ordering (all verticals).

Single source for cart, checkout, catalog list rows, and product card bodies.
Keeps Meta limits: body 1024, footer 60, button title 20, list row title 24.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

# When search returns this many products, prefer one list message over many cards.
CATALOG_LIST_MIN_PRODUCTS = 4
CATALOG_LIST_MAX_PRODUCTS = 10
# Rich image cards for small result sets (fewer chat bubbles).
CATALOG_CARD_MAX_PRODUCTS = 3

CART_SUMMARY_MARKER = "Tap an option below"
CHECKOUT_SUMMARY_MARKER = "Confirm your order below"

_LINE = "────────────────"


def format_money(amount: float, currency: str = "KES") -> str:
    try:
        val = float(amount)
    except (TypeError, ValueError):
        val = 0.0
    return f"{currency} {val:,.0f}"


def _clip(text: str, limit: int) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"


def vertical_catalog_noun(order_type: str) -> str:
    ot = (order_type or "general").strip().lower()
    if ot in ("food", "restaurant", "restaurants", "grocery"):
        return "menu"
    if ot in ("clothing", "apparel", "retail"):
        return "catalog"
    if ot in ("real_estate", "property", "properties"):
        return "listings"
    if ot in ("services",):
        return "services"
    return "catalog"


def format_product_card_body(
    *,
    name: str,
    price: float,
    description: str,
    currency: str = "KES",
    order_type: str = "general",
) -> Tuple[str, str]:
    """
    Returns (header_text, body_text) for WhatsApp interactive product cards.
    Header is plain product name; body holds price + short description.
    """
    header = _clip(name or "Item", 60)
    desc = (description or "").strip()
    if desc:
        desc = re.sub(r"\s+", " ", desc)
        desc = _clip(desc, 400)
    price_line = format_money(price, currency)
    body_parts = [f"💰 *{price_line}*"]
    if desc:
        body_parts.extend(["", desc])
    noun = vertical_catalog_noun(order_type)
    body_parts.extend(["", f"_Tap a button to add to your cart or see more from our {noun}._"])
    body = "\n".join(body_parts)
    if len(body) > 1024:
        body = body[:1021] + "..."
    return header, body


def format_cart_line(index: int, name: str, qty: float, line_total: float, currency: str) -> str:
    name = name or "Item"
    return f"  {index}. {name}  ·  ×{qty:g}  ·  {format_money(line_total, currency)}"


def _parse_qty(raw: Any) -> float:
    try:
        if isinstance(raw, str):
            cleaned = re.sub(r"[^\d.]", "", raw)
            return float(cleaned) if cleaned else 1.0
        return float(raw)
    except (TypeError, ValueError):
        return 1.0


def _parse_price(raw: Any) -> float:
    try:
        if isinstance(raw, str):
            cleaned = re.sub(r"[^\d.]", "", raw)
            return float(cleaned) if cleaned else 0.0
        return float(raw or 0)
    except (TypeError, ValueError):
        return 0.0


def format_cart_summary(
    cart: List[Dict[str, Any]],
    currency: str = "KES",
    catalog_word: str = "catalog",
) -> str:
    if not cart:
        return (
            f"🛒 *Your cart is empty*\n\n"
            f"Browse our *{catalog_word}* or tell me what you'd like — "
            f"I'll help you build an order."
        )
    lines = [
        "🛒 *Your cart*",
        _LINE,
    ]
    total = 0.0
    for i, item in enumerate(cart, 1):
        qty = _parse_qty(item.get("quantity", 1))
        price = _parse_price(item.get("unit_price", 0) or item.get("price", 0))
        name = item.get("name", "Item")
        line_total = qty * price
        total += line_total
        lines.append(format_cart_line(i, name, qty, line_total, currency))
    lines.extend(
        [
            _LINE,
            f"*Total  ·  {format_money(total, currency)}*",
            "",
            f"_{CART_SUMMARY_MARKER} — checkout, add more items, or clear._",
        ]
    )
    if len(cart) > 1:
        lines.append("_To remove one item, tap *Remove item* on the next message._")
    return "\n".join(lines)


def format_checkout_confirmation(
    cart: List[Dict[str, Any]],
    currency: str,
    customer_name: str,
    customer_phone: str,
    delivery_method: str,
    delivery_address: str = "",
    lang: str = "en",
    table_number: str = "",
) -> str:
    total = 0.0
    item_lines: List[str] = []
    for i, item in enumerate(cart, 1):
        qty = _parse_qty(item.get("quantity", 1))
        price = _parse_price(item.get("unit_price", 0) or item.get("price", 0))
        name = item.get("name", "Item")
        line_total = qty * price
        total += line_total
        item_lines.append(format_cart_line(i, name, qty, line_total, currency))

    method_label = (delivery_method or "pickup").replace("_", " ").title()
    if delivery_method == "delivery":
        method_icon = "🚚"
    elif delivery_method == "dine_in":
        method_icon = "🍽️"
    else:
        method_icon = "🏬"

    if lang == "sw":
        header = "🧾 *Muhtasari wa oda*"
        footer_hint = f"_{CHECKOUT_SUMMARY_MARKER}._"
        meta = [
            f"👤 {customer_name}",
            f"📞 {customer_phone}",
            f"{method_icon} {method_label}",
        ]
        if delivery_method == "delivery" and delivery_address:
            meta.append(f"📍 {delivery_address}")
        if delivery_method == "dine_in" and table_number:
            meta.append(f"🪑 Meza {table_number}")
        return "\n".join(
            [
                header,
                _LINE,
                *item_lines,
                _LINE,
                f"*Jumla  ·  {format_money(total, currency)}*",
                "",
                *meta,
                "",
                footer_hint,
            ]
        )

    header = "🧾 *Order summary*"
    footer_hint = f"_{CHECKOUT_SUMMARY_MARKER}._"
    meta = [
        f"👤 {customer_name}",
        f"📞 {customer_phone}",
        f"{method_icon} {method_label}",
    ]
    if delivery_method == "delivery" and delivery_address:
        meta.append(f"📍 {delivery_address}")
    if delivery_method == "dine_in" and table_number:
        meta.append(f"🪑 Table {table_number}")
    return "\n".join(
        [
            header,
            _LINE,
            *item_lines,
            _LINE,
            f"*Total  ·  {format_money(total, currency)}*",
            "",
            *meta,
            "",
            footer_hint,
        ]
    )


def catalog_list_intro(order_type: str, count: int, currency: str) -> str:
    noun = vertical_catalog_noun(order_type)
    return (
        f"✨ *{count} match{'es' if count != 1 else ''}* from our {noun}\n\n"
        f"Open the list below, tap an item, and I'll add it to your cart. "
        f"Prices in {currency}."
    )


def build_catalog_list_sections(
    products: List[Dict[str, Any]],
    currency: str,
    order_type: str = "general",
) -> List[Dict[str, Any]]:
    """Build WhatsApp list sections; row ids use catalog_pick:{id}."""
    rows: List[Dict[str, str]] = []
    for idx, product in enumerate(products[:CATALOG_LIST_MAX_PRODUCTS]):
        pid = str(product.get("id") or f"item_{idx}").strip()
        name = _clip(product.get("name") or "Item", 24)
        price = _parse_price(product.get("price", 0))
        desc_bits = [format_money(price, currency)]
        short_desc = (product.get("description") or "").strip()
        if short_desc:
            desc_bits.append(_clip(short_desc, 40))
        rows.append(
            {
                "id": f"catalog_pick:{pid}",
                "title": name,
                "description": " · ".join(desc_bits)[:72],
            }
        )
    if not rows:
        return []
    section_title = vertical_catalog_noun(order_type).title()
    return [{"title": _clip(section_title, 24), "rows": rows}]


def format_order_card_body(
    order_id: str,
    status: str,
    date: str,
    total: str,
    items: str,
) -> str:
    status_lower = status.strip().lower().replace(" ", "_")
    status_icon = {
        "pending": "🕐",
        "confirmed": "✅",
        "preparing": "👨‍🍳",
        "ready": "📦",
        "shipped": "🚚",
        "out_for_delivery": "🏍️",
        "delivered": "✅",
        "cancelled": "❌",
        "refunded": "💰",
    }.get(status_lower, "📋")
    status_display = status.replace("_", " ").title()
    body = (
        f"{status_icon} *Order {order_id}*\n"
        f"{_LINE}\n"
        f"Status  ·  *{status_display}*\n"
        f"Date  ·  {date}\n"
        f"Total  ·  *{total}*\n"
        f"Items  ·  {items}"
    )
    if len(body) > 1024:
        body = body[:1021] + "..."
    return body


def message_requests_cart_buttons(message: str) -> bool:
    return CART_SUMMARY_MARKER.lower() in (message or "").lower()


def message_requests_checkout_buttons(message: str) -> bool:
    return CHECKOUT_SUMMARY_MARKER.lower() in (message or "").lower()