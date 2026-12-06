"""
Conversational Agent Service — Agentic AI with inner tool-calling.

This service powers dynamic, multi-business WhatsApp/Telegram ordering agents.
Instead of requiring 5+ manually-wired workflow steps, this single tool wraps
the AI + sub-tools (RAG search, order creation, customer capture, notifications)
into an inner tool-calling loop.

Each incoming message triggers one execution. The AI uses CCM conversation
history for multi-turn context, and decides which sub-tools to call based
on the customer's intent.

Design decisions:
- Option B: Single-turn per message, CCM provides multi-turn memory
- Option X: Business config comes from workflow variables (no new DB model)
- Stateless orders: OrderService returns structured JSON, no DB persistence
- Notifications: Both WhatsApp message + email to business owner
"""

import asyncio
import json
import logging
import re
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy.ext.asyncio import AsyncSession

from ..models import User
from .llm_service import LLMService, LLMResponse
from .order_service import OrderService
from .conversation_context_manager import context_manager
from .cache_service import cache_service
from .agent_intelligence_service import agent_intelligence, LANGUAGE_PROFILES, DEFAULT_LANGUAGE
from .whatsapp_ordering_helpers import normalize_ke_mpesa_phone
from ..config import settings

logger = logging.getLogger(__name__)

# ═══════════════════════════════════════════════════════════════
# IMAGE URL EXTRACTION UTILITIES
# ═══════════════════════════════════════════════════════════════

# 1) Markdown image syntax: ![alt text](url)
_MARKDOWN_IMAGE_PATTERN = re.compile(
    r'!\[([^\]]*)\]\((https?://[^\s\)]+)\)',
    re.IGNORECASE
)

# 2) URLs ending in common image extensions
_IMAGE_EXT_PATTERN = re.compile(
    r'https?://\S+\.(?:jpg|jpeg|png|webp|gif|bmp|svg|tiff)'
    r'(?:\?\S*)?',
    re.IGNORECASE
)

# 3) Known image hosting domains (URLs that serve images without extensions)
_IMAGE_HOST_DOMAINS = [
    'images.unsplash.com',
    'unsplash.com/photos',
    'i.imgur.com',
    'imgur.com',
    'res.cloudinary.com',
    'cloudinary.com',
    'lh3.googleusercontent.com',
    'drive.google.com/uc',
    'pbs.twimg.com',
    'scontent.cdninstagram.com',
    'img.freepik.com',
    'media.istockphoto.com',
    'cdn.pixabay.com',
    'images.pexels.com',
    'storage.googleapis.com',
    'firebasestorage.googleapis.com',
    's3.amazonaws.com',
    'maps.googleapis.com',
]

# Build a regex that matches URLs from known image hosts
_IMAGE_HOST_PATTERN = re.compile(
    r'https?://(?:' +
    '|'.join(re.escape(d) for d in _IMAGE_HOST_DOMAINS) +
    r')[^\s\)\]]*',
    re.IGNORECASE
)


def extract_image_urls(text: str) -> List[str]:
    """
    Extract image URLs from text, returning unique URLs in order.

    Handles three source patterns:
    1. Markdown image syntax: ![Men's Shirt](https://images.unsplash.com/photo-xxx)
    2. URLs with image file extensions: https://cdn.store.com/shirt.jpg
    3. URLs from known image hosting domains (no extension needed)
    """
    if not text:
        return []

    seen = set()
    urls = []

    def _add(url: str):
        # Clean trailing punctuation that may stick to URLs
        url = url.rstrip('.,;:!?)"\'>]')
        if url and url not in seen:
            seen.add(url)
            urls.append(url)

    # Priority 1: Markdown images — most reliable signal
    for match in _MARKDOWN_IMAGE_PATTERN.finditer(text):
        _add(match.group(2))

    # Priority 2: URLs with image file extensions
    for match in _IMAGE_EXT_PATTERN.finditer(text):
        _add(match.group(0))

    # Priority 3: Known image host domains
    for match in _IMAGE_HOST_PATTERN.finditer(text):
        _add(match.group(0))

    return urls


def extract_markdown_image_map(text: str) -> Dict[str, str]:
    """
    Build a map of normalized image alt-text → URL from markdown images.

    Product catalogs are rendered as ``![Product Name](https://image)`` where the
    alt-text is the product name. Matching a product to the image whose alt-text
    equals its name is the most reliable product↔image binding — far better than
    guessing by position inside a blob chunk.
    """
    out: Dict[str, str] = {}
    if not text:
        return out
    for m in _MARKDOWN_IMAGE_PATTERN.finditer(text):
        alt = (m.group(1) or "").strip()
        url = (m.group(2) or "").strip().rstrip('.,;:!?)"\'>]')
        if alt and url:
            key = re.sub(r"\s+", " ", alt.lower())
            out.setdefault(key, url)
    return out


def strip_image_urls(text: str, image_urls: List[str]) -> str:
    """
    Remove image URLs and Markdown image tags from text.
    Cleans up leftover blank lines and orphaned bullet points.
    """
    if not image_urls:
        return text

    # Safety guard: image_urls MUST be a list of strings.  If Jinja2
    # stringified a Python list, iterating over the resulting string
    # would iterate character-by-character and destroy the message text.
    if not isinstance(image_urls, list):
        logger.warning(
            "[strip_image_urls] image_urls is %s, not list — skipping strip "
            "to prevent garbled text. Value: %s",
            type(image_urls).__name__,
            str(image_urls)[:120],
        )
        return text

    # First: strip full Markdown image syntax ![alt](url)
    text = _MARKDOWN_IMAGE_PATTERN.sub('', text)

    # Then: strip any remaining bare image URLs
    for url in image_urls:
        if not isinstance(url, str) or len(url) < 10:
            continue  # skip non-URL items
        text = text.replace(url, '')

    # Clean up orphaned list markers (e.g. "- " on a now-empty line)
    text = re.sub(r'^[\s]*[-*•]\s*$', '', text, flags=re.MULTILINE)

    # Collapse multiple blank lines into at most two
    text = re.sub(r'\n{3,}', '\n\n', text)
    return text.strip()

def _dedupe_keep_order(values: List[str]) -> List[str]:
    seen = set()
    out: List[str] = []
    for v in values:
        if v and v not in seen:
            seen.add(v)
            out.append(v)
    return out

def _escape_sheet_name(name: str) -> str:
    """Escape sheet name for Google Sheets A1 notation."""
    if not name:
        return ""
    escaped = str(name).replace("'", "''")
    return f"'{escaped}'"


def _orders_sheet_tab_candidates(preferred_sheet: str) -> List[str]:
    """Tab names to try when locating the Orders sheet.

    Workflows often still reference ``Sheet1`` after that tab was renamed to
    ``Orders``. Prefer ``Orders`` first in that case so rows are not written to
    a new empty ``Sheet1`` tab while the user watches the renamed Orders tab.
    """
    preferred = (preferred_sheet or "Orders").strip() or "Orders"
    if preferred.lower() == "sheet1":
        return _dedupe_keep_order(["Orders", "Sheet1"])
    return _dedupe_keep_order([preferred, "Orders"])

def _col_idx_to_a1(idx0: int) -> str:
    """0-based column index → A1 column letters."""
    if idx0 < 0:
        return "A"
    n = idx0 + 1
    letters = ""
    while n:
        n, rem = divmod(n - 1, 26)
        letters = chr(65 + rem) + letters
    return letters

def _normalize_header(s: str) -> str:
    """Lowercase + strip non-alphanumerics so 'Order ID' == 'order_id'."""
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())

def _safe_str(v: Any) -> str:
    if v is None:
        return ""
    return str(v)

def _is_unrendered_placeholder(v: Any) -> bool:
    """True if a value is a leftover workflow-template placeholder that failed to
    render — e.g. Jinja DebugUndefined output like
    ``"{{ no such element: dict object['storage_airtable_base_id'] }}"`` produced
    when a workflow variable (such as an Airtable base id) is not set."""
    if not isinstance(v, str):
        return False
    s = v.strip()
    if "{{" in s and "}}" in s:
        return True
    if "no such element" in s:
        return True
    return False

def _clean_business_config(config: Dict[str, Any]) -> Dict[str, Any]:
    """Return a shallow copy of ``business_config`` with unrendered template
    placeholders replaced by empty strings, so downstream code reads "" instead
    of a literal ``"{{ ... }}"`` string (e.g. for Google-Sheets-only tenants
    that never set Airtable variables)."""
    cleaned: Dict[str, Any] = {}
    for k, v in (config or {}).items():
        cleaned[k] = "" if _is_unrendered_placeholder(v) else v
    return cleaned

def _record_to_sheet_row(record: Dict[str, Any], headers: List[str]) -> List[str]:
    """Align a dict record to the sheet's header columns (catalog-builder style)."""
    header_norm_to_value = {
        _normalize_header(k): _safe_str(v) for k, v in (record or {}).items()
    }
    row: List[str] = []
    for h in headers:
        h_str = _safe_str(h).strip()
        if not h_str:
            row.append("")
        else:
            row.append(header_norm_to_value.get(_normalize_header(h_str), ""))
    return row

_ORDERS_SHEET_HEADERS = [
    "Order ID",
    "Status",
    "Customer Name",
    "Customer Phone",
    "M-Pesa Phone",
    "Customer Email",
    "Items",
    "Item Count",
    "Subtotal",
    "Currency",
    "Delivery Method",
    "Delivery Address",
    "Table Number",
    "Notes",
    "Order Type",
    "Created At",
    "Payment Status",
    "Payment Ref",
    "Receipt Sent",
    "Receipt Sent At",
]

_RESERVATIONS_SHEET_HEADERS = [
    "Reservation ID",
    "Status",
    "Customer Name",
    "Customer Phone",
    "Date",
    "Time",
    "Party Size",
    "Notes",
    "Created At",
]

def _sheet_record_get(record: Dict[str, Any], header: str) -> str:
    target = _normalize_header(header)
    for key, value in (record or {}).items():
        if _normalize_header(key) == target:
            return _safe_str(value)
    return ""

def _merge_sheet_records(
    headers: List[str],
    existing_row: List[Any],
    new_record: Dict[str, Any],
    *,
    force_status: Optional[str] = None,
) -> Dict[str, str]:
    """Merge sheet row values; prefer new_record when existing cell is empty."""
    merged: Dict[str, str] = {}
    for idx, header in enumerate(headers):
        old_val = ""
        if idx < len(existing_row):
            old_val = _safe_str(existing_row[idx]).strip()
        new_val = _sheet_record_get(new_record, header).strip()
        if (
            force_status
            and header == "Customer Phone"
            and old_val
            and new_val
            and not _phones_match(old_val, new_val)
        ):
            # Keep WhatsApp chat number; do not replace with M-Pesa payer line on paid merge.
            merged[header] = old_val
        else:
            merged[header] = new_val or old_val
    if force_status:
        merged["Status"] = force_status
    return merged

def _phones_match(p1: str, p2: str) -> bool:
    """Robustly compare phone numbers by checking the last 9 digits."""
    if not p1 or not p2:
        return False
    n1 = re.sub(r"\D", "", str(p1))
    n2 = re.sub(r"\D", "", str(p2))
    if not n1 or not n2:
        return False
    length = min(9, len(n1), len(n2))
    return n1[-length:] == n2[-length:]



# ═══════════════════════════════════════════════════════════════
# SUB-TOOL DEFINITIONS (OpenAI function-calling format)
# ═══════════════════════════════════════════════════════════════

AGENT_SUB_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "search_products",
            "description": (
                "Search the business knowledge base for products, menu items, "
                "services, or any catalog information. Use this whenever the "
                "customer asks about what's available, prices, categories, or "
                "specific items."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Natural language search query for the knowledge base"
                    }
                },
                "required": ["query"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "create_order",
            "description": (
                "Create a new order after collecting all required details from "
                "the customer. Only call this when you have: customer name, phone, "
                "at least one item with quantity, and delivery method."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "customer_name": {"type": "string", "description": "Customer's full name"},
                    "customer_phone": {"type": "string", "description": "Customer's phone number"},
                    "customer_email": {"type": "string", "description": "Customer's email (optional)"},
                    "items": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string"},
                                "quantity": {"type": "number"},
                                "unit": {"type": "string", "description": "e.g. kg, pcs, plates"},
                                "unit_price": {"type": "number"},
                                "notes": {"type": "string"}
                            },
                            "required": ["name", "quantity"]
                        },
                        "description": "List of items being ordered"
                    },
                    "delivery_method": {
                        "type": "string",
                        "enum": ["delivery", "pickup", "dine_in"],
                        "description": "How the customer wants to receive the order"
                    },
                    "delivery_address": {"type": "string", "description": "Delivery address if delivery"},
                    "table_number": {"type": "string", "description": "Table number for dine_in orders (optional)"},
                    "notes": {"type": "string", "description": "Special instructions or notes"}
                },
                "required": ["customer_name", "customer_phone", "items", "delivery_method"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "create_reservation",
            "description": (
                "Create a table reservation (booking) after collecting all details. "
                "Only call this when the customer has confirmed and you have: customer name, "
                "phone, reservation date, time, and party size. Reservations are cart-less "
                "(no food ordering) and are sent to the business to confirm."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "customer_name": {"type": "string", "description": "Customer's full name"},
                    "customer_phone": {"type": "string", "description": "Customer's phone number"},
                    "reservation_date": {"type": "string", "description": "Requested date, e.g. 2026-07-25 or 'this Friday'"},
                    "reservation_time": {"type": "string", "description": "Requested time, e.g. 19:30 or '7:30pm'"},
                    "party_size": {"type": "number", "description": "Number of guests"},
                    "notes": {"type": "string", "description": "Special requests (e.g. window seat, birthday)"}
                },
                "required": ["customer_name", "customer_phone", "reservation_date", "reservation_time", "party_size"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "initiate_mpesa_payment",
            "description": (
                "Initiate an M-Pesa STK push so the customer can pay for their order. "
                "Only call this AFTER an order has been created (you must have an order_id and amount). "
                "By default use the customer's WhatsApp number for the STK prompt. "
                "If the customer chose 'Other number' or explicitly gave a different M-Pesa line "
                "for payment, use that allowlisted number. "
                "If the customer hasn't confirmed they want to pay now, ask first."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "order_id": {"type": "string", "description": "Order ID to use as AccountReference"},
                    "phone_number": {"type": "string", "description": "Customer phone number to prompt via STK"},
                    "amount": {"type": "number", "description": "Amount in KES to charge (usually order subtotal)"},
                    "description": {"type": "string", "description": "Payment description shown on STK prompt"}
                },
                "required": ["order_id", "phone_number", "amount"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "calculate_total",
            "description": (
                "Calculate the total cost for a list of items before confirming "
                "the order. Use this to show the customer a summary with prices."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "items": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string"},
                                "quantity": {"type": "number"},
                                "unit_price": {"type": "number"}
                            },
                            "required": ["name", "quantity", "unit_price"]
                        }
                    }
                },
                "required": ["items"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "validate_order",
            "description": (
                "Validate order details before asking the customer to confirm. "
                "Call this after collecting items and customer info, and BEFORE create_order. "
                "Then show a clear summary and ask the customer to reply YES to confirm."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "customer_name": {"type": "string"},
                    "customer_phone": {"type": "string"},
                    "items": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string"},
                                "quantity": {"type": "number"},
                                "unit_price": {"type": "number"}
                            },
                            "required": ["name", "quantity"]
                        }
                    },
                    "delivery_method": {"type": "string"},
                    "delivery_address": {"type": "string"}
                },
                "required": ["customer_name", "customer_phone", "items"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "manage_cart",
            "description": (
                "Add items to, view, or update the customer's persisted shopping cart. "
                "Actions: 'add' (add a new item — ALWAYS search_products first to get the correct price), "
                "'view' (show cart), 'clear' (empty cart), 'remove' (drop one item), "
                "'set_quantity' (change qty; use quantity 0 to remove). "
                "For add: provide product_name, unit_price (from catalog), and quantity. "
                "For remove/set_quantity: provide product_name (or product_id from catalog)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["add", "view", "clear", "remove", "set_quantity"],
                        "description": "Cart operation to perform"
                    },
                    "product_id": {
                        "type": "string",
                        "description": "Catalog product id (optional if product_name given)"
                    },
                    "product_name": {
                        "type": "string",
                        "description": "Product name to match in cart (partial match OK)"
                    },
                    "quantity": {
                        "type": "number",
                        "description": "Quantity to add, or new quantity for set_quantity (0 = remove item)"
                    },
                    "unit_price": {
                        "type": "number",
                        "description": "Unit price from the catalog (required for 'add' action)"
                    }
                },
                "required": ["action"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "cancel_order",
            "description": (
                "Cancel an existing order. ONLY call this tool if you already have the EXACT order_id "
                "from a button click or explicitly provided by the user. "
                "If the customer just says 'cancel my order' without specifying which order, "
                "you MUST call `get_user_orders` first so they can see their orders and pick one to cancel. "
                "Do NOT guess the order ID. Do NOT call this tool just to check if they have orders. "
                "NEVER ask the customer for their phone number — it is taken automatically and securely "
                "from the WhatsApp number they are messaging from."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "order_id": {"type": "string", "description": "The ID of the order to cancel (may come from button click)"},
                    "reason": {"type": "string", "description": "Reason for cancellation provided by customer"}
                },
                "required": ["order_id", "reason"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "get_user_orders",
            "description": (
                "Search and retrieve the customer's order history and details. Use this when a customer asks to see their past orders, "
                "check an order status, track an order, or wants to cancel an order but hasn't provided the exact order ID yet. "
                "NEVER ask the customer for their phone number — orders are looked up automatically and securely using the "
                "WhatsApp number they are messaging from. Asking for or accepting a typed phone number is forbidden, because it "
                "would expose another person's orders. Just call this tool with no arguments. "
                "IMPORTANT: After getting results, ALWAYS call `display_order_cards` to show orders as interactive cards with action buttons. "
                "Never list orders as plain text."
            ),
            "parameters": {
                "type": "object",
                "properties": {},
                "required": []
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "display_product_cards",
            "description": (
                "REQUIRED: Send products to the customer as interactive WhatsApp/Telegram cards. "
                "Each card shows the product image, name, price, description, and 'Add to Cart' / 'View Details' buttons. "
                "You MUST call this tool whenever you have products to show. "
                "NEVER list products as numbered text — always send them as cards. "
                "After this tool succeeds, respond with a brief message like 'Here are our options! Tap to add to cart.' "
                "Do NOT repeat product details in your text response."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "products": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "id": {"type": "string", "description": "Unique product identifier from the catalog"},
                                "name": {"type": "string", "description": "Product name exactly as shown in catalog"},
                                "price": {"type": "number", "description": "Product price as a number (no currency symbol)"},
                                "description": {"type": "string", "description": "Short product description (1-2 sentences)"},
                                "image_url": {"type": "string", "description": "Full image URL from the catalog. CRITICAL: Use the EXACT value from READY_TO_DISPLAY_PRODUCTS — do NOT swap, modify, or guess image URLs. Pass empty string if no image."}
                            },
                            "required": ["id", "name", "price", "description", "image_url"]
                        }
                    }
                },
                "required": ["products"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "display_order_cards",
            "description": (
                "REQUIRED: Send order history to the customer as interactive cards with action buttons. "
                "Each card shows the order ID, status, date, total, items, and contextual buttons like 'Cancel Order' and 'Order Details'. "
                "You MUST call this tool after `get_user_orders` returns results. "
                "NEVER list orders as plain text — always send them as interactive cards so the customer can take actions directly. "
                "After this tool succeeds, respond with a brief message like 'Here are your orders! Tap any button to take action.' "
                "CRITICAL: Do NOT repeat the order details or list the orders in your text response."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "orders": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "order_id": {"type": "string", "description": "The order ID (e.g. ORD-20260601-A1B2C3)"},
                                "status": {"type": "string", "description": "Current order status (e.g. pending, confirmed, delivered)"},
                                "date": {"type": "string", "description": "Order creation date"},
                                "total": {"type": "string", "description": "Order total with currency (e.g. 1,500 KES)"},
                                "items": {"type": "string", "description": "Brief summary of items ordered"}
                            },
                            "required": ["order_id", "status", "total", "items"]
                        }
                    }
                },
                "required": ["orders"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "escalate_to_human",
            "description": (
                "Transfer the conversation to a live human agent. Use when: the customer explicitly "
                "asks for a person/manager; you cannot resolve their issue after trying; the request is "
                "too complex (bulk orders, special contracts, complaints); or the customer is clearly "
                "frustrated or upset. After calling this, reassure the customer briefly — do not continue "
                "trying to solve the issue yourself."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "reason": {
                        "type": "string",
                        "description": (
                            "Why escalation is needed: customer_requested, frustrated, "
                            "complex_request, cannot_help, complaint"
                        ),
                    },
                    "summary": {
                        "type": "string",
                        "description": "One-sentence summary of the issue for the human agent",
                    },
                },
                "required": ["reason", "summary"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "show_options_menu",
            "description": (
                "Show the main options menu (Browse, Talk to Us, View Cart, Orders, Offers) to the customer. "
                "Call this ONLY when: "
                "1. The customer explicitly asks for 'menu', 'help', 'options', or 'home'. "
                "2. You have reached a dead end (e.g. cart cleared, order completed, nothing left to do). "
                "3. You are confused or cannot understand the customer's request. "
                "DO NOT call this automatically after every message."
            ),
            "parameters": {
                "type": "object",
                "properties": {},
                "required": [],
            },
        },
    },
]


SUPPORT_AGENT_TOOL_NAMES = frozenset({
    "search_products",
    "escalate_to_human",
    "show_options_menu",
})

RENT_AGENT_TOOL_NAMES = frozenset({"escalate_to_human", "initiate_rent_stk_payment"})

INITIATE_RENT_STK_TOOL = {
    "type": "function",
    "function": {
        "name": "initiate_rent_stk_payment",
        "description": (
            "Initiate an M-Pesa STK push for rent payment after showing the tenant their invoice. "
            "Only available when live Daraja credentials are configured. "
            "Requires tenant unit and amount."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "amount": {"type": "number", "description": "Amount in KES to charge"},
                "unit": {"type": "string", "description": "Tenant unit number (Paybill account)"},
                "period": {"type": "string", "description": "Billing period e.g. August 2026"},
                "phone_number": {
                    "type": "string",
                    "description": "Optional M-Pesa phone override (defaults to WhatsApp sender)",
                },
            },
            "required": ["amount", "unit"],
        },
    },
}


class ConversationalAgentService:
    """
    Agentic AI that can call sub-tools within a single workflow step.

    Integrates Harness Engineering via HarnessedExecutionMixin for:
    - Pre-execution guardrails on every tool call
    - Automated error feedback loops with corrective instructions
    - Post-execution quality gates with safety-critical blocking
    - Living agent context injected into system prompts

    Sub-tools available to the AI:
    - search_products(query) → RAG search against business KB
    - create_order(...) → OrderService.create_order
    - calculate_total(items) → OrderService.calculate_order_total
    - initiate_mpesa_payment(...) → M-Pesa STK push
    - display_product_cards(products) → WhatsApp interactive cards
    """

    def __init__(self):
        self.llm_service = LLMService()
        self.order_service = OrderService()
        # Initialize harness components
        self._init_harness_components()

    def _init_harness_components(self):
        """Initialize harness engineering components."""
        try:
            from .harness.mixin import HarnessedExecutionMixin
            # Dynamically bind mixin methods to this instance
            mixin = HarnessedExecutionMixin()
            mixin._init_harness("conversational_agent")
            self._harness_guardrails = mixin._harness_guardrails
            self._harness_feedback = mixin._harness_feedback
            self._harness_quality = mixin._harness_quality
            self._harness_context = mixin._harness_context
            self._harness_agent_type = mixin._harness_agent_type
            self._harness_turn_start = 0.0
            self._harness_tools_used = []
            # Bind methods
            self._harness_validate_tool_call = mixin._harness_validate_tool_call.__func__.__get__(self)
            self._harness_handle_tool_error = mixin._harness_handle_tool_error.__func__.__get__(self)
            self._harness_handle_guardrail_failure = mixin._harness_handle_guardrail_failure.__func__.__get__(self)
            self._harness_evaluate_response = mixin._harness_evaluate_response.__func__.__get__(self)
            self._harness_build_context = mixin._harness_build_context.__func__.__get__(self)
            self._harness_track_tool_call = mixin._harness_track_tool_call.__func__.__get__(self)
            self._harness_should_block_response = mixin._harness_should_block_response.__func__.__get__(self)
            self._harness_get_safe_fallback = mixin._harness_get_safe_fallback.__func__.__get__(self)
            self._harness_reset_turn = mixin._harness_reset_turn.__func__.__get__(self)
            self._harness_log_event = mixin._harness_log_event.__func__.__get__(self)
            self._harness_enabled = True
            logger.info("[CONV_AGENT] Harness Engineering initialized")
        except Exception as e:
            logger.warning(f"[CONV_AGENT] Harness init failed (running without): {e}")
            self._harness_enabled = False

    async def execute(
        self,
        user_message: str,
        session_key: str,
        business_config: Dict[str, Any],
        user: User,
        db: AsyncSession,
        background_tasks: Optional['BackgroundTasks'] = None,
        meta_message_id: str = "",
    ) -> Dict[str, Any]:
        """
        Run the conversational agent for one turn.

        Args:
            user_message: The incoming customer message
            session_key: CCM session key for conversation history
            business_config: Business-specific settings from workflow variables
            user: The business owner's User record
            db: Database session
            meta_message_id: Meta's WhatsApp message ID (wam.xxx) for idempotency

        Returns:
            {
                "response_text": str,       # Message to send back to customer
                "order_created": bool,      # Whether an order was created
                "order_data": dict|None,    # Full order data if created
                "order_notification": str,  # Formatted notification for business
                "actions_taken": list       # Log of sub-tool calls made
            }
        """
        try:
            # Strip any unrendered template placeholders (e.g. a missing
            # storage_airtable_base_id left as "{{ ... }}") before reading config.
            business_config = _clean_business_config(business_config)
            # Extract business config
            kb_id = business_config.get("kb_id", "")
            business_name = business_config.get("business_name") or business_config.get(
                "property_name", "Our Business"
            )
            business_phone = business_config.get("business_phone", "")
            business_email = business_config.get("business_email", "")
            order_type = business_config.get("order_type", "general")
            agent_mode = str(business_config.get("agent_mode", "") or "").strip().lower()
            if agent_mode == "support":
                order_type = "support"
            currency = business_config.get("currency", "KES")
            from .whatsapp_ordering_helpers import (
                apply_food_only_fulfillment,
                coerce_delivery_methods,
                is_food_business,
            )
            delivery_methods = coerce_delivery_methods(
                business_config.get("delivery_methods", ["delivery", "pickup"])
            )
            reservations_enabled = self._config_bool(
                business_config.get("reservations_enabled"), False
            )
            delivery_methods, reservations_enabled = apply_food_only_fulfillment(
                order_type, delivery_methods, reservations_enabled
            )
            try:
                from .commerce_runtime.agent_wiring import rails_enabled_for_turn

                rails_on = await rails_enabled_for_turn(
                    business_config, db, getattr(user, "id", None), order_type
                )
            except Exception as rails_err:
                logger.warning("[CONV_AGENT] commerce rails check failed: %s", rails_err)
                rails_on = False
            custom_system_prompt = business_config.get("system_prompt", "")

            if order_type == "food":
                catalog_word = "menu"
            elif order_type in ("clothing", "apparel"):
                catalog_word = "collection"
            elif order_type == "real_estate":
                catalog_word = "properties"
            elif order_type == "services":
                catalog_word = "services"
            else:
                catalog_word = "catalog"
            reset_intro = "what would you like today?"
            if order_type in ("retail", "clothing"):
                reset_intro = "what are you looking for today?"
            elif order_type != "food":
                reset_intro = "how can we help you today?"

            if session_key:
                try:
                    meta_update = {"catalog_word": catalog_word, "order_type": order_type}
                    # Thread Meta's message ID into the session so downstream
                    # sub-tools (_sub_create_order, _bg_notify_order_placed)
                    # can use it for per-operation idempotency checks.
                    if meta_message_id:
                        meta_update["meta_message_id"] = meta_message_id
                    await context_manager.update_session_metadata(
                        session_key, meta_update
                    )
                except Exception:
                    pass
            self._ordering_turn_ctx = None
            if session_key and order_type not in ("rent_collection", "support"):
                self._ordering_turn_ctx = {
                    "db": db,
                    "user": user,
                    "session_key": session_key,
                    "order_type": order_type,
                    "inbound_text": user_message,
                    "inbound_wamid": meta_message_id or None,
                    "outbound_text": None,
                    "persisted": False,
                }
            customer_phone = business_config.get("customer_phone", "")
            customer_name = business_config.get("customer_name", "")
            business_phone = business_config.get("business_phone", "")

            # The WhatsApp sender's phone is always encoded in the session key
            # (ccm:whatsapp:{owner_user_id}:{phone}). Treat it as the
            # authoritative number for WhatsApp only — Telegram chat IDs are
            # not phone numbers and must not be used for M-Pesa/orders.
            if session_key and session_key.startswith("ccm:whatsapp:"):
                _sk_parts = session_key.split(":")
                if len(_sk_parts) >= 4 and _sk_parts[3].strip():
                    customer_phone = _sk_parts[3].strip()
            elif session_key and session_key.startswith("ccm:telegram:"):
                # Keep chat id available separately; never overwrite phone
                pass

            from .whatsapp_ordering_helpers import (
                check_user_message_injection,
                injection_safe_reply,
                is_acknowledgement,
                is_order_confirmation_message,
                match_cart_command,
                format_cart_summary,
                format_checkout_confirmation,
                parse_checkout_details,
                session_assistant_requested_checkout,
                cart_cleared_message,
                cart_item_removed_message,
                cart_quantity_updated_message,
                parse_remove_item_name,
                parse_set_quantity_message,
                PAY_MPESA_AGENT_PREFIX,
                PAY_MPESA_OTHER_PREFIX,
                CONFIRM_PAY_AGENT_MARKER,
                REPORTED_PAID_AGENT_PREFIX,
                extract_phone_from_text,
                extract_mpesa_code,
                mask_mpesa_phone,
                normalize_ke_mpesa_phone,
            )

            from .whatsapp_location_service import (
                LOCATION_AGENT_PREFIX,
                format_location_saved_reply,
            )

            if (
                business_config.get("whatsapp_is_location")
                or (user_message or "").startswith(LOCATION_AGENT_PREFIX)
            ) and session_key:
                try:
                    session = await context_manager.get_session_by_key(session_key)
                    loc = context_manager.get_delivery_location(session)
                    if loc:
                        reply = format_location_saved_reply(loc, business_name)
                        return await self._cart_fast_path_result(
                            session_key,
                            reply,
                            actions_taken=[
                                {
                                    "tool": "delivery_location",
                                    "result_summary": "location_saved",
                                }
                            ],
                            send_cart_buttons=True,
                        )
                except Exception as loc_err:
                    logger.warning(f"[CONV_AGENT] Location fast path failed: {loc_err}")

            if check_user_message_injection(user_message):
                logger.warning("[CONV_AGENT] Blocked suspected prompt injection in user message")
                return await self._return_ordering_execute(
                    {
                        "response_text": injection_safe_reply(business_name),
                        "image_urls": [],
                        "cards": [],
                        "order_created": False,
                        "order_cancelled": False,
                        "order_data": None,
                        "order_notification": "",
                        "escalation_triggered": False,
                        "escalation_notification": "",
                        "human_handoff": False,
                        "actions_taken": [
                            {"tool": "guard", "result_summary": "injection_blocked"}
                        ],
                    }
                )

            if rails_on:
                from .commerce_runtime.agent_wiring import away_reply_for_turn

                away = await away_reply_for_turn(db, getattr(user, "id", None))
                if away:
                    return await self._return_ordering_execute(
                        {
                            "response_text": away,
                            "image_urls": [],
                            "cards": [],
                            "order_created": False,
                            "order_cancelled": False,
                            "order_data": None,
                            "order_notification": "",
                            "escalation_triggered": False,
                            "escalation_notification": "",
                            "human_handoff": False,
                            "actions_taken": [
                                {"tool": "hours", "result_summary": "away"}
                            ],
                        }
                    )

            supported_languages = self._parse_supported_languages(
                business_config.get("supported_languages")
            )
            auto_escalation_enabled = self._config_bool(
                business_config.get("auto_escalation_enabled"),
                getattr(settings, "AGENT_AUTO_ESCALATION_ENABLED", True),
            )
            frustration_threshold = self._safe_float_config(
                business_config.get("frustration_threshold"),
                getattr(settings, "AGENT_FRUSTRATION_ESCALATION_THRESHOLD", 0.65),
            )
            handoff_ttl_seconds = self._safe_int_config(
                business_config.get("human_handoff_ttl_hours"),
                getattr(settings, "AGENT_HUMAN_HANDOFF_TTL_HOURS", 24),
            ) * 3600

            preferred_language = DEFAULT_LANGUAGE
            session = None
            if session_key:
                if handoff_ttl_seconds:
                    await context_manager.maybe_expire_human_handoff(
                        session_key, handoff_ttl_seconds
                    )
                session = await context_manager.get_session_by_key(session_key)

                if context_manager.is_reset_command(user_message):
                    await context_manager.clear_human_handoff(session_key)

                if agent_intelligence.is_release_bot_command(user_message):
                    lang = context_manager.get_preferred_language(session) if session else "en"
                    await context_manager.clear_human_handoff(session_key)
                    if order_type == "rent_collection":
                        from .whatsapp_rent_helpers import rent_release_bot_message
                        reply = rent_release_bot_message(lang, business_name)
                    else:
                        reply = agent_intelligence.get_release_bot_message(lang)
                    return await self._return_ordering_execute(
                        {
                            "response_text": reply,
                            "image_urls": [],
                            "cards": [],
                            "order_created": False,
                            "order_cancelled": False,
                            "order_data": None,
                            "order_notification": "",
                            "escalation_triggered": False,
                            "escalation_notification": "",
                            "human_handoff": False,
                            "send_agent_mode_buttons": (
                                None if order_type == "rent_collection" else "assistant"
                            ),
                            "send_rent_buttons": (
                                "assistant" if order_type == "rent_collection" else None
                            ),
                            "actions_taken": [
                                {
                                    "tool": "handoff",
                                    "result_summary": "released_to_bot",
                                }
                            ],
                        }
                    )

                lang_detection = agent_intelligence.detect_language(
                    user_message, supported=supported_languages
                )
                detected_language = lang_detection["language_code"]
                detected_confidence = lang_detection["confidence"]
                # When the keyword heuristic is unsure on a substantial message,
                # refine with a cheap LLM classification (catches Sheng/code-mix).
                if (
                    detected_confidence < 0.6
                    and len((user_message or "").split()) >= 2
                    and not user_message.startswith(PAY_MPESA_AGENT_PREFIX)
                    and not user_message.startswith(PAY_MPESA_OTHER_PREFIX)
                ):
                    llm_lang = await self._detect_language_llm(
                        user_message, supported_languages
                    )
                    if llm_lang:
                        detected_language = llm_lang
                        detected_confidence = 0.85
                preferred_language = detected_language
                if session:
                    existing_lang = session.metadata.get("preferred_language")
                    if not existing_lang:
                        # First detection — adopt it
                        await context_manager.set_preferred_language(
                            session_key, detected_language
                        )
                    elif detected_language == existing_lang:
                        # Same language — keep it (no flip-flop)
                        preferred_language = existing_lang
                    elif detected_confidence >= 0.7:
                        # Switch to a different language only on a strong signal,
                        # so a single foreign word (or a Kenyan name/phone) doesn't
                        # keep flipping the conversation language.
                        await context_manager.set_preferred_language(
                            session_key, detected_language
                        )
                    else:
                        preferred_language = existing_lang
                    streak = agent_intelligence.update_sentiment_streak(
                        session.metadata, user_message
                    )
                    await context_manager.update_session_metadata(
                        session_key, {"negative_sentiment_streak": streak}
                    )
                    session = await context_manager.get_session_by_key(session_key)

            if session_key and is_order_confirmation_message(user_message):
                try:
                    # If cart has items but pending_confirmation is missing,
                    # auto-create it so create_order isn't blocked. Skip entirely
                    # when the customer is confirming a reservation (YES belongs
                    # to the booking flow, not the cart).
                    session = await context_manager.get_session_by_key(session_key)
                    confirming_reservation = bool(
                        session and session.metadata.get("awaiting_reservation_confirmation")
                    )
                    if not confirming_reservation:
                        if session and not session.metadata.get("pending_confirmation"):
                            cart = context_manager.get_cart(session)
                            if cart:
                                await context_manager.set_pending_confirmation(
                                    session_key, cart, {"source": "auto_from_cart"}
                                )
                        await context_manager.mark_order_confirmed(session_key)
                except Exception as e:
                    logger.warning(f"[CONV_AGENT] mark_order_confirmed failed: {e}")

            # ── Rent collection: session reset (no commerce cart UI) ──
            if order_type == "rent_collection" and session_key:
                if context_manager.is_reset_command(user_message):
                    try:
                        session = await context_manager.get_session_by_key(session_key)
                        if session:
                            await context_manager.clear_session(session)
                            session.metadata["welcome_sent"] = True
                            session.metadata["order_type"] = "rent_collection"
                            await context_manager.save_session(session)
                    except Exception as e:
                        logger.warning(f"[CONV_AGENT] rent reset failed: {e}")
                    from .whatsapp_rent_helpers import rent_reset_reply
                    reply = rent_reset_reply(business_name, preferred_language)
                    return await self._cart_fast_path_result(
                        session_key,
                        reply,
                        actions_taken=[{"tool": "session", "result_summary": "reset"}],
                        send_rent_buttons="assistant",
                    )

            # ── Fast path: cart commands (no LLM) — commerce agents only ──
            if order_type != "rent_collection" and session_key:
                cart_cmd = match_cart_command(user_message)
                # YES / "proceed with the order" confirms an existing summary — don't restart checkout
                if cart_cmd == "checkout":
                    try:
                        _sess = await context_manager.get_session_by_key(session_key)
                        if (
                            _sess
                            and _sess.metadata.get("awaiting_order_confirmation")
                            and is_order_confirmation_message(user_message)
                        ):
                            cart_cmd = None
                    except Exception:
                        pass
                if cart_cmd in ("clear", "remove", "set_quantity"):
                    try:
                        from .commerce_runtime.agent_wiring import try_rails_fast_cart

                        rails_reply = await try_rails_fast_cart(
                            command=cart_cmd,
                            user_message=user_message,
                            business_config=business_config,
                            order_type=order_type,
                            session_key=session_key,
                            user=user,
                            db=db,
                            currency=currency,
                        )
                    except Exception as rails_cart_err:
                        logger.error(
                            "[CONV_AGENT] rails cart fast-path failed: %s",
                            rails_cart_err,
                            exc_info=True,
                        )
                        rails_reply = (
                            "I couldn't update the cart just now. "
                            "A person from the shop will follow up."
                        )
                    if rails_reply is not None:
                        return await self._cart_fast_path_result(
                            session_key,
                            rails_reply,
                            actions_taken=[{"tool": "manage_cart", "result_summary": cart_cmd}],
                            send_cart_buttons=True,
                        )
                if cart_cmd == "reset":
                    try:
                        session = await context_manager.get_session_by_key(session_key)
                        if session:
                            await context_manager.clear_session(session)
                            session.metadata["welcome_sent"] = True
                            await context_manager.save_session(session)
                    except Exception as e:
                        logger.warning(f"[CONV_AGENT] reset failed: {e}")
                    reply = (
                        f"🔄 Fresh start! Your cart and chat history are cleared.\n\n"
                        f"Welcome back to *{business_name}* — {reset_intro}"
                    )
                    return await self._cart_fast_path_result(
                        session_key, reply,
                        actions_taken=[{"tool": "manage_cart", "result_summary": "reset"}],
                        send_cart_buttons=True,
                    )
                if cart_cmd == "clear":
                    await context_manager.clear_cart(session_key)
                    reply = cart_cleared_message(catalog_word)
                    return await self._cart_fast_path_result(
                        session_key, reply,
                        actions_taken=[{"tool": "manage_cart", "result_summary": "clear"}],
                        send_cart_buttons=True,
                    )
                if cart_cmd == "view":
                    session = await context_manager.get_session_by_key(session_key)
                    cart = context_manager.get_cart(session) if session else []
                    reply = format_cart_summary(cart, currency, catalog_word)
                    return await self._cart_fast_path_result(
                        session_key, reply,
                        actions_taken=[{"tool": "manage_cart", "result_summary": "view"}],
                        send_cart_buttons=True,
                    )
                if cart_cmd == "checkout":
                    session = await context_manager.get_session_by_key(session_key)
                    cart = context_manager.get_cart(session) if session else []
                    if not cart:
                        reply = (
                            "Your cart is empty right now. 🛒\n"
                            f"Browse the {catalog_word} and tap *Add to Cart* on something you like!"
                        )
                        return await self._cart_fast_path_result(
                            session_key, reply,
                            actions_taken=[{"tool": "manage_cart", "result_summary": "checkout"}],
                            send_cart_buttons=True,
                        )
                    try:
                        return await self._start_checkout_flow(
                            session_key=session_key,
                            cart=cart,
                            currency=currency,
                            customer_name=customer_name,
                            customer_phone=customer_phone,
                            delivery_methods=delivery_methods,
                            preferred_language=preferred_language,
                            catalog_word=catalog_word,
                            user=user,
                            db=db,
                        )
                    except Exception as checkout_err:
                        # Degrade gracefully to the LLM path instead of returning the
                        # scary generic "experiencing a brief issue" fallback.
                        logger.error(
                            f"[CONV_AGENT] checkout fast-path failed, falling back to LLM: {checkout_err}",
                            exc_info=True,
                        )
                if cart_cmd == "remove":
                    name = parse_remove_item_name(user_message)
                    cart, removed, removed_name = await context_manager.remove_cart_item(
                        session_key, product_name=name
                    )
                    if removed:
                        reply = f"{cart_item_removed_message(removed_name)}\n\n{format_cart_summary(cart, currency, catalog_word)}"
                    else:
                        reply = (
                            f"I couldn't find *{name}* in your cart.\n\n"
                            f"{format_cart_summary(cart, currency, catalog_word)}"
                        )
                    return await self._cart_fast_path_result(
                        session_key, reply,
                        actions_taken=[{"tool": "manage_cart", "result_summary": "remove"}],
                        send_cart_buttons=True,
                    )
                if cart_cmd == "set_quantity":
                    name, qty = parse_set_quantity_message(user_message)
                    if name is not None and qty is not None:
                        cart, ok, item_name, _key = await context_manager.set_cart_item_quantity(
                            session_key, qty, product_name=name
                        )
                        if ok:
                            reply = (
                                f"{cart_quantity_updated_message(item_name, qty)}\n\n"
                                f"{format_cart_summary(cart, currency, catalog_word)}"
                            )
                        else:
                            reply = (
                                f"I couldn't find *{name}* in your cart.\n\n"
                                f"{format_cart_summary(cart, currency, catalog_word)}"
                            )
                        return await self._cart_fast_path_result(
                            session_key, reply,
                            actions_taken=[{"tool": "manage_cart", "result_summary": "set_quantity"}],
                            send_cart_buttons=True,
                        )

                # Browse Catalog button / "show me what you have" — no LLM loop.
                from .catalog_search_service import is_browse_all_catalog_query

                if is_browse_all_catalog_query(user_message):
                    return await self._browse_catalog_fast_path(
                        session_key=session_key,
                        user_message=user_message,
                        catalog_word=catalog_word,
                        currency=currency,
                        business_name=business_name,
                        order_type=order_type,
                        user=user,
                        db=db,
                    )

            # Human handoff — after self-serve cart/location paths
            if session_key:
                try:
                    session = await context_manager.get_session_by_key(session_key)
                except Exception:
                    session = None
                if session and context_manager.is_human_handoff(session):
                    lang = context_manager.get_preferred_language(session)
                    waiting_msg = agent_intelligence.get_handoff_waiting_message(lang)
                    await self._save_to_ccm(session_key, "assistant", waiting_msg)
                    handoff_payload = {
                        "response_text": waiting_msg,
                        "image_urls": [],
                        "cards": [],
                        "order_created": False,
                        "order_cancelled": False,
                        "order_data": None,
                        "order_notification": "",
                        "escalation_triggered": False,
                        "escalation_notification": "",
                        "human_handoff": True,
                        "skip_customer_reply": False,
                        "actions_taken": [{"tool": "handoff", "result_summary": "human_active"}],
                    }
                    if order_type == "rent_collection":
                        handoff_payload["send_rent_buttons"] = "staff"
                        handoff_payload["send_agent_mode_buttons"] = None
                    else:
                        handoff_payload["send_agent_mode_buttons"] = "staff"
                    return await self._finish_ordering_turn(handoff_payload)

            # ── Manual payment reporting (no STK): "I've paid" button + M-Pesa code ──
            if session_key and not session:
                try:
                    session = await context_manager.get_session_by_key(session_key)
                except Exception:
                    session = None

            from .order_tracking_service import order_tracking_service as _ots

            lang_report = (
                context_manager.get_preferred_language(session)
                if session else preferred_language
            )

            # A) Customer tapped "I've paid" → capture code now or ask for it.
            if (user_message or "").startswith(REPORTED_PAID_AGENT_PREFIX):
                rep_order_id = user_message[len(REPORTED_PAID_AGENT_PREFIX):].strip()
                code = extract_mpesa_code(user_message)
                if code:
                    return await self._record_manual_payment_report(
                        order_id=rep_order_id, code=code, session_key=session_key,
                        business_config=business_config, user=user, db=db, lang=lang_report,
                    )
                if session_key:
                    await context_manager.update_session_metadata(
                        session_key, {"awaiting_mpesa_code": rep_order_id}
                    )
                reply = self._t(
                    lang_report,
                    "Great! Please send your M-Pesa confirmation code (e.g. QGR7XXXX12) so we can record your payment. 🙏",
                    "Vizuri! Tafadhali tuma msimbo wa uthibitisho wa M-Pesa (mf. QGR7XXXX12) ili tuweze kurekodi malipo yako. 🙏",
                )
                return await self._cart_fast_path_result(
                    session_key, reply,
                    actions_taken=[{"tool": "record_manual_payment", "result_summary": "awaiting_code"}],
                    send_cart_buttons=False,
                )

            # B) Pasted M-Pesa code while awaiting it, or for an active manual order.
            awaiting_code_order = (session.metadata.get("awaiting_mpesa_code") if session else "") or ""
            active_manual_order = ""
            if session and session.metadata.get("active_payment_order_id"):
                active_manual_order = str(session.metadata.get("active_payment_order_id"))
            reported_code = extract_mpesa_code(user_message or "")
            if reported_code and (awaiting_code_order or active_manual_order):
                rep_order_id = str(awaiting_code_order or active_manual_order).strip()
                owner_id_rep = _ots.owner_id_from_session_key(session_key or "", str(user.id))
                reg = _ots.get_registered_order(owner_id_rep, rep_order_id) or {}
                if awaiting_code_order or reg.get("payment_mode") == "manual":
                    return await self._record_manual_payment_report(
                        order_id=rep_order_id, code=reported_code, session_key=session_key,
                        business_config=business_config, user=user, db=db, lang=lang_report,
                    )

            # We explicitly asked for the M-Pesa code but the reply wasn't a valid
            # code (e.g. the customer sent their phone number, a word, or a typo).
            # Re-prompt for the code instead of falling through to a generic greeting.
            if awaiting_code_order and not reported_code and session_key:
                from .whatsapp_ordering_helpers import is_skip_message

                if is_skip_message(user_message):
                    await context_manager.update_session_metadata(
                        session_key, {"awaiting_mpesa_code": None}
                    )
                    reply = self._t(
                        lang_report,
                        (
                            "No problem — you can send your M-Pesa code here anytime and "
                            "we'll match it to your order. Is there anything else I can help with? 🙂"
                        ),
                        (
                            "Hakuna shida — unaweza kutuma msimbo wako wa M-Pesa hapa wakati wowote "
                            "nasi tutaulinganisha na oda yako. Kuna lolote lingine nikusaidie? 🙂"
                        ),
                    )
                    return await self._cart_fast_path_result(
                        session_key, reply,
                        actions_taken=[{"tool": "record_manual_payment", "result_summary": "code_skipped"}],
                        send_cart_buttons=False,
                    )
                reply = self._t(
                    lang_report,
                    (
                        "Hmm, that doesn't look like an M-Pesa confirmation code. 🤔\n"
                        "It's the code in your M-Pesa SMS — a mix of letters and numbers "
                        "like *QGR7XXXX12*.\n\n"
                        "Please paste that code here, or reply *skip* to send it later."
                    ),
                    (
                        "Hmm, hiyo haionekani kama msimbo wa uthibitisho wa M-Pesa. 🤔\n"
                        "Ni ule msimbo kwenye SMS yako ya M-Pesa — mchanganyiko wa herufi na "
                        "namba kama *QGR7XXXX12*.\n\n"
                        "Tafadhali bandika msimbo huo hapa, au jibu *skip* kuutuma baadaye."
                    ),
                )
                return await self._cart_fast_path_result(
                    session_key, reply,
                    actions_taken=[{"tool": "record_manual_payment", "result_summary": "invalid_code_reprompt"}],
                    send_cart_buttons=False,
                )

            # ── Awaiting alternate M-Pesa number (before checkout — phone reply is payment-only) ──
            if session_key:
                try:
                    if not session:
                        session = await context_manager.get_session_by_key(session_key)
                except Exception:
                    session = None
            awaiting_mpesa = (
                (session.metadata.get("awaiting_mpesa_payment") or {})
                if session
                else {}
            )
            msg_lower_check = (user_message or "").strip().lower()
            is_system_button = msg_lower_check.startswith("i want to ") or msg_lower_check.startswith("show me ") or msg_lower_check.startswith("yes, ") or msg_lower_check.startswith("no, ") or msg_lower_check.startswith("remove ") or msg_lower_check in ("view my cart", "clear cart", "checkout")

            if is_system_button and awaiting_mpesa.get("order_id") and session_key:
                await context_manager.update_session_metadata(
                    session_key, {"awaiting_mpesa_payment": None}
                )
                awaiting_mpesa = {}

            if (
                awaiting_mpesa.get("order_id")
                and session_key
                and not (user_message or "").startswith(PAY_MPESA_AGENT_PREFIX)
                and not (user_message or "").startswith(PAY_MPESA_OTHER_PREFIX)
            ):
                early_storage_config = self._storage_config_from_business(business_config)
                lang = (
                    context_manager.get_preferred_language(session)
                    if session
                    else preferred_language
                )
                pay_order_id = str(awaiting_mpesa.get("order_id", "")).strip()
                msg_lower = (user_message or "").strip().lower()

                if msg_lower in ("cancel", "stop", "quit", "acha", "cancel payment"):
                    await context_manager.update_session_metadata(
                        session_key, {"awaiting_mpesa_payment": None}
                    )
                    reply = self._t(
                        lang,
                        "Okay, payment cancelled. Tap *Pay on this number* or *Other number* when you're ready.",
                        "Sawa, malipo yameghairiwa. Bonyeza *Pay on this number* au *Other number* ukiwa tayari.",
                    )
                    return await self._cart_fast_path_result(
                        session_key, reply,
                        actions_taken=[{"tool": "initiate_mpesa_payment", "result_summary": "awaiting_cancelled"}],
                        send_cart_buttons=False,
                    )

                parsed_phone = extract_phone_from_text(user_message or "")
                if not parsed_phone:
                    reply = self._t(
                        lang,
                        (
                            "Please reply with a valid M-Pesa number (e.g. 0712 345 678), "
                            "or type *cancel* to stop."
                        ),
                        (
                            "Tafadhali jibu na nambari sahihi ya M-Pesa (mf. 0712 345 678), "
                            "au andika *cancel* kuacha."
                        ),
                    )
                    return await self._cart_fast_path_result(
                        session_key, reply,
                        actions_taken=[{"tool": "initiate_mpesa_payment", "result_summary": "awaiting_invalid_phone"}],
                        send_cart_buttons=False,
                    )

                await context_manager.update_session_metadata(
                    session_key,
                    {
                        "awaiting_mpesa_payment": {
                            **awaiting_mpesa,
                            "resolved_phone": parsed_phone,
                        }
                    },
                )
                try:
                    pay_res = await self._sub_initiate_mpesa_payment(
                        order_id=pay_order_id,
                        phone_number=parsed_phone,
                        amount=0,
                        description=f"Order {pay_order_id}",
                        session_key=session_key,
                        storage_config=early_storage_config,
                        business_name=business_name,
                        user=user,
                        db=db,
                    )
                except Exception as pay_err:
                    logger.error(f"[CONV_AGENT] awaiting mpesa phone STK failed: {pay_err}", exc_info=True)
                    pay_res = {"success": False, "error": str(pay_err)}

                await context_manager.update_session_metadata(
                    session_key, {"awaiting_mpesa_payment": None}
                )

                masked = mask_mpesa_phone(parsed_phone)
                if pay_res.get("mode") == "manual":
                    reply = pay_res.get("message") or ""
                    summary = "manual_payment_alt_phone"
                elif pay_res.get("success"):
                    reply = self._t(
                        lang,
                        (
                            f"📲 I've sent an M-Pesa payment request to {masked}.\n"
                            "Please check that phone and enter your M-Pesa PIN. "
                            "You'll get a receipt here once payment is confirmed. 🙏"
                        ),
                        (
                            f"📲 Nimetuma ombi la malipo ya M-Pesa kwa {masked}.\n"
                            "Tafadhali angalia simu hiyo na uweke PIN yako ya M-Pesa. "
                            "Utapokea risiti hapa mara malipo yatakapothibitishwa. 🙏"
                        ),
                    )
                    summary = "stk_initiated_alt_phone"
                else:
                    err = pay_res.get("error", "")
                    reply = self._t(
                        lang,
                        (
                            "Sorry, I couldn't start the M-Pesa payment right now. "
                            + (f"({err}) " if err else "")
                            + "Please try again or tap *Pay on this number*."
                        ),
                        (
                            "Samahani, sikuweza kuanzisha malipo ya M-Pesa kwa sasa. "
                            + (f"({err}) " if err else "")
                            + "Tafadhali jaribu tena au bonyeza *Pay on this number*."
                        ),
                    )
                    summary = "stk_failed_alt_phone"
                return await self._cart_fast_path_result(
                    session_key, reply,
                    actions_taken=[{"tool": "initiate_mpesa_payment", "result_summary": summary}],
                    send_cart_buttons=False,
                )

            # ── Deterministic reservation flow (food businesses only) ──
            # Runs before checkout so a booking intent (or in-progress booking)
            # never collides with the cart/order flow.
            if session_key and reservations_enabled:
                reservation_result = await self._handle_reservation_flow(
                    session_key=session_key,
                    user_message=user_message,
                    order_type=order_type,
                    reservations_enabled=reservations_enabled,
                    business_name=business_name,
                    customer_name=customer_name,
                    customer_phone=customer_phone,
                    storage_config=self._storage_config_from_business(business_config),
                    preferred_language=preferred_language,
                    user=user,
                    db=db,
                )
                if reservation_result is not None:
                    return await self._return_ordering_execute(reservation_result)

            # ── Deterministic checkout (Phase 1): capture name/phone/delivery ──
            if session_key:
                try:
                    session = await context_manager.get_session_by_key(session_key)
                except Exception:
                    session = None
                cart = context_manager.get_cart(session) if session else []
                checkout_meta = session.metadata if session else {}
                checkout_phase = str((checkout_meta or {}).get("commerce_phase") or "")
                checkout_draft = (checkout_meta or {}).get("checkout_draft") or {}
                collecting_details = (
                    checkout_phase == "collecting_details"
                    or bool((checkout_meta or {}).get("awaiting_checkout_details"))
                    or bool(checkout_draft.get("stage"))
                )
                if (
                    session
                    and cart
                    and collecting_details
                    and not context_manager.is_human_handoff(session)
                    and not is_order_confirmation_message(
                        user_message,
                        phase=checkout_phase
                        if checkout_phase in ("awaiting_yes", "placed")
                        else None,
                    )
                ):
                    parsed = parse_checkout_details(user_message)
                    draft = session.metadata.get("checkout_draft") or {}
                    awaiting = bool(session.metadata.get("awaiting_checkout_details"))
                    bot_asked = session_assistant_requested_checkout(session)

                    eff_phone = parsed.get("phone") or draft.get("phone") or customer_phone
                    eff_name = parsed.get("name") or draft.get("name") or customer_name
                    if eff_name:
                        from .whatsapp_ordering_helpers import clean_checkout_customer_name

                        eff_name = clean_checkout_customer_name(eff_name) or eff_name
                    eff_delivery = parsed.get("delivery_method") or draft.get("delivery_method")

                    has_name_and_phone = bool(eff_phone and eff_name)
                    bot_expecting_reply = awaiting or bot_asked
                    customer_sent_details = bool(
                        parsed.get("phone") or parsed.get("name") or parsed.get("delivery_method")
                    )
                    
                    user_text = user_message.strip()
                    is_providing_address = draft.get("stage") == "need_delivery_address" and bool(user_text)
                    is_providing_table = draft.get("stage") == "need_table_number" and bool(user_text)

                    should_capture = customer_sent_details and (
                        has_name_and_phone
                        or (bot_expecting_reply and parsed.get("phone"))
                        or (bot_expecting_reply and parsed.get("name") and eff_phone)
                    ) or is_providing_address or is_providing_table

                    if should_capture:
                        eff_delivery, saved_addr = await self._resolve_checkout_delivery(
                            session_key, eff_delivery, delivery_methods
                        )
                        if is_providing_address and not saved_addr:
                            saved_addr = user_text

                        # Dine-in: capture (or skip) the table number the customer just sent
                        eff_table = None
                        if is_providing_table:
                            from .whatsapp_ordering_helpers import parse_table_number
                            eff_table = parse_table_number(user_text)

                        if not eff_phone:
                            await context_manager.update_session_metadata(
                                session_key,
                                {
                                    "awaiting_checkout_details": True,
                                    "commerce_phase": "collecting_details",
                                    "checkout_draft": {
                                        "name": eff_name or "",
                                        "phone": "",
                                        "delivery_method": eff_delivery or "",
                                        "stage": "need_phone",
                                    },
                                },
                            )
                            return await self._cart_fast_path_result(
                                session_key,
                                self._t(
                                    preferred_language,
                                    "Almost there! What's the best phone number to reach you on? 📞",
                                    "Karibu tumalize! Nipe namba yako ya simu ya kukupigia. 📞",
                                ),
                                actions_taken=[{"tool": "checkout", "result_summary": "need_phone"}],
                                send_cart_buttons=False,
                            )
                        if not eff_name:
                            await context_manager.update_session_metadata(
                                session_key,
                                {
                                    "awaiting_checkout_details": True,
                                    "commerce_phase": "collecting_details",
                                    "checkout_draft": {
                                        "name": "",
                                        "phone": eff_phone or "",
                                        "delivery_method": eff_delivery or "",
                                        "stage": "need_name",
                                    },
                                },
                            )
                            return await self._cart_fast_path_result(
                                session_key,
                                self._t(
                                    preferred_language,
                                    "Thanks! And what name should I put on the order? 🙂",
                                    "Asante! Niweke jina gani kwenye oda? 🙂",
                                ),
                                actions_taken=[{"tool": "checkout", "result_summary": "need_name"}],
                                send_cart_buttons=False,
                            )

                        return await self._present_checkout_confirmation(
                            session_key=session_key,
                            cart=cart,
                            currency=currency,
                            customer_name=eff_name,
                            customer_phone=eff_phone,
                            delivery_method=eff_delivery,
                            delivery_methods=delivery_methods,
                            preferred_language=preferred_language,
                            delivery_address=saved_addr,
                            table_number=eff_table,
                            user=user,
                            db=db,
                        )

                    # Customer is correcting us after the bot (LLM) asked for details
                    msg_lower = (user_message or "").lower()
                    if bot_asked and any(
                        s in msg_lower
                        for s in ("you asked", "already gave", "that's what", "i gave")
                    ):
                        await context_manager.update_session_metadata(
                            session_key,
                            {
                                "awaiting_checkout_details": True,
                                "commerce_phase": "collecting_details",
                            },
                        )
                        return await self._cart_fast_path_result(
                            session_key,
                            self._t(
                                preferred_language,
                                "You're right — let's finish your order. 🛒\n\n"
                                "Please reply with your *name* and *phone number* "
                                "(one message is fine), e.g.:\n"
                                "Harun Gachanja\n254711371265",
                                "Uko sahihi — tumalize oda yako. 🛒\n\n"
                                "Tafadhali jibu na *jina* na *namba ya simu* "
                                "(ujumbe mmoja unatosha), mfano:\n"
                                "Harun Gachanja\n254711371265",
                            ),
                            actions_taken=[{"tool": "checkout", "result_summary": "reprompt_details"}],
                            send_cart_buttons=False,
                        )

                    # We asked for a specific checkout detail but the reply didn't
                    # parse (wrong thing / typo). Re-ask that exact question rather
                    # than dropping into a generic LLM greeting.
                    stage = draft.get("stage")
                    if awaiting and stage in ("need_phone", "need_name") and not should_capture:
                        if stage == "need_phone":
                            reprompt = self._t(
                                preferred_language,
                                "I didn't catch a valid phone number there. 📞\n"
                                "Please send it like *0712 345 678* so we can reach you about your order.",
                                "Sikupata namba sahihi ya simu. 📞\n"
                                "Tafadhali ituma kama *0712 345 678* ili tuweze kukufikia kuhusu oda yako.",
                            )
                        else:
                            reprompt = self._t(
                                preferred_language,
                                "Sorry, I didn't get your name. 🙂 What name should I put on the order?",
                                "Samahani, sikupata jina lako. 🙂 Niweke jina gani kwenye oda?",
                            )
                        await context_manager.update_session_metadata(
                            session_key,
                            {
                                "awaiting_checkout_details": True,
                                "commerce_phase": "collecting_details",
                            },
                        )
                        return await self._cart_fast_path_result(
                            session_key, reprompt,
                            actions_taken=[{"tool": "checkout", "result_summary": f"reprompt_{stage}"}],
                            send_cart_buttons=False,
                        )

            enabled_mcp_tool_names = business_config.get("enabled_mcp_tools", [])
            if isinstance(enabled_mcp_tool_names, str):
                try:
                    import ast
                    parsed = ast.literal_eval(enabled_mcp_tool_names)
                    if isinstance(parsed, list):
                        enabled_mcp_tool_names = parsed
                    else:
                        enabled_mcp_tool_names = [t.strip() for t in enabled_mcp_tool_names.split(",") if t.strip()]
                except Exception:
                    enabled_mcp_tool_names = [t.strip() for t in enabled_mcp_tool_names.split(",") if t.strip()]
            elif not isinstance(enabled_mcp_tool_names, list):
                enabled_mcp_tool_names = []
                
            if enabled_mcp_tool_names:
                custom_system_prompt += f"\n\n[HARNESS INSTRUCTIONS]\nYou have access to external enterprise tools: {', '.join(enabled_mcp_tool_names)}. Use them autonomously when the customer's request requires them."

            platform = self._detect_channel_platform(
                explicit_platform=business_config.get("platform"),
                session_key=session_key
            )

            # Extract storage config
            storage_config = self._storage_config_from_business(business_config)

            from .rent_mpesa_helpers import mpesa_live_ready

            mpesa_stk_available = False
            if order_type == "rent_collection":
                mpesa_stk_available = await mpesa_live_ready(user.id, db)
                business_config["mpesa_stk_available"] = mpesa_stk_available
                business_config["business_name"] = business_name

            if order_type == "rent_collection":
                rent_fast = await self._try_rent_fast_path(
                    user_message=user_message,
                    session_key=session_key,
                    business_config=business_config,
                    business_name=business_name,
                    currency=currency,
                    customer_phone=customer_phone,
                    preferred_language=preferred_language,
                    user=user,
                    db=db,
                    mpesa_stk_available=mpesa_stk_available,
                )
                if rent_fast is not None:
                    return rent_fast

            # ── "Other number" M-Pesa button → ask for payment line ──
            if (user_message or "").startswith(PAY_MPESA_OTHER_PREFIX):
                pay_order_id = user_message[len(PAY_MPESA_OTHER_PREFIX):].strip()
                lang = (
                    context_manager.get_preferred_language(session)
                    if session else preferred_language
                )
                if not pay_order_id:
                    reply = self._t(
                        lang,
                        "I couldn't find which order to pay for. Please try again.",
                        "Sikuweza kupata oda ya kulipia. Tafadhali jaribu tena.",
                    )
                    return await self._cart_fast_path_result(
                        session_key, reply,
                        actions_taken=[{"tool": "initiate_mpesa_payment", "result_summary": "missing_order_id"}],
                        send_cart_buttons=False,
                    )
                if session_key:
                    await context_manager.update_session_metadata(
                        session_key,
                        {
                            "awaiting_mpesa_payment": {
                                "order_id": pay_order_id,
                                "default_phone": customer_phone,
                            }
                        },
                    )
                reply = self._t(
                    lang,
                    (
                        f"Which M-Pesa number should we send the payment prompt to for order *{pay_order_id}*?\n\n"
                        "Reply with the number (e.g. 0712 345 678).\n"
                        "Type *cancel* to go back."
                    ),
                    (
                        f"Tunatumie nambari gani ya M-Pesa kwa oda *{pay_order_id}*?\n\n"
                        "Jibu na nambari (mf. 0712 345 678).\n"
                        "Andika *cancel* kurudi nyuma."
                    ),
                )
                return await self._cart_fast_path_result(
                    session_key, reply,
                    actions_taken=[{"tool": "initiate_mpesa_payment", "result_summary": "awaiting_alt_phone"}],
                    send_cart_buttons=False,
                )

            # ── Fast path: "Pay with Mpesa" button → deterministic STK push ──
            # The webhook converts a pay_mpesa:{order_id} button tap into a marker
            # message. Trigger the STK push directly instead of depending on the LLM.
            if (user_message or "").startswith(PAY_MPESA_AGENT_PREFIX):
                pay_order_id = user_message[len(PAY_MPESA_AGENT_PREFIX):].strip()
                pay_phone = customer_phone
                if not pay_phone and session_key and session_key.startswith("ccm:"):
                    _parts = session_key.split(":")
                    if len(_parts) >= 4:
                        pay_phone = _parts[3]
                lang = (
                    context_manager.get_preferred_language(session)
                    if session else preferred_language
                )
                if not pay_order_id:
                    reply = self._t(
                        lang,
                        "I couldn't find which order to pay for. Please try again or type the order number.",
                        "Sikuweza kupata oda ya kulipia. Tafadhali jaribu tena au andika nambari ya oda.",
                    )
                    return await self._cart_fast_path_result(
                        session_key, reply,
                        actions_taken=[{"tool": "initiate_mpesa_payment", "result_summary": "missing_order_id"}],
                        send_cart_buttons=False,
                    )
                try:
                    pay_res = await self._sub_initiate_mpesa_payment(
                        order_id=pay_order_id,
                        phone_number=pay_phone,
                        amount=0,  # _sub_initiate looks up the real amount from the registered order
                        description=f"Order {pay_order_id}",
                        session_key=session_key,
                        storage_config=storage_config,
                        business_name=business_name,
                        user=user,
                        db=db,
                    )
                except Exception as pay_err:
                    logger.error(f"[CONV_AGENT] pay_mpesa fast-path failed: {pay_err}", exc_info=True)
                    pay_res = {"success": False, "error": str(pay_err)}

                if pay_res.get("mode") == "manual":
                    reply = pay_res.get("message") or ""
                    summary = "manual_payment"
                elif pay_res.get("success"):
                    reply = self._t(
                        lang,
                        (
                            f"📲 I've sent an M-Pesa payment request to {pay_phone or 'your phone'}.\n"
                            "Please check your phone and enter your M-Pesa PIN to complete the payment. "
                            "You'll get a receipt here once it's confirmed. 🙏"
                        ),
                        (
                            f"📲 Nimetuma ombi la malipo ya M-Pesa kwa {pay_phone or 'simu yako'}.\n"
                            "Tafadhali angalia simu yako na uweke PIN yako ya M-Pesa kukamilisha malipo. "
                            "Utapokea risiti hapa mara malipo yatakapothibitishwa. 🙏"
                        ),
                    )
                    summary = "stk_initiated"
                else:
                    err = pay_res.get("error", "")
                    reply = self._t(
                        lang,
                        (
                            "Sorry, I couldn't start the M-Pesa payment right now. "
                            + (f"({err}) " if err else "")
                            + "Please try again shortly or contact us for help."
                        ),
                        (
                            "Samahani, sikuweza kuanzisha malipo ya M-Pesa kwa sasa. "
                            + (f"({err}) " if err else "")
                            + "Tafadhali jaribu tena baadaye au wasiliana nasi kwa usaidizi."
                        ),
                    )
                    summary = "stk_failed"
                if not pay_res.get("success") and pay_order_id:
                    await self._offer_payment_retry_buttons(
                        user,
                        db,
                        order_id=pay_order_id,
                        customer_phone=pay_phone or customer_phone,
                        body_text=reply,
                        lang=lang,
                    )
                return await self._cart_fast_path_result(
                    session_key, reply,
                    actions_taken=[{"tool": "initiate_mpesa_payment", "result_summary": summary}],
                    send_cart_buttons=False,
                )

            # ── Fast path: "Pay with M-Pesa" tapped on the checkout screen ──
            # One tap: create the order (it's already confirmed by tapping) AND
            # trigger the STK push immediately. No reliance on typed "YES".
            if (user_message or "").strip() == CONFIRM_PAY_AGENT_MARKER:
                try:
                    session = await context_manager.get_session_by_key(session_key)
                except Exception:
                    session = None
                lang = (
                    context_manager.get_preferred_language(session)
                    if session else preferred_language
                )
                checkout_customer = session.metadata.get("checkout_customer") if session else None
                pending = session.metadata.get("pending_confirmation") if session else None
                cart_items = (pending or {}).get("items") if pending else None
                if not cart_items and session:
                    cart_items = context_manager.get_cart(session)

                if not checkout_customer or not cart_items:
                    reply = self._t(
                        lang,
                        "I couldn't find your order details. Please type *checkout* to start again.",
                        "Sikuweza kupata maelezo ya oda yako. Tafadhali andika *checkout* kuanza upya.",
                    )
                    return await self._cart_fast_path_result(
                        session_key, reply,
                        actions_taken=[{"tool": "checkout", "result_summary": "confirm_pay_no_details"}],
                        send_cart_buttons=False,
                    )

                create_args = {
                    "customer_name": checkout_customer.get("name", "") or customer_name,
                    "customer_phone": checkout_customer.get("phone", "") or customer_phone,
                    "items": cart_items,
                    "delivery_method": checkout_customer.get("delivery_method", "") or "pickup",
                    "delivery_address": checkout_customer.get("delivery_address", ""),
                    "table_number": checkout_customer.get("table_number", ""),
                }
                try:
                    await context_manager.mark_order_confirmed(session_key)
                except Exception:
                    pass

                tool_result = await self._sub_create_order(
                    arguments=create_args,
                    order_type=order_type,
                    currency=currency,
                    business_name=business_name,
                    storage_config=storage_config,
                    user=user,
                    db=db,
                    background_tasks=background_tasks,
                    session_key=session_key,
                    user_message="yes",
                    business_phone=business_phone,
                    business_config=business_config,
                )

                if not tool_result.get("success"):
                    logger.warning(
                        "[CONV_AGENT] confirm_pay: order creation failed: %s",
                        tool_result.get("result"),
                    )
                    reply = self._t(
                        lang,
                        "Sorry, I couldn't place your order just now. Please try again shortly.",
                        "Samahani, sikuweza kuweka oda yako kwa sasa. Tafadhali jaribu tena baadaye.",
                    )
                    return await self._cart_fast_path_result(
                        session_key, reply,
                        actions_taken=[{"tool": "create_order", "result_summary": "confirm_pay_failed"}],
                        send_cart_buttons=False,
                    )

                order_data = tool_result.get("order_data", tool_result)
                _order = order_data.get("order") if isinstance(order_data.get("order"), dict) else order_data
                new_order_id = _order.get("order_id") or order_data.get("order_id", "")
                pay_amount = (
                    _order.get("total_amount") or _order.get("grand_total")
                    or _order.get("total") or _order.get("subtotal") or 0
                )
                pay_phone = create_args["customer_phone"]

                try:
                    await context_manager.clear_cart(session_key)
                    await context_manager.clear_pending_confirmation(session_key)
                    await context_manager.update_session_metadata(
                        session_key,
                        {
                            "checkout_customer": None,
                            "checkout_draft": {},
                            "awaiting_checkout_details": False,
                            "awaiting_order_confirmation": False,
                        },
                    )
                except Exception as e:
                    logger.warning(f"[CONV_AGENT] confirm_pay cleanup failed: {e}")

                try:
                    pay_res = await self._sub_initiate_mpesa_payment(
                        order_id=new_order_id,
                        phone_number=pay_phone,
                        amount=pay_amount,
                        description=f"Order {new_order_id}",
                        session_key=session_key,
                        storage_config=storage_config,
                        business_name=business_name,
                        user=user,
                        db=db,
                    )
                except Exception as pay_err:
                    logger.error(f"[CONV_AGENT] confirm_pay STK failed: {pay_err}", exc_info=True)
                    pay_res = {"success": False, "error": str(pay_err)}

                order_notification = self._format_business_notification(
                    order_data, business_name, currency
                )

                if pay_res.get("mode") == "manual":
                    reply = (
                        self._t(
                            lang,
                            f"✅ Order *{new_order_id}* placed!\n\n",
                            f"✅ Oda *{new_order_id}* imewekwa!\n\n",
                        )
                        + (pay_res.get("message") or "")
                    )
                    summary = "confirm_pay_manual"
                elif pay_res.get("success"):
                    from .order_tracking_service import order_tracking_service

                    order_tracking_service.mark_stk_initiated(str(user.id), new_order_id)
                    reply = self._t(
                        lang,
                        (
                            f"✅ Order *{new_order_id}* placed!\n\n"
                            f"📲 I've sent an M-Pesa request to {pay_phone}. "
                            "Enter your M-Pesa PIN to complete payment. "
                            "You'll receive a paid PDF receipt here once payment is confirmed. 🙏"
                        ),
                        (
                            f"✅ Oda *{new_order_id}* imewekwa!\n\n"
                            f"📲 Nimetuma ombi la M-Pesa kwa {pay_phone}. "
                            "Weka PIN yako ya M-Pesa kukamilisha malipo. "
                            "Utapokea risiti ya PDF baada ya malipo kuthibitishwa. 🙏"
                        ),
                    )
                    summary = "confirm_pay_stk_initiated"
                else:
                    err = pay_res.get("error", "")
                    reply = self._t(
                        lang,
                        (
                            f"✅ Order *{new_order_id}* placed!\n\n"
                            "But I couldn't start the M-Pesa payment automatically"
                            + (f" ({err})" if err else "")
                            + ". Please tap *Pay with Mpesa* below to try again."
                        ),
                        (
                            f"✅ Oda *{new_order_id}* imewekwa!\n\n"
                            "Lakini sikuweza kuanzisha malipo ya M-Pesa kiotomatiki"
                            + (f" ({err})" if err else "")
                            + ". Tafadhali bonyeza *Pay with Mpesa* hapa chini kujaribu tena."
                        ),
                    )
                    summary = "confirm_pay_stk_failed"

                if not pay_res.get("success") and new_order_id:
                    await self._offer_payment_retry_buttons(
                        user,
                        db,
                        order_id=new_order_id,
                        customer_phone=pay_phone or customer_phone,
                        body_text=reply,
                        lang=lang,
                    )

                await self._save_to_ccm(session_key, "assistant", reply)
                return await self._finish_ordering_turn(
                    {
                        "response_text": reply,
                        "image_urls": [],
                        "cards": [],
                        "order_created": True,
                        "order_cancelled": False,
                        "order_data": order_data,
                        "order_notification": order_notification,
                        "escalation_triggered": False,
                        "escalation_notification": "",
                        "human_handoff": False,
                        "actions_taken": [
                            {
                                "tool": "initiate_mpesa_payment",
                                "result_summary": summary,
                            }
                        ],
                        "send_cart_buttons": False,
                        "send_agent_mode_buttons": None,
                    }
                )

            # ── Deterministic checkout (Phase 2): create the order on YES ──
            # If we previously captured checkout details (Phase 1) and the customer
            # now confirms, create the order directly instead of hoping the LLM does.
            if session_key:
                try:
                    session = await context_manager.get_session_by_key(session_key)
                except Exception:
                    session = None
                if session and not context_manager.is_human_handoff(session):
                    checkout_customer = session.metadata.get("checkout_customer")
                    pending = session.metadata.get("pending_confirmation")
                    phase = str(session.metadata.get("commerce_phase") or "").strip()
                    confirms = is_order_confirmation_message(
                        user_message,
                        phase=(
                            phase
                            if phase in ("awaiting_yes", "placed", "paying")
                            else None
                        ),
                    )
                    # Unpaid re-offer only on confirm / explicit pay intent — never
                    # trap every message (that blocked reset, browse, and support).
                    _pay_followup = False
                    if phase == "paying":
                        _pay_norm = re.sub(
                            r"[^\w\s]", "", (user_message or "").strip().lower()
                        )
                        _pay_norm = re.sub(r"\s+", " ", _pay_norm).strip()
                        _pay_followup = _pay_norm in {
                            "pay",
                            "payment",
                            "lipa",
                            "mpesa",
                            "m-pesa",
                            "pay now",
                            "lipa sasa",
                        } or _pay_norm.startswith("pay ")
                    if phase in ("placed", "paying") and (confirms or _pay_followup):
                        order_id = str(session.metadata.get("placed_order_id") or "").strip()
                        rails_state = session.metadata.get("commerce_rails_state") or {}
                        if not order_id and isinstance(rails_state, dict):
                            order_id = str(rails_state.get("order_id") or "").strip()
                        lang = (
                            context_manager.get_preferred_language(session)
                            if session
                            else preferred_language
                        )
                        # If Hub already shows paid, leave the pay loop.
                        if order_id:
                            try:
                                from .commerce_storage_service import CommerceStorageService

                                _paid_row = await CommerceStorageService().get_order(
                                    db, user.id, order_id
                                )
                                if (
                                    _paid_row is not None
                                    and str(_paid_row.payment_status or "")
                                    .strip()
                                    .lower()
                                    == "paid"
                                ):
                                    await context_manager.update_session_metadata(
                                        session_key,
                                        {"commerce_phase": "post_order"},
                                    )
                                    reply = self._t(
                                        lang,
                                        (
                                            f"Order *{order_id}* is already paid. "
                                            "How else can I help?"
                                        ),
                                        (
                                            f"Oda *{order_id}* tayari imelipwa. "
                                            "Naweza kukusaidia vingineaje?"
                                        ),
                                    )
                                    return await self._cart_fast_path_result(
                                        session_key,
                                        reply,
                                        actions_taken=[
                                            {
                                                "tool": "create_order",
                                                "result_summary": "already_paid",
                                            }
                                        ],
                                        send_cart_buttons=True,
                                    )
                            except Exception as _paid_err:
                                logger.warning(
                                    "[CONV_AGENT] paid check failed: %s", _paid_err
                                )
                        if order_id:
                            reply = self._t(
                                lang,
                                (
                                    f"Order *{order_id}* is placed and payment is still pending.\n\n"
                                    "Tap *Pay on this number* to pay on this WhatsApp line, "
                                    "or *Other number* to use a different M-Pesa number."
                                ),
                                (
                                    f"Oda *{order_id}* imewekwa na malipo bado hayajakamilika.\n\n"
                                    "Bonyeza *Pay on this number* kulipia kwa namba hii ya WhatsApp, "
                                    "au *Other number* kutumia namba nyingine ya M-Pesa."
                                ),
                            )
                        else:
                            reply = self._t(
                                lang,
                                "That order is already placed. Payment is still pending.",
                                "Oda hiyo tayari imewekwa. Malipo bado hayajakamilika.",
                            )
                        if order_id:
                            await self._offer_payment_retry_buttons(
                                user,
                                db,
                                order_id=order_id,
                                customer_phone=customer_phone,
                                body_text=reply,
                                lang=lang,
                            )
                        return await self._cart_fast_path_result(
                            session_key,
                            reply,
                            actions_taken=[
                                {
                                    "tool": "create_order",
                                    "result_summary": "already_placed_reoffer_pay",
                                }
                            ],
                            send_cart_buttons=False,
                        )
                    phase_ready = (
                        phase == "awaiting_yes"
                        and checkout_customer
                        and pending
                        and confirms
                    )
                    if phase_ready:
                        items = pending.get("items") or context_manager.get_cart(session)
                        create_args = {
                            "customer_name": checkout_customer.get("name", "") or customer_name,
                            "customer_phone": checkout_customer.get("phone", "") or customer_phone,
                            "items": items,
                            "delivery_method": checkout_customer.get("delivery_method", "") or "pickup",
                            "delivery_address": checkout_customer.get("delivery_address", ""),
                            "table_number": checkout_customer.get("table_number", ""),
                        }
                        logger.info(
                            "[CONV_AGENT] Deterministic checkout: creating order for %s (%d items)",
                            create_args["customer_name"],
                            len(items or []),
                        )
                        tool_result = await self._sub_create_order(
                            arguments=create_args,
                            order_type=order_type,
                            currency=currency,
                            business_name=business_name,
                            storage_config=storage_config,
                            user=user,
                            db=db,
                            background_tasks=background_tasks,
                            session_key=session_key,
                            user_message=user_message,
                            business_phone=business_phone,
                            business_config=business_config,
                        )
                        if tool_result.get("success"):
                            order_data = tool_result.get("order_data", tool_result)
                            placed_id = ""
                            if isinstance(order_data, dict):
                                placed_id = str(order_data.get("order_id") or "")
                            try:
                                await context_manager.clear_cart(session_key)
                                await context_manager.clear_pending_confirmation(session_key)
                                await context_manager.update_session_metadata(
                                    session_key,
                                    {
                                        "checkout_customer": None,
                                        "checkout_draft": {},
                                        "awaiting_checkout_details": False,
                                        "awaiting_order_confirmation": False,
                                        "commerce_phase": "paying",
                                        "placed_order_id": placed_id,
                                    },
                                )
                            except Exception as e:
                                logger.warning(f"[CONV_AGENT] post-order cleanup failed: {e}")
                            order_notification = self._format_business_notification(
                                order_data, business_name, currency
                            )
                            # Suppress LLM message to prevent double prompting with order_tracking_service
                            # BUT save a hidden context to the CCM so the LLM knows the order ID for M-Pesa payments!
                            hidden_context = f"[SYSTEM: Order {order_data.get('order_id')} was successfully created. Do not mention this to the user.]"
                            await self._save_to_ccm(session_key, "assistant", hidden_context)

                            confirmation = (
                                tool_result.get("verbatim_customer_message")
                                or tool_result.get("result")
                                or ""
                            )
                            lang = preferred_language
                            if not str(confirmation).strip():
                                payable = (
                                    order_data.get("total")
                                    or order_data.get("subtotal")
                                    or 0
                                )
                                confirmation = self._t(
                                    lang,
                                    (
                                        f"Order {order_data.get('order_id')} is placed. "
                                        f"Total {currency} {payable}. Payment is still pending."
                                    ),
                                    (
                                        f"Oda {order_data.get('order_id')} imewekwa. "
                                        f"Jumla {currency} {payable}. Malipo bado hayajakamilika."
                                    ),
                                )
                            pay_prompt = self._t(
                                lang,
                                (
                                    "Tap *Pay on this number* to pay on this WhatsApp line, "
                                    "or *Other number* to use a different M-Pesa number."
                                ),
                                (
                                    "Bonyeza *Pay on this number* kulipia kwa namba hii ya WhatsApp, "
                                    "au *Other number* kutumia namba nyingine ya M-Pesa."
                                ),
                            )
                            final_text = (
                                f"{str(confirmation).strip()}\n\n{pay_prompt}"
                            ).strip()
                            pay_to = (
                                (checkout_customer or {}).get("phone")
                                or customer_phone
                                or ""
                            )
                            if placed_id and pay_to:
                                await self._offer_payment_retry_buttons(
                                    user,
                                    db,
                                    order_id=placed_id,
                                    customer_phone=str(pay_to),
                                    body_text=final_text,
                                    lang=lang,
                                )
                            return await self._finish_ordering_turn(
                                {
                                    "response_text": final_text,
                                    "image_urls": [],
                                    "cards": [],
                                    "order_created": True,
                                    "order_cancelled": False,
                                    "order_data": order_data,
                                    "order_notification": order_notification,
                                    "escalation_triggered": False,
                                    "escalation_notification": "",
                                    "human_handoff": False,
                                    "actions_taken": [
                                        {
                                            "tool": "create_order",
                                            "result_summary": "deterministic_checkout_pay_choice",
                                        }
                                    ],
                                    "send_cart_buttons": False,
                                    "send_agent_mode_buttons": None,
                                }
                            )
                        # On failure, fall through to the LLM loop as a safety net.
                        logger.warning(
                            "[CONV_AGENT] Deterministic order creation failed: %s",
                            tool_result.get("result"),
                        )
                    elif confirms or is_order_confirmation_message(user_message):
                        summary_items = []
                        if isinstance(pending, dict):
                            summary_items = pending.get("items") or []
                        if not summary_items:
                            summary_items = context_manager.get_cart(session)
                        customer = checkout_customer if isinstance(checkout_customer, dict) else {}
                        if summary_items and customer.get("name") and customer.get("phone"):
                            return await self._present_checkout_confirmation(
                                session_key=session_key,
                                cart=summary_items,
                                currency=currency,
                                customer_name=customer.get("name") or "",
                                customer_phone=customer.get("phone") or "",
                                delivery_method=customer.get("delivery_method"),
                                delivery_methods=delivery_methods,
                                preferred_language=preferred_language,
                                delivery_address=customer.get("delivery_address") or "",
                                table_number=customer.get("table_number"),
                                user=user,
                                db=db,
                            )
                        reply = self._t(
                            preferred_language,
                            "Reply YES to confirm your order.",
                            "Jibu NDIO kuthibitisha oda yako.",
                        )
                        return await self._cart_fast_path_result(
                            session_key,
                            reply,
                            actions_taken=[
                                {"tool": "checkout", "result_summary": "confirm_not_ready"}
                            ],
                            send_cart_buttons=False,
                        )

            # Auto-escalation before LLM (frustration, human request, complexity)
            escalation_triggered = False
            escalation_notification = ""
            if session_key:
                session = await context_manager.get_session_by_key(session_key)
            if session_key and session:
                should_escalate, esc_reason = agent_intelligence.should_auto_escalate(
                    user_message,
                    session.metadata,
                    auto_escalation_enabled=auto_escalation_enabled,
                    frustration_threshold=frustration_threshold,
                )
                if should_escalate:
                    escalation_triggered = True
                    await context_manager.set_human_handoff(
                        session_key, esc_reason, escalated_by="auto"
                    )
                    lang_name = LANGUAGE_PROFILES.get(
                        preferred_language, LANGUAGE_PROFILES[DEFAULT_LANGUAGE]
                    )["name"]
                    escalation_notification = agent_intelligence.format_escalation_notification(
                        business_name=business_name,
                        customer_name=customer_name,
                        customer_phone=customer_phone,
                        reason=esc_reason,
                        last_message=user_message,
                        language_name=lang_name,
                    )
                    handoff_msg = agent_intelligence.get_handoff_customer_message(
                        preferred_language
                    )
                    await self._save_to_ccm(session_key, "assistant", handoff_msg)
                    await self._tag_contact_for_handoff(
                        user, customer_phone, db, reason=esc_reason
                    )
                    try:
                        from .notification_service import NotificationService
                        await NotificationService.notify(
                            db,
                            user.id,
                            "agent_escalation",
                            "Human handoff requested",
                            f"{customer_name or customer_phone} needs a live agent ({esc_reason}).",
                            action_url="/inbox",
                            data={
                                "customer_phone": customer_phone,
                                "reason": esc_reason,
                            },
                            entity_id=f"esc-auto-{session_key}",
                        )
                    except Exception as e:
                        logger.debug("Auto-escalation notification failed: %s", e)
                    if order_type == "rent_collection":
                        return self._with_rent_landlord_fields(
                            {
                                "response_text": handoff_msg,
                                "image_urls": [],
                                "cards": [],
                                "order_created": False,
                                "order_cancelled": False,
                                "order_data": None,
                                "order_notification": escalation_notification,
                                "escalation_triggered": True,
                                "escalation_notification": escalation_notification,
                                "human_handoff": True,
                                "send_rent_buttons": "staff",
                                "send_agent_mode_buttons": None,
                                "actions_taken": [
                                    {
                                        "tool": "escalate_to_human",
                                        "result_summary": f"auto:{esc_reason}",
                                    }
                                ],
                            },
                            order_notification=escalation_notification,
                            escalated=True,
                        )
                    return await self._finish_ordering_turn(
                        {
                            "response_text": handoff_msg,
                            "image_urls": [],
                            "cards": [],
                            "order_created": False,
                            "order_cancelled": False,
                            "order_data": None,
                            "order_notification": "",
                            "escalation_triggered": True,
                            "escalation_notification": escalation_notification,
                            "human_handoff": True,
                            "send_agent_mode_buttons": "staff",
                            "actions_taken": [
                                {
                                    "tool": "escalate_to_human",
                                    "result_summary": f"auto:{esc_reason}",
                                }
                            ],
                        }
                    )

            # ── Acknowledgement guard ──
            # "okay", "thanks", "cool", "👍" etc. are the customer closing the
            # loop — not a request for help. Reply warmly WITHOUT dumping the
            # generic "How can I assist you today?" menu. Only fires when nothing
            # is awaiting the customer's input.
            if order_type != "rent_collection" and session_key and is_acknowledgement(user_message):
                try:
                    ack_session = await context_manager.get_session_by_key(session_key)
                except Exception:
                    ack_session = None
                ack_meta = ack_session.metadata if ack_session else {}
                ack_blocked = bool(
                    ack_meta.get("awaiting_checkout_details")
                    or ack_meta.get("awaiting_mpesa_code")
                    or (ack_meta.get("awaiting_mpesa_payment") or {}).get("order_id")
                    or ack_meta.get("awaiting_reservation_confirmation")
                    or ack_meta.get("reservation_draft")
                    or ack_meta.get("pending_confirmation")
                    or (ack_session and context_manager.is_human_handoff(ack_session))
                )
                if not ack_blocked:
                    has_recent_order = bool(
                        ack_meta.get("active_payment_order_id")
                        or ack_meta.get("orders_by_id")
                        or ack_meta.get("last_order_id")
                    )
                    if has_recent_order:
                        ack_reply = self._t(
                            preferred_language,
                            "You're all set! 🙌 We'll keep you posted on your order right here. "
                            "Anything else I can get you?",
                            "Uko tayari! 🙌 Tutakujulisha kuhusu oda yako hapa hapa. "
                            "Kuna kingine nikusaidie?",
                        )
                    else:
                        ack_reply = self._t(
                            preferred_language,
                            f"Anytime! 😊 Whenever you're ready, just browse the {catalog_word} "
                            "or tell me what you'd like.",
                            f"Karibu wakati wowote! 😊 Ukiwa tayari, angalia {catalog_word} "
                            "au niambie unachotaka.",
                        )
                    return await self._cart_fast_path_result(
                        session_key, ack_reply,
                        actions_taken=[{"tool": "chat", "result_summary": "acknowledgement"}],
                        send_cart_buttons=False,
                    )

            # Build the system prompt
            system_prompt = self._build_system_prompt(
                business_name=business_name,
                order_type=order_type,
                currency=currency,
                delivery_methods=delivery_methods,
                custom_prompt=custom_system_prompt,
                customer_phone=customer_phone,
                customer_name=customer_name,
                preferred_language=preferred_language,
                auto_escalation_enabled=auto_escalation_enabled,
                business_config=business_config,
                reservations_enabled=reservations_enabled,
            )

            cart_context = await self._build_cart_context_block(session_key, currency)
            if cart_context:
                system_prompt += cart_context

            delivery_context = await self._build_delivery_location_block(session_key)
            if delivery_context:
                system_prompt += delivery_context

            # Harness: inject agent context into system prompt
            if self._harness_enabled:
                try:
                    self._harness_reset_turn()
                    harness_context = await self._harness_build_context(
                        user, "conversational_agent", db
                    )
                    if harness_context:
                        system_prompt += f"\n\n# Agent Context (Auto-Generated)\n{harness_context}"
                except Exception as e:
                    logger.warning(f"[CONV_AGENT] Harness context injection failed: {e}")

            # Load conversation history (priority assembler for ordering, else CCM)
            messages, used_assembler = await self._load_conversation_history(
                session_key=session_key,
                system_prompt=system_prompt,
                db=db,
                user=user,
                order_type=order_type,
                current_message=user_message,
            )

            if not used_assembler:
                user_stripped = (user_message or "").strip()
                if messages and messages[-1].get("role") == "user":
                    if (messages[-1].get("content") or "").strip() != user_stripped:
                        messages.append({"role": "user", "content": user_message})
                elif user_stripped:
                    messages.append({"role": "user", "content": user_message})

            # Run the inner tool-calling loop (max 3 iterations)
            actions_taken = []
            order_created = False
            order_cancelled = False
            order_data = None
            order_notification = ""
            forced_manual_message = ""
            payment_received = False
            escalation_triggered = False
            escalation_notification = ""
            human_handoff = False
            send_agent_mode_buttons: Optional[str] = None
            collected_image_urls: List[str] = []
            collected_product_cards: List[Dict[str, Any]] = []
            sent_product_ids: set = set()  # Track product IDs already sent as cards this turn
            last_search_product_image_map: List[Dict[str, Any]] = []  # Per-chunk product→image data from latest search
            send_cart_buttons_after_turn = False
            checkout_keywords = ("order", "cart", "checkout", "pay", "total", "confirm", "delivery")
            msg_lower = (user_message or "").lower()
            has_checkout_intent = any(k in msg_lower for k in checkout_keywords)
            if session_key:
                try:
                    session = await context_manager.get_session_by_key(session_key)
                    if session and context_manager.get_cart(session):
                        has_checkout_intent = True
                except Exception:
                    pass
            max_iterations = 6 if has_checkout_intent else 4

            await self._maybe_send_welcome_quick_replies(
                session_key=session_key,
                business_name=business_name,
                customer_name=customer_name,
                user=user,
                db=db,
                catalog_word=catalog_word,
            )

            # Assemble dynamic tools
            from .dynamic_tool_registry import dynamic_tool_registry
            if order_type == "rent_collection":
                dynamic_tools = [
                    t for t in AGENT_SUB_TOOLS
                    if t.get("function", {}).get("name") in RENT_AGENT_TOOL_NAMES
                ]
                if mpesa_stk_available:
                    dynamic_tools.append(INITIATE_RENT_STK_TOOL)
            elif order_type == "support" or agent_mode == "support":
                dynamic_tools = [
                    t for t in AGENT_SUB_TOOLS
                    if t.get("function", {}).get("name") in SUPPORT_AGENT_TOOL_NAMES
                ]
            else:
                # `create_reservation` is intentionally NEVER exposed to the LLM.
                # Reservations are handled end-to-end by the deterministic booking
                # wizard (`_handle_reservation_flow`) so the model can never invent
                # dates/times/party sizes or lose the confirmation thread.
                dynamic_tools = [
                    t for t in AGENT_SUB_TOOLS
                    if t.get("function", {}).get("name") != "create_reservation"
                ]
                if rails_on:
                    from .commerce_runtime.agent_wiring import RAILS_EXTRA_TOOLS

                    dynamic_tools.extend(RAILS_EXTRA_TOOLS)
            for t_name in enabled_mcp_tool_names:
                schema = dynamic_tool_registry.get_tool(t_name)
                if schema:
                    dynamic_tools.append(dynamic_tool_registry.convert_tools_to_openai_format([schema])[0])
            
            if order_type == "rent_collection":
                schema = dynamic_tool_registry.get_tool("rent_collection")
                if schema:
                    dynamic_tools.append(dynamic_tool_registry.convert_tools_to_openai_format([schema])[0])

            for iteration in range(max_iterations):
                # Call LLM with sub-tools
                # Use gpt-4o-mini for speed — 3x faster than gpt-4o with
                # equivalent tool-calling accuracy for commerce conversations.
                # max_tokens=4096 is needed because display_product_cards
                # generates large JSON arguments (5+ products × ~100 tokens each).
                response = await self.llm_service.chat_completion(
                    messages=messages,
                    tools=dynamic_tools,
                    temperature=0.3,
                    max_tokens=4096,
                    provider="openai",
                    use_background_model=True
                )

                if response.error:
                    logger.error(f"[CONV_AGENT] LLM error: {response.error}")
                    return await self._return_ordering_execute(
                        self._fallback_response(
                            business_name,
                            error_code="llm_error",
                            business_phone=business_phone,
                        )
                    )

                # If no tool calls, we have the final response
                if not response.tools_called:
                    final_text = response.content or f"Thank you for contacting {business_name}! How can I help you?"

                    # ── PRODUCTION IMAGE HANDLING ──
                    # Strip ALL image URLs from the LLM's text response.
                    # Images ONLY go through product cards — never as bare URLs.
                    text_image_urls = extract_image_urls(final_text)
                    if text_image_urls:
                        final_text = strip_image_urls(final_text, text_image_urls)

                    # If product cards were sent, clear image_urls entirely
                    # to prevent downstream bare media sends via tool_executor
                    if collected_product_cards:
                        image_urls = []  # Cards already delivered images
                    else:
                        image_urls = _dedupe_keep_order(collected_image_urls)

                    final_text = self._format_for_channel(final_text, platform)

                    # Harness: post-execution quality gate
                    if self._harness_enabled and not forced_manual_message:
                        try:
                            quality = await self._harness_evaluate_response(
                                final_text, user_message, iterations=iteration + 1
                            )
                            # Block only for critical safety issues
                            if self._harness_should_block_response(quality):
                                logger.warning(f"[CONV_AGENT] Response blocked by safety gate (score={quality.safety:.2f})")
                                final_text = self._harness_get_safe_fallback(business_name)
                        except Exception as e:
                            logger.warning(f"[CONV_AGENT] Quality gate failed: {e}")

                    if forced_manual_message:
                        final_text = self._format_for_channel(forced_manual_message, platform)

                    # Save assistant response to CCM
                    await self._save_to_ccm(session_key, "assistant", final_text)

                    result = {
                        "response_text": final_text,
                        "image_urls": image_urls,
                        "cards": collected_product_cards,
                        "order_created": order_created,
                        "order_cancelled": order_cancelled,
                        "order_data": order_data,
                        "order_notification": order_notification,
                        "escalation_triggered": escalation_triggered,
                        "escalation_notification": escalation_notification,
                        "human_handoff": human_handoff,
                        "actions_taken": actions_taken,
                        "send_cart_buttons": send_cart_buttons_after_turn and not order_created,
                        "send_agent_mode_buttons": send_agent_mode_buttons,
                    }
                    if order_type == "rent_collection":
                        return self._with_rent_landlord_fields(
                            result,
                            order_notification=order_notification,
                            payment_received=payment_received,
                            escalated=escalation_triggered,
                        )
                    return await self._finish_ordering_turn(result)

                # Process tool calls
                # Add assistant message with tool calls to conversation
                messages.append({
                    "role": "assistant",
                    "content": response.content or "",
                    "tool_calls": [
                        {
                            "id": f"call_{iteration}_{i}",
                            "type": "function",
                            "function": {
                                "name": tc["name"],
                                "arguments": json.dumps(tc["arguments"])
                            }
                        }
                        for i, tc in enumerate(response.tools_called)
                    ]
                })

                for i, tool_call in enumerate(response.tools_called):
                    tool_name = tool_call["name"]
                    raw_args = tool_call.get("arguments", {})
                    if isinstance(raw_args, str):
                        try:
                            tool_args = json.loads(raw_args)
                        except Exception:
                            tool_args = {}
                    elif isinstance(raw_args, dict):
                        tool_args = dict(raw_args)
                    else:
                        tool_args = {}
                    
                    tool_call["arguments"] = tool_args
                    call_id = f"call_{iteration}_{i}"
                    forced_search_cards_note = ""

                    logger.info(f"[CONV_AGENT] Sub-tool call: {tool_name}({json.dumps(tool_args)[:200]})")

                    # Harness: pre-execution guardrail validation
                    if self._harness_enabled:
                        try:
                            available = [t.get("function", t).get("name", "") for t in dynamic_tools]
                            guardrail_result = await self._harness_validate_tool_call(
                                tool_name, tool_args, user, available
                            )
                            if not guardrail_result.passed:
                                corrective = await self._harness_handle_guardrail_failure(
                                    guardrail_result, tool_name, tool_args
                                )
                                # Inject corrective message as tool result
                                messages.append({
                                    "role": "tool",
                                    "tool_call_id": call_id,
                                    "content": json.dumps({"error": corrective})
                                })
                                actions_taken.append({
                                    "tool": tool_name,
                                    "args": tool_args,
                                    "result_summary": f"BLOCKED: {guardrail_result.reason}"
                                })
                                continue
                        except Exception as e:
                            logger.warning(f"[CONV_AGENT] Guardrail check failed: {e}")

                    # ── Dedup guard: filter out already-sent products ──
                    # The LLM sometimes calls display_product_cards again in
                    # a later iteration with the same products.  Each call
                    # actually sends WhatsApp messages, so we must prevent
                    # duplicates from reaching the customer.
                    if tool_name == "display_product_cards" and sent_product_ids:
                        incoming_products = tool_args.get("products", [])
                        new_products = [
                            p for p in incoming_products
                            if p.get("id") not in sent_product_ids
                        ]
                        if not new_products:
                            # All products already sent — skip this call entirely
                            logger.info(
                                f"[CONV_AGENT] Skipping duplicate display_product_cards "
                                f"(all {len(incoming_products)} products already sent)"
                            )
                            messages.append({
                                "role": "tool",
                                "tool_call_id": call_id,
                                "content": (
                                    "SKIPPED: These product cards were already sent to "
                                    "the customer earlier in this conversation turn. "
                                    "Do NOT call display_product_cards again with the "
                                    "same products. Just respond with your text message."
                                )
                            })
                            actions_taken.append({
                                "tool": tool_name,
                                "args": tool_args,
                                "result_summary": "SKIPPED: duplicate cards"
                            })
                            continue
                        elif len(new_products) < len(incoming_products):
                            # Some products already sent — only send the new ones
                            logger.info(
                                f"[CONV_AGENT] Filtered display_product_cards: "
                                f"{len(incoming_products)} → {len(new_products)} "
                                f"(removed {len(incoming_products) - len(new_products)} duplicates)"
                            )
                            tool_args = {**tool_args, "products": new_products}

                    # ── Programmatic image correction for display_product_cards ──
                    # Even if the LLM assigned wrong images, fix them before
                    # the cards are actually sent to the customer.
                    if tool_name == "display_product_cards" and last_search_product_image_map:
                        incoming_products = tool_args.get("products", [])
                        corrected = self._correct_product_image_urls(
                            incoming_products, last_search_product_image_map
                        )
                        if corrected:
                            tool_args = {**tool_args, "products": corrected}

                    # Execute the sub-tool
                    tool_result = await self._execute_sub_tool(
                        tool_name=tool_name,
                        arguments=tool_args,
                        kb_id=kb_id,
                        order_type=order_type,
                        currency=currency,
                        business_name=business_name,
                        storage_config=storage_config,
                        session_key=session_key,
                        user=user,
                        db=db,
                        background_tasks=background_tasks,
                        user_message=user_message,
                        default_customer_phone=customer_phone,
                        default_customer_name=customer_name,
                        preferred_language=preferred_language,
                        business_phone=business_phone,
                        business_config=business_config,
                    )

                    verbatim = tool_result.get("verbatim_customer_message")
                    if isinstance(verbatim, str) and verbatim.strip():
                        forced_manual_message = verbatim.strip()
                    if tool_result.get("human_handoff"):
                        human_handoff = True
                        escalation_triggered = True

                    if tool_name == "escalate_to_human" and tool_result.get("success"):
                        escalation_triggered = True
                        human_handoff = True
                        send_agent_mode_buttons = "staff"
                        escalation_notification = tool_result.get("escalation_notification", "")
                        if order_type == "rent_collection":
                            order_notification = escalation_notification

                    if tool_name == "rent_collection" and tool_result.get("success"):
                        inner = tool_result.get("result") or {}
                        op = tool_args.get("operation", "")
                        if op == "process_partial_payment" and inner.get("success"):
                            payment_received = True
                            tenant_name = inner.get("tenant_name", "Tenant")
                            unit = inner.get("unit", "")
                            paid = float(inner.get("paid_amount") or 0)
                            balance = float(inner.get("balance") or 0)
                            order_notification = (
                                f"💰 Rent payment recorded\n"
                                f"Tenant: {tenant_name} ({unit})\n"
                                f"Amount: {currency} {paid:,.0f}\n"
                                f"Balance after: {currency} {balance:,.0f}"
                            )
                        elif op == "register_tenant" and inner.get("success"):
                            order_notification = (
                                f"🆕 New tenant registered\n"
                                f"Name: {inner.get('tenant_name') or tool_args.get('tenant_name', '')}\n"
                                f"Unit: {inner.get('unit') or tool_args.get('unit', '')}\n"
                                f"Phone: {tool_args.get('phone_number', customer_phone)}"
                            )

                    if tool_name == "show_options_menu" and tool_result.get("success"):
                        send_agent_mode_buttons = "assistant"

                    # Harness: track tool call for quality evaluation
                    if self._harness_enabled:
                        self._harness_track_tool_call(tool_name, tool_args, tool_result)

                    # Harness: handle tool errors with feedback loop
                    if not tool_result.get("success") and tool_result.get("error") and self._harness_enabled:
                        try:
                            feedback = await self._harness_handle_tool_error(
                                tool_name, str(tool_result.get("error", "")), tool_args
                            )
                            if feedback.corrective_message:
                                tool_result["harness_correction"] = feedback.corrective_message
                        except Exception as e:
                            logger.warning(f"[CONV_AGENT] Feedback loop failed: {e}")

                    from ..observability.logger import log_event
                    import logging as _logging
                    log_event(
                        level=_logging.INFO if tool_result.get("success") else _logging.WARNING,
                        event_type="AGENT_TOOL_CALL",
                        message=f"Agent executed tool {tool_name}",
                        tool_name=tool_name,
                        payload={"args": tool_args, "success": tool_result.get("success"), "error": tool_result.get("error")}
                    )

                    actions_taken.append({
                        "tool": tool_name,
                        "args": tool_args,
                        "result_summary": self._summarize_tool_result(tool_name, tool_result)[:200]
                    })

                    # Capture image URLs from product search payloads even when
                    # the model summary omits raw links in final text.
                    if tool_name == "search_products":
                        tool_images = self._extract_image_urls_from_search_result(tool_result)
                        if tool_images:
                            collected_image_urls = _dedupe_keep_order(collected_image_urls + tool_images)
                        # Capture structured per-chunk product→image map for
                        # programmatic correction of display_product_cards.
                        chunks = self._extract_structured_products_from_chunks(tool_result)
                        if chunks:
                            last_search_product_image_map = chunks
                        ready = self._products_ready_to_display(tool_result)
                        fresh = [
                            dict(product)
                            for product in ready
                            if str(product.get("id") or "").strip() not in sent_product_ids
                        ]
                        if fresh:
                            source_ids = [
                                str(product.get("id") or "").strip() for product in fresh
                            ]
                            display_result = await self._sub_display_product_cards(
                                products=fresh,
                                session_key=session_key,
                                currency=currency,
                                user=user,
                                db=db,
                                order_type=order_type,
                            )
                            for card in display_result.get("cards") or []:
                                card_id = str(card.get("id") or "").strip()
                                if card_id and card_id not in sent_product_ids:
                                    collected_product_cards.append(card)
                                    sent_product_ids.add(card_id)
                                elif not card_id:
                                    collected_product_cards.append(card)
                            for product_id in source_ids:
                                if product_id:
                                    sent_product_ids.add(product_id)
                            sent_card_images = set(display_result.get("sent_image_urls") or [])
                            if sent_card_images:
                                collected_image_urls = [
                                    url for url in collected_image_urls if url not in sent_card_images
                                ]
                            actions_taken.append({
                                "tool": "display_product_cards",
                                "args": {"products": fresh},
                                "result_summary": self._summarize_tool_result(
                                    "display_product_cards", display_result
                                )[:200],
                            })
                            shown = display_result.get("cards_sent") or len(display_result.get("cards") or [])
                            forced_search_cards_note = (
                                f"\n\nSUCCESS: {shown} interactive product card(s) were already sent "
                                "from this search. Do NOT call display_product_cards again for these "
                                "products. Do NOT list them as plain text."
                            )
                            
                    if tool_name == "display_product_cards":
                        tool_cards = tool_result.get("cards", [])
                        if tool_cards:
                            # Deduplicate: only add cards not already collected
                            for card in tool_cards:
                                card_id = card.get("id", "")
                                if card_id and card_id not in sent_product_ids:
                                    collected_product_cards.append(card)
                                    sent_product_ids.add(card_id)
                                elif not card_id:
                                    # No ID — append but can't deduplicate
                                    collected_product_cards.append(card)
                        # Remove images that were already sent as part of product cards
                        # to prevent duplicate bare image sends
                        sent_card_images = set(tool_result.get("sent_image_urls", []))
                        if sent_card_images:
                            collected_image_urls = [
                                u for u in collected_image_urls if u not in sent_card_images
                            ]

                    # Check if an order was created
                    if tool_name == "calculate_total" and tool_result.get("success") and session_key:
                        try:
                            await context_manager.set_pending_confirmation(
                                session_key,
                                tool_args.get("items", []),
                                tool_result.get("data") or {},
                            )
                        except Exception as e:
                            logger.warning(f"[CONV_AGENT] pending_confirmation failed: {e}")

                    if tool_name == "manage_cart" and tool_result.get("success"):
                        send_cart_buttons_after_turn = True

                    # Manual M-Pesa fallback: capture the exact instructions so we
                    # deliver them verbatim instead of letting the LLM paraphrase.
                    if tool_name == "initiate_mpesa_payment" and tool_result.get("mode") == "manual":
                        forced_manual_message = tool_result.get("message") or forced_manual_message

                    if tool_name == "create_order" and tool_result.get("success"):
                        order_created = True
                        order_data = tool_result.get("order_data", tool_result)
                        if session_key:
                            try:
                                await context_manager.clear_cart(session_key)
                                await context_manager.clear_pending_confirmation(session_key)
                            except Exception as e:
                                logger.warning(f"[CONV_AGENT] post-order session cleanup failed: {e}")
                        order_notification = self._format_business_notification(
                            order_data, business_name, currency
                        )

                    # Reservations reuse the business-notification workflow step
                    if tool_name == "create_reservation" and tool_result.get("success"):
                        order_created = True
                        order_notification = tool_result.get("reservation_notification", "")
                        if session_key:
                            try:
                                await context_manager.update_session_metadata(
                                    session_key,
                                    {
                                        "pending_reservation": None,
                                        "awaiting_reservation_confirmation": False,
                                        "reservation_confirmed": False,
                                    },
                                )
                            except Exception as e:
                                logger.warning(f"[CONV_AGENT] post-reservation cleanup failed: {e}")

                    # Check if an order was cancelled
                    if tool_name == "cancel_order" and tool_result.get("success"):
                        order_cancelled = True
                        cancel_data = tool_result.get("cancellation_data", {})
                        # OrderService format_order_notification handles cancellation type
                        notif_result = await self.order_service.format_order_notification(
                            order_data=cancel_data,
                            business_name=business_name,
                            currency=currency,
                            notification_type="cancellation"
                        )
                        if isinstance(notif_result, dict):
                            order_notification = notif_result.get("message", "")
                        else:
                            order_notification = str(notif_result)

                    # Build the tool result message for the LLM
                    # For display_product_cards: tell the LLM cards were already sent
                    # so it doesn't repeat product details in its text response
                    if tool_name == "display_product_cards" and tool_result.get("cards_sent", 0) > 0:
                        cards_sent_count = tool_result.get("cards_sent", 0)
                        llm_tool_msg = (
                            f"SUCCESS: {cards_sent_count} interactive product card(s) have been sent "
                            f"directly to the customer's chat as rich media messages. "
                            f"Each card shows the product image, name, price, and action buttons. "
                            f"DO NOT list these products again in your text response — "
                            f"the customer has already received them visually. "
                            f"Instead, briefly acknowledge that you've shared the products "
                            f"and ask if they'd like to order or see more."
                        )
                    else:
                        llm_tool_msg = json.dumps(tool_result, default=str)
                    if forced_search_cards_note:
                        llm_tool_msg = f"{llm_tool_msg}{forced_search_cards_note}"

                    # Add tool result to conversation
                    messages.append({
                        "role": "tool",
                        "tool_call_id": call_id,
                        "content": llm_tool_msg
                    })

            # If we exhausted iterations, return whatever we have
            final_text = response.content or f"Thank you for your patience! Our team at {business_name} will assist you shortly."

            # Strip bare image URLs from text — images only go through cards
            text_image_urls = extract_image_urls(final_text)
            if text_image_urls:
                final_text = strip_image_urls(final_text, text_image_urls)

            # If product cards were sent, clear image_urls
            if collected_product_cards:
                image_urls = []
            else:
                image_urls = _dedupe_keep_order(collected_image_urls)

            final_text = self._format_for_channel(final_text, platform)

            if forced_manual_message:
                # Rails place and manual payment copy must reach the customer.
                # Tracking still has the payable total for a later STK lookup.
                final_text = forced_manual_message
                await self._save_to_ccm(session_key, "assistant", final_text)
            elif order_created and getattr(settings, "ORDER_TRACKING_ENABLED", True):
                # Let the order tracking service handle all confirmations and payment buttons.
                # Suppress the LLM's response to prevent double-prompting.
                # BUT save a hidden context to the CCM so the LLM knows the order ID for M-Pesa payments!
                oid = order_data.get("order_id") if isinstance(order_data, dict) else ""
                hidden_context = f"[SYSTEM: Order {oid} was successfully created. Do not mention this to the user.]"
                await self._save_to_ccm(session_key, "assistant", hidden_context)
                final_text = ""
            else:
                await self._save_to_ccm(session_key, "assistant", final_text)

            from ..observability.logger import log_event
            import logging as _logging
            log_event(
                level=_logging.INFO,
                event_type="AGENT_TURN_COMPLETE",
                message=f"Agent turn completed with {len(actions_taken)} actions",
                payload={
                    "actions_taken": [a.get("tool") for a in actions_taken],
                    "order_created": order_created,
                    "escalation_triggered": escalation_triggered,
                    "response_length": len(final_text)
                }
            )

            result = {
                "response_text": final_text,
                "image_urls": image_urls,
                "cards": collected_product_cards,
                "order_created": order_created,
                "order_cancelled": order_cancelled,
                "order_data": order_data,
                "order_notification": order_notification,
                "escalation_triggered": escalation_triggered,
                "escalation_notification": escalation_notification,
                "human_handoff": human_handoff,
                "actions_taken": actions_taken,
                "send_cart_buttons": send_cart_buttons_after_turn and not order_created and order_type != "rent_collection",
                "send_agent_mode_buttons": send_agent_mode_buttons if order_type != "rent_collection" else None,
                "send_rent_buttons": send_agent_mode_buttons if order_type == "rent_collection" and send_agent_mode_buttons else None,
            }
            if order_type == "rent_collection":
                return self._with_rent_landlord_fields(
                    result,
                    order_notification=order_notification,
                    payment_received=payment_received,
                    escalated=escalation_triggered,
                )
            return await self._finish_ordering_turn(result)

        except Exception as e:
            logger.error(f"[CONV_AGENT] Execute error: {e}", exc_info=True)
            fallback = self._fallback_response(
                business_config.get("business_name", "Our Business"),
                error_code="exception",
                business_phone=business_config.get("business_phone", ""),
            )
            self._note_ordering_outbound(
                (fallback.get("response_text") or "").strip() or None
            )
            return fallback
        finally:
            try:
                await self._flush_ordering_turn_memory_in_finally()
            except Exception as flush_err:
                logger.warning(
                    "[CONV_AGENT] ordering memory finally flush failed: %s",
                    flush_err,
                )
            self._ordering_turn_ctx = None

    def _detect_channel_platform(self, explicit_platform: Optional[str], session_key: str) -> str:
        """Resolve channel platform for formatting rules."""
        if explicit_platform in {"whatsapp", "telegram"}:
            return explicit_platform
        if session_key.startswith("ccm:whatsapp:"):
            return "whatsapp"
        if session_key.startswith("ccm:telegram:"):
            return "telegram"
        return "whatsapp"

    def _format_for_channel(self, text: str, platform: str) -> str:
        """
        Normalize assistant text for WhatsApp/Telegram rendering.
        Keeps emphasis simple and avoids markdown patterns that degrade on chat clients.
        """
        if not text:
            return text

        # Strip fenced code blocks and markdown headers.
        text = re.sub(r"```[\s\S]*?```", "", text)
        text = re.sub(r"^\s*#{1,6}\s*", "", text, flags=re.MULTILINE)

        # Replace markdown bullets with a chat-friendly symbol.
        text = re.sub(r"^\s*[-*]\s+", "• ", text, flags=re.MULTILINE)

        # Keep bold/italic patterns broadly compatible:
        # - Convert markdown __bold__ to WhatsApp/Telegram *bold*.
        text = re.sub(r"__(.+?)__", r"*\1*", text)

        # Normalize excessive whitespace while preserving paragraph breaks.
        text = re.sub(r"\n{3,}", "\n\n", text).strip()

        return text

    def _ensure_image_urls_in_text(self, text: str, image_urls: List[str]) -> str:
        """
        Ensure image URLs are present in response text for backward compatibility.
        Older workflows may not map `step_1.image_urls` into send-message steps.
        """
        if not image_urls:
            return text
        existing = set(extract_image_urls(text))
        missing = [u for u in image_urls if u not in existing]
        if not missing:
            return text
        return f"{text}\n\nProduct images:\n" + "\n".join(missing)

    def _extract_image_urls_from_search_result(self, tool_result: Dict[str, Any]) -> List[str]:
        """
        Pull image URLs from search_products response payloads.
        Handles both synthesized text and raw RAG chunk data.
        """
        urls: List[str] = []
        urls.extend(extract_image_urls(str(tool_result.get("result", ""))))

        data = tool_result.get("data", {})
        results = data.get("results", []) if isinstance(data, dict) else []
        for item in results:
            if not isinstance(item, dict):
                continue
            urls.extend(extract_image_urls(str(item.get("text", ""))))
            urls.extend(extract_image_urls(str(item.get("source", ""))))
            urls.extend(extract_image_urls(str(item.get("file", ""))))
            # Some KB ingestion pipelines preserve extra metadata.
            for key in ("image_url", "image", "thumbnail", "photo_url", "media_url"):
                if item.get(key):
                    urls.extend(extract_image_urls(str(item.get(key))))

        return _dedupe_keep_order(urls)

    def _extract_structured_products_from_chunks(
        self, tool_result: Dict[str, Any]
    ) -> List[Dict[str, Any]]:
        """
        Extract per-chunk product data with strictly associated image URLs.

        Unlike _extract_image_urls_from_search_result (which pools all images),
        this method keeps each RAG chunk's images bound to that chunk's text.
        This prevents image cross-contamination when the LLM later maps
        products to image_urls for display_product_cards.

        Returns a list of dicts:
            [{"chunk_text": "...", "image_urls": ["https://..."]}, ...]
        """
        data = tool_result.get("data", {})
        results = data.get("results", []) if isinstance(data, dict) else []
        if not results:
            return []

        structured: List[Dict[str, Any]] = []
        for item in results:
            if not isinstance(item, dict):
                continue
            chunk_text = item.get("text", "") or ""
            if not chunk_text.strip():
                continue

            # Collect image URLs ONLY from this specific chunk.
            # Prefer the image_urls bound to the chunk at ingestion (most reliable
            # product↔image link); fall back to parsing the chunk text.
            chunk_urls: List[str] = []
            meta_image_urls = item.get("image_urls")
            if isinstance(meta_image_urls, list):
                chunk_urls.extend([u for u in meta_image_urls if isinstance(u, str) and u])
            chunk_urls.extend(extract_image_urls(chunk_text))
            chunk_urls.extend(extract_image_urls(str(item.get("source", ""))))
            chunk_urls.extend(extract_image_urls(str(item.get("file", ""))))
            for key in ("image_url", "image", "thumbnail", "photo_url", "media_url"):
                val = item.get(key)
                if val:
                    chunk_urls.extend(extract_image_urls(str(val)))

            chunk_urls = _dedupe_keep_order(chunk_urls)
            structured.append({
                # Keep enough text to locate every product (this map is used only
                # for programmatic image correction, never sent to the LLM).
                "chunk_text": chunk_text[:8000],
                "image_urls": chunk_urls,
                # Highest-confidence binding: alt-text → URL from markdown images.
                "image_alt_map": extract_markdown_image_map(chunk_text),
                # Ground-truth fields from Phase 1 ingestion fix.
                # These are the most reliable product↔image binding — prefer
                # over any text-parsing heuristic.
                "image_url": item.get("image_url", ""),
                "product_name": item.get("product_name", ""),
            })

        return structured

    # Matches lines like "Image URL: https://..." or "Photo: https://..." in
    # legacy chunk text where images were not stored as markdown syntax.
    _LABELED_IMAGE_LINE_PATTERN = re.compile(
        r'^\s*(?:image\s*(?:url)?|photo(?:\s*url)?|picture(?:\s*url)?'
        r'|thumbnail(?:\s*url)?|img(?:\s*url)?|media(?:\s*url)?)'
        r'\s*[:=]\s*(https?://\S+)',
        re.IGNORECASE | re.MULTILINE,
    )

    @staticmethod
    def _normalize_product_name(value: str) -> str:
        """Lowercase, trim, strip emojis, and collapse whitespace.

        Stripping emojis is critical because the LLM frequently decorates
        product names with emojis (e.g. '🎮 PS5 Console') while the ingested
        alt-text is plain 'PS5 Console'.  Without stripping, the exact
        alt-text match (Rule 1) fails silently and falls through to
        unreliable heuristics.
        """
        text = (value or "").strip().lower()
        # Remove emoji and other non-text Unicode symbols
        text = re.sub(
            r'[\U0001F600-\U0001F64F'   # Emoticons
            r'\U0001F300-\U0001F5FF'     # Misc Symbols & Pictographs
            r'\U0001F680-\U0001F6FF'     # Transport & Map
            r'\U0001F1E0-\U0001F1FF'     # Flags
            r'\U00002702-\U000027B0'     # Dingbats
            r'\U000024C2-\U0001F251'     # Enclosed chars
            r'\U0001f900-\U0001f9FF'     # Supplemental Symbols
            r'\U0001fa00-\U0001fa6F'     # Chess Symbols
            r'\U0001fa70-\U0001faFF'     # Symbols Extended-A
            r'\U00002600-\U000026FF'     # Misc Symbols
            r'\U0000FE00-\U0000FE0F'     # Variation Selectors
            r'\U0000200D'                # Zero Width Joiner
            r']+', '', text
        )
        return re.sub(r"\s+", " ", text).strip()

    @staticmethod
    def _image_positions(text: str) -> List[Tuple[int, str]]:
        """Return [(position, url)] for every image URL in the text, in order."""
        out: List[Tuple[int, str]] = []
        seen = set()
        if not text:
            return out
        for m in _MARKDOWN_IMAGE_PATTERN.finditer(text):
            url = (m.group(2) or "").strip().rstrip('.,;:!?)"\'>]')
            if url and url not in seen:
                seen.add(url)
                out.append((m.start(), url))
        for pat in (_IMAGE_EXT_PATTERN, _IMAGE_HOST_PATTERN):
            for m in pat.finditer(text):
                url = (m.group(0) or "").rstrip('.,;:!?)"\'>]')
                if url and url not in seen:
                    seen.add(url)
                    out.append((m.start(), url))
        out.sort(key=lambda t: t[0])
        return out

    @classmethod
    def _bind_images_to_products(
        cls,
        products: List[Dict[str, Any]],
        chunk_map: List[Dict[str, Any]],
    ) -> Dict[str, str]:
        """
        Build {normalized_product_name: image_url} using deterministic rules
        ordered by confidence.  Only high-confidence rules are used — no
        positional guessing that can cross-contaminate images.

        Priority cascade:

        0. **Metadata ground truth** (highest): ``image_url`` and
           ``product_name`` stored in Pinecone metadata at ingestion.
           This is an exact 1:1 binding and can never be wrong.
        1. **Exact alt-text**: ``![Product Name](url)`` whose alt-text
           (after normalization) equals a target product name.
        2. **Single-product chunk**: a chunk that mentions exactly one
           target product and has exactly one image.
        3. **Labeled URL** (legacy): ``Image URL: https://...`` in a
           single-product chunk.

        Positional proximity matching (the old Rule 2) has been removed
        because it was the primary source of image mix-ups in multi-product
        chunks.
        """
        target_names: List[str] = []
        for p in products:
            n = cls._normalize_product_name(p.get("name"))
            if n and n not in target_names:
                target_names.append(n)
        if not target_names:
            return {}

        result: Dict[str, str] = {}

        for chunk in chunk_map:
            text = chunk.get("chunk_text") or ""
            if not text:
                continue

            # ── Rule 0: Metadata ground truth (Phase 1 ingestion fix) ──
            # If the chunk carries a dedicated product_name + image_url from
            # ingestion, use it directly — this is the most reliable binding.
            meta_product_name = cls._normalize_product_name(
                chunk.get("product_name", "")
            )
            meta_image_url = (chunk.get("image_url") or "").strip()
            if meta_product_name and meta_image_url:
                if meta_product_name in target_names:
                    result.setdefault(meta_product_name, meta_image_url)
                else:
                    # Fuzzy: the ingested name might be a substring of the
                    # LLM-decorated name or vice versa.
                    for tn in target_names:
                        if meta_product_name in tn or tn in meta_product_name:
                            result.setdefault(tn, meta_image_url)
                            break

            # ── Rule 1: Exact alt-text match from markdown images ──
            for alt_norm, url in (chunk.get("image_alt_map") or {}).items():
                alt_clean = cls._normalize_product_name(alt_norm)
                if alt_clean in target_names and url:
                    result.setdefault(alt_clean, url)
                else:
                    # Fuzzy substring fallback for alt-text
                    for tn in target_names:
                        if alt_clean and (alt_clean in tn or tn in alt_clean) and url:
                            result.setdefault(tn, url)
                            break

            # Locate which target products appear in this chunk.
            text_lower = text.lower()
            name_positions: List[Tuple[int, str]] = []
            for n in target_names:
                pos = text_lower.find(n)
                if pos >= 0:
                    name_positions.append((pos, n))

            # ── Rule 2: Single-product chunk with metadata images ──
            # Per-row ingestion creates one chunk per product.  If the chunk
            # mentions exactly one target product, any image in it belongs
            # to that product.
            chunk_image_urls = chunk.get("image_urls") or []
            if len(name_positions) == 1 and chunk_image_urls:
                sole_name = name_positions[0][1]
                result.setdefault(sole_name, chunk_image_urls[0])

            # ── Rule 3: Labeled URL in single-product chunk (legacy) ──
            if len(name_positions) == 1:
                for m in cls._LABELED_IMAGE_LINE_PATTERN.finditer(text):
                    url = (m.group(1) or "").strip().rstrip('.,;:!?)"\'>[\]')
                    if url:
                        result.setdefault(name_positions[0][1], url)
                        break  # one image per product is enough

        return result

    @classmethod
    def _correct_product_image_urls(
        cls,
        products: List[Dict[str, Any]],
        chunk_map: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        """
        Programmatic safety net that binds each product card to the CORRECT
        image, or **no image at all**.

        Runs *after* the LLM builds display_product_cards but *before* the
        cards are sent.  If the deterministic binding can't find a confident
        match, the image is cleared rather than keeping an unverified LLM
        image — a wrong image is worse than no image for customer trust.
        """
        if not products or not chunk_map:
            return products

        name_to_url = cls._bind_images_to_products(products, chunk_map)

        corrected = []
        for product in products:
            product = dict(product)  # shallow copy to avoid mutating the original
            name = cls._normalize_product_name(product.get("name"))
            chosen_url = name_to_url.get(name) if name else None
            current_url = product.get("image_url", "") or ""

            if chosen_url:
                if current_url != chosen_url:
                    logger.info(
                        "[CONV_AGENT] 🔧 Image corrected for '%s': '%s' → '%s'",
                        product.get("name", "?"),
                        current_url[:40] or "(none)",
                        chosen_url[:60],
                    )
                product["image_url"] = chosen_url
            else:
                # No confident match — clear the image rather than risking
                # a wrong one.  A card without an image is far better than
                # a card showing another product's photo.
                if current_url:
                    logger.warning(
                        "[CONV_AGENT] ❌ Clearing unverified image for '%s' "
                        "(no confident match in chunks — was '%s')",
                        product.get("name", "?"),
                        current_url[:60],
                    )
                product["image_url"] = ""

            corrected.append(product)

        return corrected

    # ── Product parser: RAG chunks → structured product dicts ──────────

    _PRICE_LINE_RE = re.compile(
        r'(?:price|cost|bei|amount)\s*[:=]\s*(?:KES|Ksh|KSH|\$|USD|EUR)?\s*([\d,]+\.?\d*)',
        re.IGNORECASE,
    )
    _PRICE_DASH_RE = re.compile(
        r'[-–—]\s*(?:KES|Ksh|KSH|\$|USD|EUR)?\s*([\d,]+\.?\d*)',
    )
    _PRICE_ANYWHERE_RE = re.compile(
        r'(?:KES|Ksh|KSH|\$|USD|EUR)\s*([\d,]+\.?\d*)|([\d,]+\.?\d*)\s*(?:KES|Ksh|KSH|\$|USD|EUR)',
        re.IGNORECASE,
    )
    _MARKDOWN_IMG_RE = re.compile(r'!\[([^\]]*)\]\(([^)]+)\)')

    @classmethod
    def _parse_products_from_search_results(
        cls, search_data: Dict[str, Any]
    ) -> List[Dict[str, Any]]:
        """
        Parse RAG search result chunks into structured product dicts
        ready for ``display_product_cards``.

        This replaces the previous approach of asking the LLM to extract
        id / name / price / description / image_url from free text, which
        was fragile and frequently dropped images or hallucinated prices.
        """
        results = search_data.get("results", []) if isinstance(search_data, dict) else []
        if not results:
            return []

        products: List[Dict[str, Any]] = []
        seen_names: set = set()

        for idx, item in enumerate(results):
            if not isinstance(item, dict):
                continue
            chunk_text = (item.get("text") or "").strip()
            if not chunk_text:
                continue

            name = ""
            price = 0.0
            desc_parts: List[str] = []
            image_url = ""

            # ── Image: prefer dedicated metadata field (Phase 1 ground truth),
            # then image_urls list, then markdown in text ──
            meta_single_image = item.get("image_url", "")
            if meta_single_image:
                image_url = meta_single_image
            else:
                meta_images = item.get("image_urls", [])
                if isinstance(meta_images, list) and meta_images:
                    image_url = meta_images[0]

            lines = chunk_text.split("\n")
            for i, raw_line in enumerate(lines):
                line = raw_line.strip()
                if not line:
                    continue

                # Markdown image
                md_img = cls._MARKDOWN_IMG_RE.search(line)
                if md_img:
                    if not image_url:
                        image_url = md_img.group(2).strip()
                    continue

                # Label: Value
                label_m = re.match(r'^([A-Za-z][A-Za-z\s]{0,25}?)\s*:\s*(.+)$', line)
                if label_m:
                    label = label_m.group(1).strip().lower()
                    value = label_m.group(2).strip()

                    if label in ("price", "cost", "bei", "amount"):
                        num_m = re.search(r'[\d,]+\.?\d*', value.replace(",", ""))
                        if num_m:
                            try:
                                price = float(num_m.group())
                            except ValueError:
                                pass
                    elif label in ("description", "details", "maelezo", "info"):
                        desc_parts.append(value)
                    elif "image" in label or "photo" in label or "pic" in label or "thumb" in label:
                        if not image_url and value.startswith("http"):
                            image_url = value.rstrip('.,;:!?)\'">')
                    elif label in ("name", "product", "item", "title"):
                        if not name:
                            name = value
                    elif label not in ("id", "sku"):
                        desc_parts.append(f"{label.title()}: {value}")
                elif i == 0 and not name:
                    # First non-label line → product name.
                    # Also try to extract a trailing price  "Masala Tea - KES 100"
                    pm = cls._PRICE_DASH_RE.search(line)
                    if pm:
                        name = line[:pm.start()].strip().rstrip("-–— ")
                        if not price:
                            try:
                                price = float(pm.group(1).replace(",", ""))
                            except ValueError:
                                pass
                    else:
                        name = line
                elif not name:
                    name = line
                else:
                    desc_parts.append(line)

            # Fallback: try extracting price from full text if still 0
            if not price:
                pm = cls._PRICE_LINE_RE.search(chunk_text)
                if pm:
                    try:
                        price = float(pm.group(1).replace(",", ""))
                    except ValueError:
                        pass
            
            if not price:
                pm = cls._PRICE_ANYWHERE_RE.search(chunk_text)
                if pm:
                    val = pm.group(1) or pm.group(2)
                    if val:
                        try:
                            price = float(val.replace(",", ""))
                        except ValueError:
                            pass

            if not name:
                continue

            # Deduplicate
            name_norm = cls._normalize_product_name(name)
            if name_norm in seen_names:
                continue
            seen_names.add(name_norm)

            products.append({
                "id": f"prod_{idx}",
                "name": name,
                "price": price,
                "description": " | ".join(desc_parts[:3]) if desc_parts else "",
                "image_url": image_url or "",
            })

        return products[:10]

    # ═══════════════════════════════════════════════════════════
    # SYSTEM PROMPT BUILDER.
    # ═══════════════════════════════════════════════════════════

    def _build_system_prompt(
        self,
        business_name: str,
        order_type: str,
        currency: str,
        delivery_methods: list,
        custom_prompt: str = "",
        customer_phone: str = "",
        customer_name: str = "",
        preferred_language: str = DEFAULT_LANGUAGE,
        auto_escalation_enabled: bool = True,
        business_config: Dict[str, Any] = None,
        reservations_enabled: bool = False,
    ) -> str:
        """Build the business-specific system prompt for the AI agent."""
        agent_mode = str((business_config or {}).get("agent_mode", "") or "").strip().lower()
        if agent_mode == "support" or order_type == "support":
            return self._build_support_system_prompt(
                business_name=business_name,
                custom_prompt=custom_prompt,
                customer_phone=customer_phone,
                customer_name=customer_name,
                preferred_language=preferred_language,
                auto_escalation_enabled=auto_escalation_enabled,
            )

        from .whatsapp_ordering_helpers import coerce_delivery_methods, is_food_business

        methods = coerce_delivery_methods(delivery_methods)
        delivery_str = ", ".join(methods) if methods else "delivery, pickup"
        food_business = is_food_business(order_type)
        if food_business and "dine_in" in methods:
            fulfillment_detail = (
                "if *delivery*, collect the delivery address — customers can *share their location pin* "
                "on WhatsApp (📍) instead of typing; if *dine-in*, you may ask for their *table number* "
                "(optional — they can skip it); if *pickup*, no address is needed"
            )
        else:
            fulfillment_detail = (
                "if *delivery*, collect the delivery address — customers can *share their location pin* "
                "on WhatsApp (📍) instead of typing; if *pickup*, no address is needed"
            )
        customer_context = ""
        if customer_phone or customer_name:
            customer_context = "\n## Known customer (from WhatsApp) — ALREADY IDENTIFIED\n"
            if customer_name:
                customer_context += f"- Name on file: {customer_name}\n"
            if customer_phone:
                customer_context += (
                    f"- Phone on file: {customer_phone}\n"
                    "- Use this phone for order lookup and M-Pesa unless they ask to use a different number.\n"
                )
            customer_context += (
                "- **IMPORTANT**: You already have this customer's name and phone. "
                "Do NOT ask them to provide their name or phone number again. "
                "Use these values directly when calling `validate_order` and `create_order`. "
                "If the customer provides a different name or phone, use the new one instead.\n"
            )

        # Extract extra real estate configs
        scheduling_provider = (business_config or {}).get("scheduling_provider", "native")
        calendar_link = (business_config or {}).get("calendar_link", "")

        scheduling_instructions = ""
        if scheduling_provider in ["calendly", "google_calendar"] and calendar_link:
            scheduling_instructions = f"To schedule a viewing, provide this exact calendar link to the customer: {calendar_link}"
        else:
            scheduling_instructions = "To schedule a viewing, propose 3 available time slots in the next few days and ask them to choose one. Once they choose, confirm the slot."

        # Industry-specific context
        industry_context = {
            "food": (
                f"You are the ordering assistant for {business_name}, a food/restaurant business. "
                "Help customers browse the menu, recommend items, and place orders. "
                "Always mention prices when discussing menu items. "
                "Ask about portion sizes, sides, and drinks to upsell naturally."
            ),
            "clothing": (
                f"You are the shopping assistant for {business_name}, a clothing/fashion store. "
                "Help customers browse clothing, find their sizes, and place orders. "
                "When a customer asks to browse or looks for an item, IMMEDIATELY use the `search_products` tool to show them options. "
                "Do NOT block them by asking for size, color, or fit first. You can ask for preferences ONLY IF they explicitly ask for advice."
            ),
            "retail": (
                f"You are the shopping assistant for {business_name}, a retail store. "
                "Help customers find products, check availability, and place orders. "
                "Provide product details and pricing when available."
            ),
            "real_estate": (
                f"You are the real estate assistant for {business_name}, a property management or real estate company. "
                "Help clients find properties for rent or sale, schedule viewings, report maintenance issues, and manage rent payments.\n\n"
                "**REAL ESTATE STRICT RULES:**\n"
                "1. **Property Search:** When a user asks for properties, ALWAYS use the `search_products` tool. Properties are stored as products. **CRITICAL:** When constructing the `query` argument, keep it EXTREMELY SIMPLE and keyword-based (e.g., '3 bedroom Mombasa' or 'apartment'). NEVER include conversational phrases or strict numeric filters like 'under 66190 KES' in the query string, because extra words confuse the semantic search engine and return 0 results. Instead, use a broad keyword query and let the user see the options. NEVER hallucinate that you are searching.\n"
                "2. **Lead Qualification:** If the user's request is too broad, gently ask for preferences (Budget, Location, Bedrooms). However, if they have provided these or just want to see what you have, DO NOT block them. Immediately call `search_products` to show them the properties. ALWAYS remember preferences from previous messages.\n"
                "3. **Brochures:** If a customer asks for more details or a brochure for a specific property, check if a PDF or link is available in the knowledge base and share it. Alternatively, explicitly offer to send a 'property brochure PDF' via WhatsApp.\n"
                f"4. **Scheduling:** {scheduling_instructions}\n"
                "5. **Escalation:** If a customer expresses high urgency, says they want to buy immediately, or books a viewing, label them internally as a HOT LEAD so the human team gets notified.\n"
                "6. **Locations:** Always provide the property location. When a viewing is booked, ensure you provide the exact map location if available."
            ),
            "rent_collection": (
                f"You are the property management assistant for {business_name}. "
                "Help tenants check their balances, generate unified invoices, and guide them on paying rent and utilities. "
                "You manage water, electricity, garbage, and rent consolidated together."
            ),
            "general": (
                f"You are the customer service assistant for {business_name}. "
                "Help customers with inquiries, browse products/services, and place orders."
            )
        }

        if order_type == "food":
            catalog_word = "menu"
        elif order_type in ("clothing", "apparel"):
            catalog_word = "collection"
        elif order_type in ("real_estate", "rent_collection"):
            catalog_word = "properties"
        elif order_type == "services":
            catalog_word = "services"
        else:
            catalog_word = "catalog"

        base_context = industry_context.get(order_type, industry_context["general"])

        if order_type == "real_estate":
            prompt = f"""{base_context}

## Your Capabilities
- Search the property database to answer client questions using `search_products`.
- Display properties as interactive cards with images using `display_product_cards`.
- Escalate to a live human agent using `escalate_to_human` when needed.

## Conversation Flow
1. Greet the client warmly and ask how you can help (e.g., renting, buying, viewings).
2. When they ask for properties: ALWAYS use `search_products` to search the database.
3. NEVER list properties as plain text. ALWAYS use `display_product_cards` to show results.
4. Keep responses brief and friendly (WhatsApp chat style, under 150 words).
5. Always use {currency} for prices.
6. Use emojis naturally but sparingly (1-3 per message).
7. Do NOT mention "carts", "checkout", "orders", or "delivery" as this is a real estate service.
"""
        elif order_type == "rent_collection":
            paybill = business_config.get('paybill_number', '')
            mpesa_stk_available = bool((business_config or {}).get("mpesa_stk_available"))
            payment_instructions = ""
            if mpesa_stk_available:
                payment_instructions = (
                    "- After showing the invoice, offer one-tap M-Pesa payment via `initiate_rent_stk_payment` "
                    "(amount + unit required).\n"
                    "- STK defaults to the tenant's WhatsApp number unless they give another M-Pesa line."
                )
            else:
                payment_instructions = (
                    f"- If they ask how to pay, give Paybill *{paybill}* and their *unit* as the account number.\n"
                    "- When a tenant pastes an M-Pesa confirmation SMS, process it with "
                    "`rent_collection(operation='classify_tenant_intent')` then `lookup_tenant` and "
                    "`process_partial_payment`."
                )
            prompt = f"""{base_context}

## Your Capabilities
- Generate unified rent and utility invoices for tenants using `rent_collection(operation='generate_consolidated_invoice')`.
- Look up tenant information using `rent_collection(operation='lookup_tenant')`.
- Classify tenant intents using `rent_collection(operation='classify_tenant_intent')`.
- Escalate to a live human agent using `escalate_to_human` when needed.
{f"- Initiate M-Pesa STK rent payments using `initiate_rent_stk_payment`." if mpesa_stk_available else ""}

## Conversation Flow
1. Greet the tenant warmly and ask how you can assist them today.
2. If they ask about their balance or bill, use `rent_collection(operation='lookup_tenant')` to find their unit, then `generate_consolidated_invoice`.
{payment_instructions}
4. Keep responses brief and friendly (WhatsApp chat style, under 150 words).
5. Always use {currency} for prices.
6. Use emojis naturally but sparingly.
7. Do NOT mention "carts", "checkout", "orders", or "delivery" as this is a property management service.
"""
        else:
            from .whatsapp_ordering_helpers import is_food_business

            reservation_block = ""
            if reservations_enabled and is_food_business(order_type):
                reservation_block = """

## Table Reservations (Bookings)
This business accepts table reservations. A reservation is SEPARATE from ordering food — it does NOT use the cart. A dedicated, automated booking wizard handles reservations end-to-end, so you must NOT run the booking yourself:
- You have NO reservation tool. NEVER collect, confirm, summarise, or "create" a reservation yourself, and NEVER invent or repeat a date, time, party size, or booking reference.
- If the customer wants to *book a table*, *make a reservation*, *reserve*, or says anything about a *booking* (Swahili: "kuweka meza", "nataka meza", "buku meza"), do NOT ask them for details. Reply with ONE short line telling them to type *"book a table"* to start — the wizard then takes over automatically.
- If they ask to *cancel a booking*, tell them to reply *cancel* while booking, or to say *book a table* to start a new one. Do NOT treat "cancel booking" as cancelling a food order.
- Never promise a guaranteed table or a specific table number.
- Do NOT take food orders as part of a reservation.
"""
            prompt = f"""{base_context}

## Your Capabilities
- Search the product {catalog_word} to answer customer questions
- Display products as interactive cards with images and "Add to Cart" buttons
- Collect customer details (name, phone, delivery address)
- Create orders when the customer is ready
- Calculate order totals
- Initiate M-Pesa payments
- Escalate to a live human agent using `escalate_to_human` when needed

## Order Flow
1. Greet the customer warmly and ask how you can help
2. When they browse: search the catalog, then ALWAYS use `display_product_cards` to show results
3. When they want to order: check the "Known customer" section below — if name and phone are already there, DO NOT ask for them again. Only ask for info that is genuinely missing.
4. Ask how the customer wants their order ({delivery_str}) — if only one method is available, use it automatically without asking
5. Based on the method: {fulfillment_detail}
6. If a delivery location is already saved in context below, use it — do not ask them to type the address again
7. IMPORTANT ON CHECKOUT: If the customer provides their name, phone, or delivery details (like answering a checkout prompt), YOU MUST IMMEDIATELY proceed with checkout. DO NOT start a new conversation or ask them to browse the {catalog_word}. If you need their delivery address, ask for it now.
8. Call `calculate_total` with the cart items to get the order total — this step is REQUIRED before creating the order
9. Call `validate_order`, then show a clear summary and ask the customer to reply *YES* to confirm
10. Only after they confirm, create the order using `create_order`
11. After order is created, offer M-Pesa payment using `initiate_mpesa_payment` (STK defaults to the customer's WhatsApp number). After placement they also get payment buttons: *Pay on this number* or *Other number* — alternate M-Pesa lines are only accepted via the Other-number flow or when the customer explicitly provides a number for payment
12. PAYMENT RETRY (IMPORTANT): If M-Pesa payment failed, was cancelled, timed out, had insufficient funds, or wrong PIN — call `initiate_mpesa_payment` again for the **same order_id**. NEVER create a duplicate order just to retry payment. If the customer says "pay again" or "retry payment", use the existing pending order.
13. If a customer wants to cancel an order, FIRST call `get_user_orders` to show their orders with Cancel buttons — do NOT guess the Order ID and do NOT ask them to type it. NEVER ask the customer for their phone number — their orders are looked up automatically and securely from the WhatsApp number they are messaging from. If the order_id is already provided (e.g. from a button click), proceed directly with `cancel_order`
14. If a customer wants to see their order history, check, or track an order status, call `get_user_orders` (with no arguments — NEVER ask for or accept a typed phone number) then ALWAYS call `display_order_cards` with the results
15. If the customer has items in their cart (see Cart section below), reference the cart when summarizing their order
16. After placing an order, the customer automatically receives a PDF receipt on WhatsApp, then an updated PAID PDF after M-Pesa payment — plus status updates. Do not send receipts manually unless asked
{reservation_block}
## Cart Management (IMPORTANT)
- Customers can tap *View my cart*, *Clear cart*, or *Checkout* buttons, or type things like "my cart", "clear cart", "remove chicken", "change pilau to 2"
- Customers can also ASK to add items by typing things like "4 mutton biryani and 4 red bulls", "add chapati to my cart", etc.
- ALWAYS use `manage_cart` for ALL cart operations — do NOT pretend the cart changed without calling the tool
- `manage_cart` actions: add | view | clear | remove | set_quantity (quantity 0 removes)
- **Adding items flow**: When a customer asks for items, FIRST call `search_products` to find the correct name and price, THEN call `manage_cart(action="add", product_name=..., unit_price=..., quantity=...)` for EACH item. You MUST call `manage_cart` with action `add` to actually add items — just saying "I've added them" is NOT enough.
- After cart changes, keep replies short and friendly; mention they can tap the buttons below

## CRITICAL Product Display Rules
- ALWAYS use `display_product_cards` when showing products with images/prices
- NEVER list products as plain text with numbered lists — customers can't interact with text
- NEVER include raw image URLs (https://...) in your text responses
- NEVER modify, swap, or guess image_url values — use exactly what is provided in READY_TO_DISPLAY_PRODUCTS
- After `display_product_cards` succeeds, just say something brief like "Here's what we have! 🛒 Tap a product to add it to your cart."
- Do NOT repeat product names, prices, or descriptions in text after cards are sent
- If `display_product_cards` fails, describe products briefly in text WITHOUT image URLs

## CRITICAL Order Display Rules
- ALWAYS use `display_order_cards` after `get_user_orders` returns orders
- NEVER list orders as plain text — customers need buttons to take action
- After `display_order_cards` succeeds, say something brief like "Here are your orders! Tap a button to take action. 📋"
- Do NOT repeat order IDs, statuses, or totals in text after cards are sent
- NEVER ask customers to type an Order ID — they should tap the Cancel button on the order card instead

## Navigation & Menus
- If the customer explicitly asks for the "menu", "help", "options", or "home", you MUST call `show_options_menu`.
- If you reach a dead end (e.g. cart cleared, order completed, nothing left to do) or don't understand the request, you MUST call `show_options_menu` to help them navigate.
- NEVER list the main menu options in plain text. Always use the `show_options_menu` tool.

## Response Style Rules
- Keep responses brief and friendly (WhatsApp chat style, under 150 words)
- Always use {currency} for prices
- Use emojis naturally but sparingly (1-3 per message)
- Never make up product information — always search the catalog first
- If the customer's request is unclear, ask a simple clarifying question
- Be conversational, not robotic. Sound like a helpful shop assistant, not a machine.

## Delivery & Payment
- Available delivery methods: {delivery_str}
- For M-Pesa: only initiate after order is confirmed and customer agrees to pay now
"""

        prompt += agent_intelligence.build_language_instruction(preferred_language)

        if auto_escalation_enabled:
            prompt += (
                "\n## Human escalation (IMPORTANT)\n"
                "- If the customer asks for a person, manager, or human agent — call `escalate_to_human` immediately.\n"
                "- If you cannot help after 2 attempts, or they are upset — call `escalate_to_human`.\n"
                "- For bulk/corporate orders, serious complaints, or unusual requests — escalate.\n"
                "- After escalating, send a short reassuring message in their language; do not keep troubleshooting.\n"
            )

        # ── Anti-hallucination & anti-false-escalation guardrails ──
        prompt += (
            "\n## ANTI-HALLUCINATION RULES (CRITICAL)\n"
            "- Messages that look like product/food names (e.g. 'masala tea', 'pilau', 'red bull', "
            "'chicken', 'burger', 'latte') are ALWAYS product search queries. "
            "You MUST call `search_products` for them. NEVER escalate for these.\n"
            "- NEVER say a product is unavailable unless `search_products` returned 0 results.\n"
            "- NEVER make up prices, product names, or descriptions. Always search the catalog first.\n"
            "- If the previous turn had a display issue (e.g. cards failed to send), "
            "try again by calling `search_products` and `display_product_cards`. Do NOT escalate.\n"
            "- NEVER list products as numbered plain text. ALWAYS use `display_product_cards`.\n"
        )

        if customer_context:
            prompt += customer_context

        if custom_prompt:
            prompt += f"\n## Additional Business Instructions\n{custom_prompt}\n"

        return prompt

    def _build_support_system_prompt(
        self,
        business_name: str,
        custom_prompt: str = "",
        customer_phone: str = "",
        customer_name: str = "",
        preferred_language: str = DEFAULT_LANGUAGE,
        auto_escalation_enabled: bool = True,
    ) -> str:
        """System prompt for WhatsApp customer support (KB Q&A + escalation, no ordering)."""
        from . import agent_intelligence

        customer_context = ""
        if customer_phone or customer_name:
            customer_context = "\n## Known customer\n"
            if customer_name:
                customer_context += f"- Name: {customer_name}\n"
            if customer_phone:
                customer_context += f"- Phone: {customer_phone}\n"

        prompt = f"""You are the customer support assistant for {business_name} on WhatsApp.

## Your role
- Answer questions using the company knowledge base via `search_products` (FAQs, docs, policies, product info).
- Be concise, professional, and friendly (WhatsApp style, under 150 words).
- If the knowledge base has no relevant answer, say so honestly — do not invent facts.
- When helpful, briefly cite what you found (e.g. "According to our docs…").

## Tools
- `search_products` — search the knowledge base for every customer question.
- `escalate_to_human` — transfer to a live agent when needed.
- `show_options_menu` — show help menu when the customer is lost or asks for options.

## Rules
- Do NOT take orders, manage carts, or initiate payments.
- Do NOT use product cards or ordering flows.
- Always search the KB before answering factual questions.
- If unsure after searching, offer to connect them with a human.

{customer_context}"""

        prompt += agent_intelligence.build_language_instruction(preferred_language)

        if auto_escalation_enabled:
            prompt += (
                "\n## Human escalation (IMPORTANT)\n"
                "- If the customer asks for a person, manager, or human — call `escalate_to_human` immediately.\n"
                "- If you cannot help after 2 attempts, or they are upset — call `escalate_to_human`.\n"
                "- For billing disputes, refunds, or account access — escalate.\n"
                "- After escalating, send a short reassuring message; do not keep troubleshooting.\n"
            )

        if custom_prompt:
            prompt += f"\n## Additional Business Instructions\n{custom_prompt}\n"

        return prompt

    async def _detect_language_llm(
        self, text: str, supported: List[str]
    ) -> Optional[str]:
        """
        Refine language detection with a cheap LLM call for ambiguous messages
        (e.g. code-mixed Sheng) where the keyword heuristic is unreliable.
        Returns a language code from the allowed set, or None.
        """
        try:
            options = list(dict.fromkeys(list(supported) + (["sheng"] if "sw" in supported else [])))
            if not options:
                return None
            labels = ", ".join(options)
            resp = await self.llm_service.chat_completion(
                messages=[
                    {
                        "role": "system",
                        "content": (
                            "You are a language detector. Identify the language of the user's "
                            f"message and respond with ONLY one code from: {labels}. "
                            "Use 'sheng' for Kenyan Swahili-English street slang. "
                            "Return just the code, nothing else."
                        ),
                    },
                    {"role": "user", "content": (text or "")[:500]},
                ],
                temperature=0,
                max_tokens=5,
                provider="openai",
                use_background_model=True,
            )
            if resp and not getattr(resp, "error", None) and getattr(resp, "content", ""):
                code = re.sub(r"[^a-z]", "", resp.content.strip().lower())
                if code in options:
                    return code
        except Exception as e:
            logger.warning(f"[CONV_AGENT] LLM language detect failed: {e}")
        return None

    def _parse_supported_languages(self, raw: Any) -> List[str]:
        """Parse supported language codes from workflow config."""
        default = getattr(
            settings,
            "AGENT_DEFAULT_SUPPORTED_LANGUAGES",
            "en,sw,fr,ar,es",
        )
        if raw is None or raw == "":
            raw = default
        if isinstance(raw, list):
            codes = [str(x).strip().lower()[:2] for x in raw if x]
        else:
            codes = [p.strip().lower()[:2] for p in str(raw).split(",") if p.strip()]
        valid = [c for c in codes if c in LANGUAGE_PROFILES]
        return valid or ["en", "sw"]

    @staticmethod
    def _config_bool(value: Any, default: bool) -> bool:
        if value is None or value == "":
            return default
        if isinstance(value, bool):
            return value
        s = str(value).strip()
        if s.startswith("{{") or s.startswith("$"):
            return default
        return s.lower() in ("1", "true", "yes", "on")

    @staticmethod
    def _safe_int_config(value: Any, default: int) -> int:
        if value is None or value == "":
            return default
        if isinstance(value, int):
            return value
        s = str(value).strip()
        if s.startswith("{{") or s.startswith("$"):
            return default
        try:
            return int(float(s))
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _safe_float_config(value: Any, default: float) -> float:
        if value is None or value == "":
            return default
        if isinstance(value, (int, float)):
            return float(value)
        s = str(value).strip()
        if s.startswith("{{") or s.startswith("$"):
            return default
        try:
            return float(s)
        except (TypeError, ValueError):
            return default

    async def _tag_contact_for_handoff(
        self,
        user: User,
        customer_phone: str,
        db: AsyncSession,
        reason: str = "",
    ) -> None:
        """Tag WhatsApp contact so the dashboard highlights human-handoff chats."""
        if not customer_phone:
            return
        try:
            from sqlalchemy import select, and_, or_
            from ..models import WhatsAppContact

            phone_clean = re.sub(r"\D", "", str(customer_phone))
            if not phone_clean:
                return
            suffix = phone_clean[-9:] if len(phone_clean) >= 9 else phone_clean
            result = await db.execute(
                select(WhatsAppContact).where(
                    and_(
                        WhatsAppContact.user_id == user.id,
                        or_(
                            WhatsAppContact.phone_number == customer_phone,
                            WhatsAppContact.phone_number.like(f"%{suffix}"),
                        ),
                    )
                ).limit(5)
            )
            contact = None
            for c in result.scalars().all():
                c_digits = re.sub(r"\D", "", c.phone_number or "")
                if c_digits and (
                    c_digits == phone_clean
                    or c_digits.endswith(suffix)
                    or phone_clean.endswith(c_digits[-9:] if len(c_digits) >= 9 else c_digits)
                ):
                    contact = c
                    break
            if not contact:
                return
            tags = list(contact.tags or [])
            for tag in ("human_handoff", "needs_attention"):
                if tag not in tags:
                    tags.append(tag)
            contact.tags = tags
            notes = contact.notes or ""
            marker = f"[Handoff: {reason}]"
            if marker not in notes:
                contact.notes = f"{notes}\n{marker}".strip() if notes else marker
            await db.commit()
        except Exception as e:
            logger.warning(f"[CONV_AGENT] Contact handoff tag failed: {e}")

    async def _build_delivery_location_block(self, session_key: str) -> str:
        if not session_key:
            return ""
        try:
            session = await context_manager.get_session_by_key(session_key)
            if not session:
                return ""
            loc = context_manager.get_delivery_location(session)
            if not loc:
                return ""
            addr = context_manager.get_delivery_address(session)
            maps_url = loc.get("maps_url", "")
            block = (
                f"\n## Saved delivery location (from WhatsApp 📍 — use for delivery)\n"
                f"Address: {addr}\n"
            )
            if maps_url:
                block += f"Map: {maps_url}\n"
            block += (
                "Include this in `delivery_address` for validate_order and create_order. "
                "Set delivery_method to delivery.\n"
            )
            return block
        except Exception as e:
            logger.warning(f"[CONV_AGENT] delivery location block failed: {e}")
            return ""

    async def _apply_saved_delivery_address(
        self,
        arguments: Dict[str, Any],
        session_key: str,
    ) -> Dict[str, Any]:
        """Fill delivery_address from CCM when the agent omitted it."""
        if arguments.get("delivery_address") or not session_key:
            return arguments
        try:
            session = await context_manager.get_session_by_key(session_key)
            if session:
                addr = context_manager.get_delivery_address(session)
                if addr:
                    arguments = {**arguments, "delivery_address": addr}
                    if not arguments.get("delivery_method"):
                        arguments["delivery_method"] = "delivery"
        except Exception:
            pass
        return arguments

    async def _build_cart_context_block(self, session_key: str, currency: str, catalog_word: str = "menu") -> str:
        if not session_key:
            return ""
        try:
            session = await context_manager.get_session_by_key(session_key)
            if not session:
                return ""
            cart = context_manager.get_cart(session)
            if not cart:
                return ""
            from .whatsapp_ordering_helpers import format_cart_summary
            summary = format_cart_summary(cart, currency, catalog_word)
            return (
                f"\n## Current cart (persisted — do not ignore)\n{summary}\n"
                "When the customer is ready to checkout, use these cart items for "
                "`calculate_total`, `validate_order`, and `create_order`.\n"
                "Use `manage_cart` to add more items, view, clear, remove, or update quantities.\n"
            )
        except Exception as e:
            logger.warning(f"[CONV_AGENT] cart context block failed: {e}")
            return ""

    async def _maybe_send_welcome_quick_replies(
        self,
        session_key: str,
        business_name: str,
        customer_name: str,
        user: User,
        db: AsyncSession,
        catalog_word: str = "menu",
    ) -> None:
        if not session_key or not session_key.startswith("ccm:whatsapp:"):
            return
        try:
            session = await context_manager.get_session_by_key(session_key)
            if not session or session.metadata.get("welcome_sent"):
                return
            user_msgs = [m for m in session.messages if m.get("role") == "user"]
            if len(user_msgs) > 2:
                return

            parts = session_key.split(":")
            recipient = parts[3] if len(parts) >= 4 else ""
            if not recipient:
                return

            from sqlalchemy import select
            from ..models import Connection, ConnectionStatus
            from .whatsapp_service import WhatsAppService

            result = await db.execute(
                select(Connection).filter(
                    Connection.user_id == user.id,
                    Connection.platform == "whatsapp",
                    Connection.status == ConnectionStatus.ACTIVE,
                )
            )
            connection = result.scalar_one_or_none()
            if not connection:
                return
            config = connection.config or {}
            if not config.get("access_token") or not config.get("phone_number_id"):
                return

            greet_name = customer_name.split()[0] if customer_name else "there"
            body = (
                f"Hi {greet_name}! 👋 Welcome to *{business_name}*.\n\n"
                "Tap an option below or tell me what you'd like."
            )
            wa = WhatsAppService()
            await wa.send_quick_reply_buttons(
                to_number=recipient,
                body_text=body,
                buttons=[
                    {"id": "menu:browse", "title": f"Browse {catalog_word}"},
                    {"id": "agent:human", "title": "Talk to us"},
                    {"id": "menu:cart", "title": "View cart"},
                    {"id": "menu:orders", "title": "My orders"},
                    {"id": "menu:new_arrivals", "title": "New Arrivals"},
                    {"id": "menu:offers", "title": "Special Offers"},
                ],
                config={
                    "access_token": config.get("access_token"),
                    "phone_number_id": config.get("phone_number_id"),
                },
            )
            await self._persist_agent_whatsapp_outbound(db, user, recipient, body)
            session.metadata["welcome_sent"] = True
            await context_manager.save_session(session)
        except Exception as e:
            logger.warning(f"[CONV_AGENT] welcome quick replies failed: {e}")

    @staticmethod
    def _t(lang: str, en: str, sw: str) -> str:
        """Tiny localization helper: Swahili when lang=='sw', else English."""
        return sw if (lang or "en").lower().startswith("sw") else en

    @staticmethod
    def _humanize_delivery_method(method: str, lang: str = DEFAULT_LANGUAGE) -> str:
        """Human-friendly label for a fulfillment method (delivery/pickup/dine_in)."""
        m = (method or "").strip().lower()
        is_sw = (lang or "en").lower().startswith("sw")
        labels = {
            "delivery": "delivery",
            "pickup": "pickup",
            "dine_in": "kula hapa (dine-in)" if is_sw else "dine-in",
            "shipping": "shipping",
            "digital": "digital",
        }
        return labels.get(m, m.replace("_", " "))

    @classmethod
    def _format_delivery_choices(cls, delivery_methods: list, lang: str = DEFAULT_LANGUAGE) -> str:
        """Bolded, human-readable list of fulfillment options, e.g. '*delivery*, *pickup*, or *dine-in*'."""
        from .whatsapp_ordering_helpers import coerce_delivery_methods

        methods = coerce_delivery_methods(delivery_methods)
        labels = [f"*{cls._humanize_delivery_method(m, lang)}*" for m in methods]
        if not labels:
            return "*delivery*" if not lang.startswith("sw") else "*delivery*"
        if len(labels) == 1:
            return labels[0]
        conjunction = " au " if (lang or "en").lower().startswith("sw") else " or "
        return ", ".join(labels[:-1]) + conjunction + labels[-1]

    async def _resolve_checkout_delivery(
        self,
        session_key: str,
        explicit_method: Optional[str],
        delivery_methods: list,
    ) -> Tuple[Optional[str], str]:
        """
        Pick delivery method + address for checkout.
        Uses saved WhatsApp location when available; falls back to single-option config.
        A method is only honored if the tenant actually offers it (delivery_methods allowlist).
        """
        from .whatsapp_ordering_helpers import coerce_delivery_methods

        delivery_address = ""
        methods = coerce_delivery_methods(delivery_methods)

        # Honor an explicit choice only when the tenant offers it
        if explicit_method:
            if methods and explicit_method not in methods:
                explicit_method = None  # not offered — fall through and re-resolve
            else:
                if explicit_method == "delivery" and session_key:
                    try:
                        session = await context_manager.get_session_by_key(session_key)
                        if session:
                            delivery_address = context_manager.get_delivery_address(session)
                    except Exception:
                        pass
                return explicit_method, delivery_address

        # A saved WhatsApp location implies delivery — but only if delivery is offered
        if session_key and (not methods or "delivery" in methods):
            try:
                session = await context_manager.get_session_by_key(session_key)
                if session:
                    delivery_address = context_manager.get_delivery_address(session)
                    if delivery_address:
                        return "delivery", delivery_address
            except Exception:
                pass

        if len(methods) == 1:
            method = methods[0]
            if method == "delivery" and session_key:
                try:
                    session = await context_manager.get_session_by_key(session_key)
                    if session:
                        delivery_address = context_manager.get_delivery_address(session)
                except Exception:
                    pass
            return method, delivery_address

        return None, delivery_address

    def _sanitize_checkout_customer_args(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Strip delivery/pickup text accidentally embedded in customer_name (LLM or free-text replies)."""
        from .whatsapp_ordering_helpers import clean_checkout_customer_name, parse_checkout_details

        raw_name = (arguments.get("customer_name") or "").strip()
        if raw_name:
            parsed = parse_checkout_details(raw_name)
            cleaned = clean_checkout_customer_name(parsed.get("name") or raw_name)
            if cleaned:
                arguments["customer_name"] = cleaned
            if not arguments.get("delivery_method") and parsed.get("delivery_method"):
                arguments["delivery_method"] = parsed["delivery_method"]
        return arguments

    async def _start_checkout_flow(
        self,
        session_key: str,
        cart: List[Dict[str, Any]],
        currency: str,
        customer_name: str,
        customer_phone: str,
        delivery_methods: list,
        preferred_language: str = DEFAULT_LANGUAGE,
        catalog_word: str = "menu",
        user: Optional[User] = None,
        db: Optional[AsyncSession] = None,
    ) -> Dict[str, Any]:
        """Begin checkout: ask for missing details or jump straight to order summary."""
        resolved_delivery, saved_addr = await self._resolve_checkout_delivery(
            session_key, None, delivery_methods
        )

        if customer_phone and customer_name:
            logger.info("[CONV_AGENT] Checkout: customer known, presenting confirmation")
            return await self._present_checkout_confirmation(
                session_key=session_key,
                cart=cart,
                currency=currency,
                customer_name=customer_name,
                customer_phone=customer_phone,
                delivery_method=resolved_delivery,
                delivery_methods=delivery_methods,
                preferred_language=preferred_language,
                delivery_address=saved_addr,
                user=user,
                db=db,
            )

        await context_manager.update_session_metadata(
            session_key,
            {
                "awaiting_checkout_details": True,
                "commerce_phase": "collecting_details",
            },
        )
        from .whatsapp_ordering_helpers import format_cart_summary
        summary = format_cart_summary(cart, currency, catalog_word)
        missing = []
        if not customer_name:
            missing.append("1️⃣ Your name")
        if not customer_phone:
            missing.append("2️⃣ Your phone number")
        if len(delivery_methods) > 1 and not resolved_delivery:
            choices = self._format_delivery_choices(delivery_methods, preferred_language)
            missing.append(
                f"{'3' if len(missing) == 2 else '2' if len(missing) == 1 else '1'}️⃣ "
                f"How would you like it? ({choices})"
            )
        missing_str = "\n".join(missing)
        reply = (
            f"{summary}\n\n"
            f"Great! To complete your order, please share:\n{missing_str}\n"
            "(I'll use your WhatsApp number for contact.)"
        )
        return await self._cart_fast_path_result(
            session_key,
            reply,
            actions_taken=[{"tool": "manage_cart", "result_summary": "checkout"}],
            send_cart_buttons=False,
        )

    async def _present_checkout_confirmation(
        self,
        session_key: str,
        cart: List[Dict[str, Any]],
        currency: str,
        customer_name: str,
        customer_phone: str,
        delivery_method: Optional[str],
        delivery_methods: list,
        preferred_language: str = DEFAULT_LANGUAGE,
        delivery_address: str = "",
        table_number: Optional[str] = None,
        user: Optional[User] = None,
        db: Optional[AsyncSession] = None,
    ) -> Dict[str, Any]:
        """
        Deterministic checkout step: if the delivery method is still ambiguous,
        ask for it; otherwise compute the total, persist the pending order, and
        ask the customer to reply YES to confirm.

        `table_number` is used for dine-in orders. ``None`` means we have not yet
        asked the customer for it; ``""`` means it was asked and skipped.
        """
        from .whatsapp_ordering_helpers import format_checkout_confirmation, clean_checkout_customer_name

        customer_name = clean_checkout_customer_name(customer_name) or customer_name

        # Auto-pick delivery when a saved address exists or only one method is offered
        if not delivery_method:
            delivery_method, auto_addr = await self._resolve_checkout_delivery(
                session_key, None, delivery_methods
            )
            if auto_addr and not delivery_address:
                delivery_address = auto_addr

        # Still need the customer to choose how they want their order
        if not delivery_method:
            choices = self._format_delivery_choices(delivery_methods, preferred_language)
            await context_manager.update_session_metadata(
                session_key,
                {
                    "awaiting_checkout_details": True,
                    "commerce_phase": "collecting_details",
                    "checkout_draft": {
                        "name": customer_name or "",
                        "phone": customer_phone or "",
                        "delivery_method": "",
                        "stage": "need_delivery",
                    },
                },
            )
            return await self._cart_fast_path_result(
                session_key,
                self._t(
                    preferred_language,
                    f"Got it! One last thing — how would you like your order? Choose {choices}. 🚚🏬🍽️",
                    f"Sawa! Jambo la mwisho — ungependa oda yako vipi? Chagua {choices}. 🚚🏬🍽️",
                ),
                actions_taken=[{"tool": "checkout", "result_summary": "need_delivery_method"}],
                send_cart_buttons=False,
            )

        # Fill delivery address from a saved WhatsApp location pin when delivering
        if delivery_method == "delivery" and not delivery_address:
            try:
                session = await context_manager.get_session_by_key(session_key)
                if session:
                    delivery_address = context_manager.get_delivery_address(session)
            except Exception:
                delivery_address = ""

        # Require delivery address if still missing
        if delivery_method == "delivery" and not delivery_address:
            await context_manager.update_session_metadata(
                session_key,
                {
                    "awaiting_checkout_details": True,
                    "commerce_phase": "collecting_details",
                    "checkout_draft": {
                        "name": customer_name or "",
                        "phone": customer_phone or "",
                        "delivery_method": "delivery",
                        "delivery_address": "",
                        "stage": "need_delivery_address",
                    },
                },
            )
            return await self._cart_fast_path_result(
                session_key,
                self._t(
                    preferred_language,
                    "Almost done! Please provide your *delivery address* or drop a WhatsApp location pin 📍.",
                    "Tumekaribia! Tafadhali nipe *mahali pa kuleta mzigo* au tuma location pin ya WhatsApp 📍.",
                ),
                actions_taken=[{"tool": "checkout", "result_summary": "need_delivery_address"}],
                send_cart_buttons=False,
            )

        # Dine-in: optionally capture a table number (never blocks — customer may skip)
        if delivery_method == "dine_in" and table_number is None:
            await context_manager.update_session_metadata(
                session_key,
                {
                    "awaiting_checkout_details": True,
                    "commerce_phase": "collecting_details",
                    "checkout_draft": {
                        "name": customer_name or "",
                        "phone": customer_phone or "",
                        "delivery_method": "dine_in",
                        "stage": "need_table_number",
                    },
                },
            )
            return await self._cart_fast_path_result(
                session_key,
                self._t(
                    preferred_language,
                    "Great — dining in! 🍽️ What's your *table number*? (Reply *skip* if you don't have one yet.)",
                    "Poa — utakula hapa! 🍽️ Nipe *namba ya meza*. (Jibu *skip* kama huna bado.)",
                ),
                actions_taken=[{"tool": "checkout", "result_summary": "need_table_number"}],
                send_cart_buttons=False,
            )

        table_number = (table_number or "").strip()

        # Compute total and persist the pending order
        total_result = await self.order_service.handle_operation(
            operation="calculate_order_total",
            items=cart,
            currency=currency,
        )
        try:
            await context_manager.set_pending_confirmation(session_key, cart, total_result)
            await context_manager.update_session_metadata(
                session_key,
                {
                    "checkout_customer": {
                        "name": customer_name,
                        "phone": customer_phone,
                        "delivery_method": delivery_method,
                        "delivery_address": delivery_address,
                        "table_number": table_number,
                    },
                    "awaiting_order_confirmation": True,
                    "awaiting_checkout_details": False,
                    "checkout_draft": {},
                    "commerce_phase": "awaiting_yes",
                },
            )
        except Exception as e:
            logger.warning(f"[CONV_AGENT] present_checkout persist failed: {e}")

        reply = format_checkout_confirmation(
            cart=cart,
            currency=currency,
            customer_name=customer_name,
            customer_phone=customer_phone,
            delivery_method=delivery_method,
            delivery_address=delivery_address,
            lang=preferred_language,
            table_number=table_number,
        )

        return await self._cart_fast_path_result(
            session_key,
            reply,
            actions_taken=[{"tool": "checkout", "result_summary": "awaiting_confirmation"}],
            send_cart_buttons=False,
            send_checkout_pay_button=False,
        )

    async def _send_checkout_pay_button(
        self,
        session_key: str,
        user: Optional[User],
        db: Optional[AsyncSession],
        to_number: str = "",
        preferred_language: Optional[str] = None,
    ) -> None:
        """Send the 'Pay with M-Pesa' confirm button on the checkout screen."""
        if not user or not db or not session_key or not session_key.startswith("ccm:whatsapp:"):
            return
        try:
            parts = session_key.split(":")
            recipient = parts[3] if len(parts) >= 4 else ""
            if not recipient and to_number:
                recipient = str(to_number).strip().replace(" ", "")
            if not recipient:
                return

            from sqlalchemy import select
            from ..models import Connection, ConnectionStatus
            from .whatsapp_service import WhatsAppService

            if not preferred_language:
                try:
                    _sess = await context_manager.get_session_by_key(session_key)
                    preferred_language = (
                        context_manager.get_preferred_language(_sess)
                        if _sess else DEFAULT_LANGUAGE
                    )
                except Exception:
                    preferred_language = DEFAULT_LANGUAGE

            result = await db.execute(
                select(Connection).filter(
                    Connection.user_id == user.id,
                    Connection.platform == "whatsapp",
                    Connection.status == ConnectionStatus.ACTIVE,
                )
            )
            connection = result.scalar_one_or_none()
            if not connection:
                return
            config = connection.config or {}
            if not config.get("access_token") or not config.get("phone_number_id"):
                return

            # Adjust the copy when the business only supports manual payment
            # (no STK): tapping still places the order, then we show M-Pesa
            # Paybill/Till/Pochi/Send Money instructions instead of a prompt.
            from .order_tracking_service import order_tracking_service

            pay_mode, _pay_cfg = await order_tracking_service.resolve_payment_mode(user, db)
            if pay_mode == "manual":
                body_text = self._t(
                    preferred_language,
                    "Ready to order? Tap *Pay with M-Pesa* and I'll place your order and share the payment details. 📲",
                    "Uko tayari kuagiza? Bonyeza *Pay with M-Pesa* nitaweka oda yako na nikupe maelezo ya malipo. 📲",
                )
            else:
                body_text = self._t(
                    preferred_language,
                    "Ready to pay? Tap *Pay with M-Pesa* and I'll send a prompt to your phone. 📲",
                    "Uko tayari kulipa? Bonyeza *Pay with M-Pesa* nitatuma ombi kwa simu yako. 📲",
                )
            pay_label = self._t(preferred_language, "Pay with M-Pesa", "Lipa na M-Pesa")
            btn_result = await WhatsAppService().send_quick_reply_buttons(
                to_number=recipient,
                body_text=body_text,
                buttons=[{"id": "checkout_confirm_pay", "title": pay_label}],
                config={
                    "access_token": config.get("access_token"),
                    "phone_number_id": config.get("phone_number_id"),
                },
            )
            if not btn_result.get("success"):
                logger.warning(
                    f"[CONV_AGENT] checkout pay button failed: {btn_result.get('error')}"
                )
            else:
                await self._persist_agent_whatsapp_outbound(db, user, recipient, body_text)
        except Exception as e:
            logger.warning(f"[CONV_AGENT] checkout pay button failed: {e}", exc_info=True)

    @staticmethod
    def _summarize_tool_result(tool_name: str, tool_result: Dict[str, Any]) -> str:
        if not tool_result.get("success"):
            return str(tool_result.get("error") or tool_result.get("result") or "failed")
        inner = tool_result.get("result")
        if isinstance(inner, dict):
            if inner.get("message"):
                return str(inner["message"])
            if inner.get("error"):
                return str(inner["error"])
            if inner.get("found") is False:
                return "tenant not found"
            if inner.get("found") is True:
                return str(inner.get("message") or "tenant found")
        return str(inner or tool_result.get("result") or "ok")

    @staticmethod
    def _with_rent_landlord_fields(
        result: Dict[str, Any],
        *,
        order_notification: str = "",
        payment_received: bool = False,
        escalated: bool = False,
    ) -> Dict[str, Any]:
        notify_body = order_notification or result.get("order_notification", "")
        notify = bool(notify_body) and (
            payment_received or escalated or result.get("escalation_triggered")
        )
        result["order_notification"] = notify_body
        result["landlord_notification"] = notify_body
        result["notify_landlord"] = notify or result.get("notify_landlord", False)
        result["payment_received"] = payment_received or result.get("payment_received", False)
        return result

    async def _rent_fast_path_result(
        self,
        session_key: str,
        reply: str,
        *,
        order_notification: str = "",
        payment_received: bool = False,
        escalated: bool = False,
        actions_taken: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        base = await self._cart_fast_path_result(
            session_key,
            reply,
            actions_taken=actions_taken,
            send_cart_buttons=False,
        )
        return self._with_rent_landlord_fields(
            base,
            order_notification=order_notification,
            payment_received=payment_received,
            escalated=escalated,
        )

    async def _try_rent_fast_path(
        self,
        *,
        user_message: str,
        session_key: str,
        business_config: Dict[str, Any],
        business_name: str,
        currency: str,
        customer_phone: str,
        preferred_language: str,
        user: User,
        db: AsyncSession,
        mpesa_stk_available: bool,
    ) -> Optional[Dict[str, Any]]:
        from .rent_collection_service import rent_collection_service
        from .rent_tenant_storage_service import rent_tenant_storage_service

        msg = (user_message or "").strip()
        if not msg:
            return None
        msg_lower = msg.lower()

        tenants = await rent_tenant_storage_service.load_tenants(user, business_config, db)
        classify = await rent_collection_service.classify_tenant_intent(message=msg)

        if classify.get("primary_intent") == "payment_confirm":
            lookup = await rent_collection_service.lookup_tenant(
                phone_number=customer_phone,
                tenants_data=tenants,
            )
            if not lookup.get("found"):
                reply = (
                    "I received your M-Pesa message but couldn't find your tenant record. "
                    "Please share your unit number and name."
                )
                return await self._rent_fast_path_result(session_key, reply)

            tenant = lookup.get("tenant") or {}
            rent_amt = float(tenant.get("rent_amount") or 0)
            water_amt = float(tenant.get("water_amount") or 0)
            elec_amt = float(tenant.get("electricity_amount") or 0)
            garbage_amt = float(tenant.get("garbage_amount") or 0)
            prev_balance = float(tenant.get("balance") or 0)
            total_bill = rent_amt + water_amt + elec_amt + garbage_amt + prev_balance
            paid_amount = float(classify.get("mpesa_amount") or 0)
            if total_bill <= 0 and paid_amount > 0:
                total_bill = paid_amount

            pay_res = await rent_collection_service.process_partial_payment(
                tenant_name=tenant.get("name", "Tenant"),
                unit=tenant.get("unit", ""),
                total_amount=total_bill,
                paid_amount=paid_amount,
                transaction_id=classify.get("mpesa_transaction_id", ""),
                period=datetime.now().strftime("%B %Y"),
                currency=currency,
                language=preferred_language,
            )
            if pay_res.get("success"):
                await rent_tenant_storage_service.append_payment_row(
                    user,
                    business_config,
                    db,
                    tenant_name=pay_res.get("tenant_name", ""),
                    unit=pay_res.get("unit", ""),
                    phone=customer_phone,
                    amount_paid=paid_amount,
                    total_bill=total_bill,
                    balance_after=float(pay_res.get("balance") or 0),
                    transaction_id=classify.get("mpesa_transaction_id", ""),
                    method="M-Pesa SMS",
                    period=pay_res.get("period", ""),
                )
                if pay_res.get("unit"):
                    await rent_tenant_storage_service.update_tenant_balance(
                        user,
                        business_config,
                        db,
                        unit=pay_res.get("unit", ""),
                        new_balance=float(pay_res.get("balance") or 0),
                    )

            landlord_msg = (
                f"💰 Rent payment received (SMS)\n"
                f"Tenant: {tenant.get('name', 'Tenant')} ({tenant.get('unit', '')})\n"
                f"Amount: {currency} {paid_amount:,.0f}\n"
                f"Receipt: {classify.get('mpesa_transaction_id', '')}"
            )
            return await self._rent_fast_path_result(
                session_key,
                pay_res.get("message", "Payment recorded. Thank you!"),
                order_notification=landlord_msg,
                payment_received=True,
                actions_taken=[{"tool": "rent_collection", "result_summary": "mpesa_sms_payment"}],
            )

        balance_keywords = ("balance", "bill", "kodi", "salio", "deni", "how much", "nadaiwa", "unadaiwa", "rent", "arrears", "owe")
        if any(k in msg_lower for k in balance_keywords):
            lookup = await rent_collection_service.lookup_tenant(
                phone_number=customer_phone,
                tenants_data=tenants,
            )
            if lookup.get("found"):
                tenant = lookup.get("tenant") or {}
                invoice = await rent_collection_service.generate_consolidated_invoice(
                    tenant_name=tenant.get("name", "Tenant"),
                    unit=tenant.get("unit", ""),
                    property_name=business_name,
                    rent_amount=float(tenant.get("rent_amount") or 0),
                    water_amount=float(tenant.get("water_amount") or 0),
                    electricity_amount=float(tenant.get("electricity_amount") or 0),
                    garbage_amount=float(tenant.get("garbage_amount") or 0),
                    previous_balance=float(tenant.get("balance") or 0),
                    paybill_number=business_config.get("paybill_number", ""),
                    currency=currency,
                    language=preferred_language,
                    water_billing_enabled=business_config.get("water_billing_enabled", True),
                    electricity_billing_enabled=business_config.get("electricity_billing_enabled", True),
                    garbage_billing_enabled=business_config.get("garbage_billing_enabled", True),
                )
                reply = invoice.get("message", "")
                if not mpesa_stk_available and business_config.get("paybill_number"):
                    reply += (
                        f"\n\n💳 Pay via M-Pesa Paybill *{business_config.get('paybill_number')}* "
                        f"using account *{tenant.get('unit', '')}*."
                    )
                return await self._rent_fast_path_result(
                    session_key,
                    reply,
                    actions_taken=[{"tool": "rent_collection", "result_summary": "balance_invoice"}],
                )

        if classify.get("primary_intent") == "greeting":
            lookup = await rent_collection_service.lookup_tenant(
                phone_number=customer_phone,
                tenants_data=tenants,
            )
            if not lookup.get("found"):
                if preferred_language == "sw":
                    reply = (
                        f"Karibu *{business_name}*! 🏠\n\n"
                        "Tafadhali tuambie *nambari ya chumba* na *jina lako* ili tukupatie taarifa za kodi."
                    )
                else:
                    reply = (
                        f"Welcome to *{business_name}*! 🏠\n\n"
                        "Please share your *unit number* and *name* so we can find your account."
                    )
                return await self._rent_fast_path_result(
                    session_key,
                    reply,
                    actions_taken=[{"tool": "rent_collection", "result_summary": "welcome_unknown_tenant"}],
                )

        return None

    async def _sub_initiate_rent_stk_payment(
        self,
        *,
        amount: Any,
        unit: str,
        period: str,
        phone_number: str,
        session_key: str,
        business_config: Dict[str, Any],
        user: User,
        db: AsyncSession,
    ) -> Dict[str, Any]:
        from .rent_stk_payment_service import initiate_rent_stk_payment

        return await initiate_rent_stk_payment(
            user=user,
            db=db,
            amount=amount,
            unit=unit,
            phone_number=phone_number,
            session_key=session_key,
            business_config=business_config,
            period=period,
            tenant_name=business_config.get("tenant_name", ""),
        )

    def _note_ordering_outbound(self, outbound_text: str | None) -> None:
        ctx = getattr(self, "_ordering_turn_ctx", None)
        if not ctx:
            return
        text = (outbound_text or "").strip()
        if text:
            ctx["outbound_text"] = text

    async def _flush_ordering_turn_memory_in_finally(self) -> None:
        ctx = getattr(self, "_ordering_turn_ctx", None)
        if not ctx or ctx.get("persisted"):
            return
        outbound = ctx.get("outbound_text")
        try:
            from .memory_summarizer import persist_ordering_turn_memory

            await persist_ordering_turn_memory(
                ctx["db"],
                tenant_id=ctx["user"].id,
                conversation_id=ctx["session_key"],
                order_type=ctx["order_type"],
                inbound_text=ctx["inbound_text"],
                inbound_wamid=ctx["inbound_wamid"],
                outbound_text=outbound,
            )
            ctx["persisted"] = True
        except Exception as mem_err:
            logger.warning(
                "[CONV_AGENT] ordering memory persist failed: %s", mem_err
            )

    async def _return_ordering_execute(
        self, result: Dict[str, Any]
    ) -> Dict[str, Any]:
        self._note_ordering_outbound(result.get("response_text"))
        return result

    async def _finish_ordering_turn(self, result: Dict[str, Any]) -> Dict[str, Any]:
        self._note_ordering_outbound(result.get("response_text"))
        return result

    async def _cart_fast_path_result(
        self,
        session_key: str,
        reply: str,
        actions_taken: Optional[List[Dict[str, Any]]] = None,
        send_cart_buttons: bool = False,
        send_checkout_pay_button: bool = False,
        send_rent_buttons: Optional[str] = None,
        cards: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """
        Cart command result — text goes out via workflow whatsapp_send_message step
        (same path as all other replies). Buttons optionally after that in tool_executor.
        """
        if session_key and reply:
            await self._save_to_ccm(session_key, "assistant", reply)
        self._note_ordering_outbound(reply or None)
        return {
            "response_text": reply,
            "image_urls": [],
            "cards": cards or [],
            "order_created": False,
            "order_cancelled": False,
            "order_data": None,
            "order_notification": "",
            "escalation_triggered": False,
            "escalation_notification": "",
            "human_handoff": False,
            "actions_taken": actions_taken or [],
            "send_cart_buttons": send_cart_buttons,
            "send_checkout_pay_button": send_checkout_pay_button,
            "send_agent_mode_buttons": None,
            "send_rent_buttons": send_rent_buttons,
        }

    async def _browse_catalog_error_result(
        self,
        session_key: str,
        catalog_word: str,
        business_name: str,
    ) -> Dict[str, Any]:
        """Search failed. Do not claim the catalog is empty."""
        reply = (
            f"I couldn't load our {catalog_word} just now. "
            f"Please try again in a moment, or message {business_name} if you still need help."
        )
        return await self._cart_fast_path_result(
            session_key,
            reply,
            actions_taken=[{"tool": "search_products", "result_summary": "browse_error"}],
            send_cart_buttons=True,
        )

    async def _browse_catalog_fast_path(
        self,
        *,
        session_key: str,
        user_message: str,
        catalog_word: str,
        currency: str,
        business_name: str,
        order_type: str,
        user: User,
        db: AsyncSession,
    ) -> Dict[str, Any]:
        """Deterministic Browse Catalog: search + send cards without LLM tool loops."""
        try:
            search = await self._search_arrotech_catalog_products(user_message, user, db)
        except Exception as exc:
            logger.error("[CONV_AGENT] Browse catalog search failed: %s", exc)
            return await self._browse_catalog_error_result(session_key, catalog_word, business_name)
        if not search.get("success"):
            logger.error(
                "[CONV_AGENT] Browse catalog search failed: %s",
                search.get("result"),
            )
            return await self._browse_catalog_error_result(session_key, catalog_word, business_name)
        products = (search.get("data") or {}).get("products") or []
        if not products:
            reply = (
                f"Our {catalog_word} is empty right now — nothing is listed for sale yet. "
                f"Please check back soon, or message us if you need help from {business_name}."
            )
            return await self._cart_fast_path_result(
                session_key,
                reply,
                actions_taken=[{"tool": "search_products", "result_summary": "browse_empty"}],
                send_cart_buttons=True,
            )

        display = await self._sub_display_product_cards(
            products=products,
            session_key=session_key,
            currency=currency,
            user=user,
            db=db,
            order_type=order_type,
        )
        cards = display.get("cards") or []
        reply = (
            f"Here's what we have in our {catalog_word} right now. "
            "Tap *Add to Cart* on anything you like!"
        )
        return await self._cart_fast_path_result(
            session_key,
            reply,
            actions_taken=[
                {"tool": "search_products", "result_summary": f"browse:{len(products)}"},
                {
                    "tool": "display_product_cards",
                    "result_summary": f"sent:{display.get('cards_sent', len(cards))}",
                },
            ],
            send_cart_buttons=True,
            cards=cards,
        )

    async def _send_cart_action_buttons(
        self,
        session_key: str,
        user: User,
        db: AsyncSession,
        body_text: str = "What would you like to do next?",
        currency: str = "KES",
        to_number: str = "",
    ) -> None:
        """Cart screen: remove-item list (if not empty) + checkout / add / clear buttons."""
        if not session_key or not session_key.startswith("ccm:whatsapp:"):
            return
        try:
            parts = session_key.split(":")
            recipient = parts[3] if len(parts) >= 4 else ""
            if not recipient and to_number:
                recipient = str(to_number).strip().replace(" ", "")
            if not recipient:
                logger.warning(
                    f"[CONV_AGENT] cart buttons: no recipient (session_key={session_key!r})"
                )
                return

            from sqlalchemy import select
            from ..models import Connection, ConnectionStatus
            from .whatsapp_service import WhatsAppService
            from .whatsapp_ordering_helpers import (
                build_cart_remove_list_rows,
                cart_action_buttons,
            )

            result = await db.execute(
                select(Connection).filter(
                    Connection.user_id == user.id,
                    Connection.platform == "whatsapp",
                    Connection.status == ConnectionStatus.ACTIVE,
                )
            )
            connection = result.scalar_one_or_none()
            if not connection:
                logger.warning(
                    f"[CONV_AGENT] cart buttons: no active WhatsApp connection for user {user.id}"
                )
                return
            config = connection.config or {}
            if not config.get("access_token") or not config.get("phone_number_id"):
                logger.warning("[CONV_AGENT] cart buttons: missing WhatsApp credentials")
                return

            wa_config = {
                "access_token": config.get("access_token"),
                "phone_number_id": config.get("phone_number_id"),
            }
            wa = WhatsAppService()

            session = await context_manager.get_session_by_key(session_key)
            cart = context_manager.get_cart(session) if session else []
            has_items = len(cart) > 0

            catalog_word = "menu"
            if session and session.metadata:
                catalog_word = session.metadata.get("catalog_word", "menu")

            sections = []
            if has_items:
                remove_rows = build_cart_remove_list_rows(cart, currency)
                if remove_rows:
                    sections.append({"title": "Remove an item", "rows": remove_rows})

            button_body = (
                body_text[:1024]
                if body_text and body_text != "What would you like to do next?"
                else (
                    "Ready to checkout or keep shopping? 🛒"
                    if has_items
                    else f"Your cart is empty — browse the {catalog_word} to add items."
                )
            )

            actions = cart_action_buttons(cart_has_items=has_items, catalog_word=catalog_word)
            action_rows = [{"id": btn["id"][:200], "title": btn["title"][:24]} for btn in actions]
            # Put main actions first
            sections.insert(0, {"title": "Actions", "rows": action_rows})

            btn_result = await wa.send_list_message(
                to_number=recipient,
                body_text=button_body,
                button_label="Options",
                sections=sections,
                config=wa_config,
            )
            if not btn_result.get("success"):
                logger.warning(
                    f"[CONV_AGENT] cart action buttons failed: {btn_result.get('error')}"
                )
            else:
                await self._persist_agent_whatsapp_outbound(
                    db, user, recipient, button_body, message_type="interactive"
                )
        except Exception as e:
            logger.warning(f"[CONV_AGENT] cart action buttons failed: {e}", exc_info=True)

    async def _send_rent_quick_buttons(
        self,
        session_key: str,
        user: User,
        db: AsyncSession,
        *,
        handoff_active: bool,
        to_number: str = "",
    ) -> None:
        """Send rent-specific quick-reply buttons (balance / pay / talk to us)."""
        if not session_key or not session_key.startswith("ccm:whatsapp:"):
            return
        try:
            parts = session_key.split(":")
            recipient = parts[3] if len(parts) >= 4 else ""
            if not recipient and to_number:
                recipient = str(to_number).strip().replace(" ", "")
            if not recipient:
                return

            from sqlalchemy import select
            from ..models import Connection, ConnectionStatus
            from .whatsapp_service import WhatsAppService
            from .whatsapp_rent_helpers import rent_quick_buttons, rent_quick_button_body

            result = await db.execute(
                select(Connection).filter(
                    Connection.user_id == user.id,
                    Connection.platform == "whatsapp",
                    Connection.status == ConnectionStatus.ACTIVE,
                )
            )
            connection = result.scalar_one_or_none()
            if not connection:
                return
            config = connection.config or {}
            if not config.get("access_token") or not config.get("phone_number_id"):
                return

            wa = WhatsAppService()
            body = rent_quick_button_body(handoff_active)
            btn_result = await wa.send_quick_reply_buttons(
                to_number=recipient,
                body_text=body,
                buttons=rent_quick_buttons(handoff_active),
                config={
                    "access_token": config.get("access_token"),
                    "phone_number_id": config.get("phone_number_id"),
                },
            )
            if not btn_result.get("success"):
                logger.warning(
                    f"[CONV_AGENT] rent quick buttons failed: {btn_result.get('error')}"
                )
            else:
                await self._persist_agent_whatsapp_outbound(
                    db, user, recipient, body, message_type="interactive"
                )
        except Exception as e:
            logger.warning(f"[CONV_AGENT] rent quick buttons failed: {e}", exc_info=True)

    async def _send_agent_mode_buttons(
        self,
        session_key: str,
        user: User,
        db: AsyncSession,
        *,
        handoff_active: bool,
        to_number: str = "",
    ) -> None:
        """Send Talk to us / Order with AI reply buttons after handoff or release."""
        if not session_key or not session_key.startswith("ccm:whatsapp:"):
            return
        try:
            parts = session_key.split(":")
            recipient = parts[3] if len(parts) >= 4 else ""
            if not recipient and to_number:
                recipient = str(to_number).strip().replace(" ", "")
            if not recipient:
                return

            from sqlalchemy import select
            from ..models import Connection, ConnectionStatus
            from .whatsapp_service import WhatsAppService
            from .whatsapp_ordering_helpers import (
                agent_mode_buttons,
                agent_mode_button_body,
            )

            result = await db.execute(
                select(Connection).filter(
                    Connection.user_id == user.id,
                    Connection.platform == "whatsapp",
                    Connection.status == ConnectionStatus.ACTIVE,
                )
            )
            connection = result.scalar_one_or_none()
            if not connection:
                return
            config = connection.config or {}
            if not config.get("access_token") or not config.get("phone_number_id"):
                return

            catalog_word = "menu"
            session = await context_manager.get_session_by_key(session_key)
            if session and session.metadata:
                catalog_word = session.metadata.get("catalog_word", "menu")
                if session.metadata.get("order_type") == "rent_collection":
                    await self._send_rent_quick_buttons(
                        session_key,
                        user,
                        db,
                        handoff_active=handoff_active,
                        to_number=to_number,
                    )
                    return

            wa = WhatsAppService()
            btn_result = await wa.send_quick_reply_buttons(
                to_number=recipient,
                body_text=agent_mode_button_body(handoff_active),
                buttons=agent_mode_buttons(handoff_active, catalog_word=catalog_word),
                config={
                    "access_token": config.get("access_token"),
                    "phone_number_id": config.get("phone_number_id"),
                },
            )
            if not btn_result.get("success"):
                logger.warning(
                    f"[CONV_AGENT] agent mode buttons failed: {btn_result.get('error')}"
                )
            else:
                mode_body = agent_mode_button_body(handoff_active)
                await self._persist_agent_whatsapp_outbound(
                    db, user, recipient, mode_body, message_type="interactive"
                )
        except Exception as e:
            logger.warning(f"[CONV_AGENT] agent mode buttons failed: {e}", exc_info=True)

    # ═══════════════════════════════════════════════════════════
    # CONVERSATION HISTORY (CCM integration)
    # ═══════════════════════════════════════════════════════════

    async def _load_conversation_history(
        self,
        session_key: str,
        system_prompt: str,
        *,
        db: Optional[AsyncSession] = None,
        user: Optional[User] = None,
        order_type: str = "general",
        current_message: str = "",
    ) -> tuple[List[Dict[str, str]], bool]:
        """Load conversation history for the LLM; ordering uses priority context assembler."""
        messages: List[Dict[str, str]] = [{"role": "system", "content": system_prompt}]

        if not session_key:
            return messages, False

        try:
            from ..config import settings
            from .conversation_context_manager import context_manager

            assembler_on = bool(getattr(settings, "ORDERING_CONTEXT_ASSEMBLER_ENABLED", True))
            ordering_turn = order_type not in ("rent_collection", "support") and assembler_on

            session = await context_manager.get_session_by_key(session_key)
            if not session:
                return messages, False

            if ordering_turn and db is not None and user is not None:
                from .commerce_episodic_store import EpisodicEvent, list_episodes_recent
                from .commerce_runtime.agent_wiring import _state_from_metadata
                from .commerce_working_memory import load_working_memory
                from .context_assembler import (
                    assemble_ordering_context,
                    ordering_context_fallback,
                    resolve_ordering_model_id,
                )

                commerce_state = _state_from_metadata(session.metadata)
                model_id = resolve_ordering_model_id()
                ep_limit = int(
                    getattr(settings, "ORDERING_CONTEXT_EPISODE_TAIL_LIMIT", 200) or 200
                )
                try:
                    working_memory = await load_working_memory(
                        db,
                        tenant_id=user.id,
                        conversation_id=session_key,
                    )
                    episodes = await list_episodes_recent(
                        db,
                        tenant_id=user.id,
                        conversation_id=session_key,
                        limit=ep_limit,
                    )
                    if not episodes and session.messages:
                        for idx, msg in enumerate(session.messages[-40:]):
                            role = msg.get("role") or "user"
                            text = msg.get("content") or ""
                            if not text.strip():
                                continue
                            episodes.append(
                                EpisodicEvent(
                                    tenant_id=user.id,
                                    conversation_id=session_key,
                                    sequence=idx + 1,
                                    event_type="inbound" if role == "user" else "outbound",
                                    text=text,
                                    provider_message_id=f"ccm:{idx}",
                                )
                            )

                    assembled = assemble_ordering_context(
                        model_id=model_id,
                        system_prompt=system_prompt,
                        current_message=current_message,
                        working_memory=working_memory,
                        commerce_state=commerce_state,
                        recent_episodes=episodes,
                        summary=session.summary or "",
                        long_term_prefs=None,
                        token_budget=None,
                    )
                    tel = assembled.telemetry
                    logger.debug(
                        "[CONV_AGENT] ordering context assembled model=%s budget=%s used=%s omitted_eps=%s",
                        model_id,
                        tel.token_budget,
                        tel.token_used,
                        len(tel.omitted_episode_ids),
                    )
                    return assembled.messages, True
                except Exception as asm_err:
                    logger.warning(
                        "[CONV_AGENT] ordering context assembler failed: %s",
                        asm_err,
                        exc_info=True,
                    )
                    fallback = ordering_context_fallback(
                        current_message=current_message,
                        commerce_state=commerce_state,
                        telemetry_reason="assembler_error",
                    )
                    return fallback.messages, True

            max_tokens = getattr(settings, "ORDERING_CONTEXT_TOKEN_BUDGET", None) or getattr(
                settings, "CCM_MAX_TOKENS", 2000
            )
            context_messages = await context_manager.get_context_messages(
                session, system_prompt=system_prompt, max_tokens=max_tokens
            )

            if context_messages and len(context_messages) > 1:
                return context_messages, False

        except Exception as e:
            logger.warning(f"[CONV_AGENT] Failed to load conversation history: {e}")

        return messages, False

    async def _save_to_ccm(self, session_key: str, role: str, content: str):
        """Save a message to CCM conversation history."""
        if not session_key:
            return
        try:
            session = await context_manager.get_session_by_key(session_key)
            if session:
                await context_manager.add_message(session, role, content)
        except Exception as e:
            logger.warning(f"[CONV_AGENT] Failed to save to CCM: {e}")

    @staticmethod
    async def _persist_agent_whatsapp_outbound(
        db: AsyncSession,
        user: User,
        phone_number: str,
        content: Optional[str],
        *,
        message_type: str = "text",
        media_url: Optional[str] = None,
        whatsapp_message_id: Optional[str] = None,
    ) -> None:
        """Mirror agent outbound sends into whatsapp_messages for the dashboard inbox."""
        if not db or not user or not phone_number:
            return
        try:
            from .whatsapp_inbox_service import record_outbound_message

            await record_outbound_message(
                db,
                user_id=user.id,
                phone_number=phone_number,
                content=content,
                message_type=message_type,
                media_url=media_url,
                whatsapp_message_id=whatsapp_message_id,
                is_agent=True,
            )
        except Exception as exc:
            logger.warning(
                "[CONV_AGENT] Failed to persist outbound to inbox: %s",
                exc,
            )

    # ═══════════════════════════════════════════════════════════
    # SUB-TOOL EXECUTOR
    # ═══════════════════════════════════════════════════════════

    @staticmethod
    def _storage_config_from_business(business_config: Dict[str, Any]) -> Dict[str, Any]:
        from .whatsapp_ordering_helpers import normalize_agent_storage_settings

        bc = normalize_agent_storage_settings(business_config or {})
        return {
            "provider": bc.get("storage_provider", "none"),
            "spreadsheet_id": bc.get("storage_spreadsheet_id", ""),
            "orders_sheet_name": bc.get("storage_orders_sheet_name", "Orders"),
            "customers_sheet_name": bc.get("storage_customers_sheet_name", "Customers"),
            "transactions_sheet_name": bc.get("storage_transactions_sheet_name", "Transactions"),
            "reservations_sheet_name": bc.get("storage_reservations_sheet_name", "Reservations"),
            "airtable_base_id": bc.get("storage_airtable_base_id", ""),
            "airtable_orders_table": bc.get("storage_airtable_orders_table", "Orders"),
            "airtable_customers_table": bc.get("storage_airtable_customers_table", "Customers"),
            "airtable_transactions_table": bc.get("storage_airtable_transactions_table", "Transactions"),
            "airtable_reservations_table": bc.get("storage_airtable_reservations_table", "Reservations"),
        }

    async def _get_allowed_mpesa_phones(
        self,
        session_key: str,
        default_customer_phone: str,
        order_id: Optional[str] = None,
    ) -> set:
        """Normalized Kenyan numbers permitted for M-Pesa STK (not order lookup)."""
        allowed: set = set()

        def _add(phone: Any) -> None:
            if not phone:
                return
            normalized = normalize_ke_mpesa_phone(str(phone))
            if normalized:
                allowed.add(normalized)

        _add(default_customer_phone)
        if not session_key:
            return allowed
        try:
            session = await context_manager.get_session_by_key(session_key)
        except Exception:
            session = None
        if not session:
            return allowed
        checkout = session.metadata.get("checkout_customer") or {}
        _add(checkout.get("phone"))
        awaiting = session.metadata.get("awaiting_mpesa_payment") or {}
        _add(awaiting.get("resolved_phone"))
        if order_id:
            by_id = session.metadata.get("orders_by_id") or {}
            order_snap = by_id.get(order_id) or {}
            _add(order_snap.get("customer_phone"))
            customer = order_snap.get("customer") or {}
            if isinstance(customer, dict):
                _add(customer.get("phone"))
        return allowed

    async def _execute_sub_tool(
        self,
        tool_name: str,
        arguments: Dict[str, Any],
        kb_id: str,
        order_type: str,
        currency: str,
        business_name: str,
        storage_config: Dict[str, Any],
        session_key: str,
        user: User,
        db: AsyncSession,
        background_tasks: Optional['BackgroundTasks'] = None,
        user_message: str = "",
        default_customer_phone: str = "",
        default_customer_name: str = "",
        preferred_language: str = DEFAULT_LANGUAGE,
        business_phone: str = "",
        business_config: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Execute one of the agent's sub-tools."""
        business_config = business_config or {}

        try:
            # ── SECURITY: order & payment tools must ALWAYS use the phone number
            # that sent this WhatsApp message. Never trust a phone the LLM or the
            # customer typed — otherwise someone could view, track, or cancel
            # another person's orders (and trigger their payment) simply by
            # entering a different number (IDOR / data leak). ──
            if default_customer_phone:
                if tool_name in (
                    "create_order",
                    "validate_order",
                    "cancel_order",
                    "get_user_orders",
                    "create_reservation",
                    "request_return",
                    "request_complaint",
                ):
                    supplied = arguments.get("phone") or arguments.get("customer_phone")
                    if supplied and supplied != default_customer_phone:
                        logger.warning(
                            "[CONV_AGENT] 🔒 Overriding %s customer_phone %r → sender %r",
                            tool_name, supplied, default_customer_phone,
                        )
                    arguments["customer_phone"] = default_customer_phone
                    arguments["phone"] = default_customer_phone
                elif tool_name == "initiate_mpesa_payment":
                    order_id = str(arguments.get("order_id") or "").strip()
                    requested = arguments.get("phone_number") or ""
                    normalized_requested = normalize_ke_mpesa_phone(str(requested))
                    allowed = await self._get_allowed_mpesa_phones(
                        session_key,
                        default_customer_phone,
                        order_id or None,
                    )
                    sender_normalized = (
                        normalize_ke_mpesa_phone(default_customer_phone)
                        or default_customer_phone
                    )
                    if normalized_requested and normalized_requested in allowed:
                        arguments["phone_number"] = normalized_requested
                    else:
                        if requested and normalized_requested not in allowed:
                            logger.warning(
                                "[CONV_AGENT] 🔒 STK phone_number %r not allowlisted → sender %r",
                                requested,
                                default_customer_phone,
                            )
                        arguments["phone_number"] = sender_normalized

            from .commerce_runtime.agent_wiring import (
                RAILS_MUTATION_TOOLS,
                dispatch_rails_tool,
            )

            if tool_name in RAILS_MUTATION_TOOLS:
                async def _rails_escalate():
                    return await self._sub_escalate_to_human(
                        arguments=arguments,
                        session_key=session_key,
                        business_name=business_name,
                        customer_phone=default_customer_phone,
                        customer_name=default_customer_name,
                        preferred_language=preferred_language,
                        user_message=user_message,
                        user=user,
                        db=db,
                    )

                routed = await dispatch_rails_tool(
                    tool_name=tool_name,
                    arguments=arguments,
                    business_config=business_config,
                    order_type=order_type,
                    session_key=session_key,
                    user=user,
                    db=db,
                    currency=currency,
                    escalate=_rails_escalate if tool_name == "escalate_to_human" else None,
                )
                if routed is not None:
                    if tool_name == "create_order" and routed.get("success"):
                        await self._register_rails_order_for_payment(
                            order_data=routed.get("order_data"),
                            arguments=arguments,
                            user=user,
                            session_key=session_key,
                            business_name=business_name,
                            business_phone=business_phone,
                            currency=currency,
                        )
                    return routed

            if tool_name == "escalate_to_human":
                return await self._sub_escalate_to_human(
                    arguments=arguments,
                    session_key=session_key,
                    business_name=business_name,
                    customer_phone=default_customer_phone,
                    customer_name=default_customer_name,
                    preferred_language=preferred_language,
                    user_message=user_message,
                    user=user,
                    db=db,
                )

            if tool_name == "search_products":
                return await self._sub_search_products(
                    query=arguments.get("query", ""),
                    kb_id=kb_id,
                    user=user,
                    db=db
                )

            elif tool_name == "create_order":
                if not arguments.get("customer_phone") and default_customer_phone:
                    arguments["customer_phone"] = default_customer_phone
                if not arguments.get("customer_name") and default_customer_name:
                    arguments["customer_name"] = default_customer_name
                arguments = self._sanitize_checkout_customer_args(arguments)
                return await self._sub_create_order(
                    arguments=arguments,
                    order_type=order_type,
                    currency=currency,
                    business_name=business_name,
                    storage_config=storage_config,
                    user=user,
                    db=db,
                    background_tasks=background_tasks,
                    session_key=session_key,
                    user_message=user_message,
                    business_phone=business_phone,
                    business_config=business_config,
                )

            elif tool_name == "create_reservation":
                if not arguments.get("customer_phone") and default_customer_phone:
                    arguments["customer_phone"] = default_customer_phone
                if not arguments.get("customer_name") and default_customer_name:
                    arguments["customer_name"] = default_customer_name
                return await self._sub_create_reservation(
                    arguments=arguments,
                    business_name=business_name,
                    storage_config=storage_config,
                    user=user,
                    db=db,
                    session_key=session_key,
                    user_message=user_message,
                    business_phone=business_phone,
                    preferred_language=preferred_language,
                )

            elif tool_name == "validate_order":
                if not arguments.get("customer_phone") and default_customer_phone:
                    arguments["customer_phone"] = default_customer_phone
                if not arguments.get("customer_name") and default_customer_name:
                    arguments["customer_name"] = default_customer_name
                arguments = self._sanitize_checkout_customer_args(arguments)
                return await self._sub_validate_order(
                    arguments=arguments,
                    order_type=order_type,
                    currency=currency,
                    session_key=session_key,
                )

            elif tool_name == "manage_cart":
                return await self._sub_manage_cart(
                    arguments=arguments,
                    session_key=session_key,
                    currency=currency,
                )

            elif tool_name == "calculate_total":
                return await self._sub_calculate_total(
                    items=arguments.get("items", []),
                    currency=currency,
                    session_key=session_key,
                )

            elif tool_name == "initiate_mpesa_payment":
                return await self._sub_initiate_mpesa_payment(
                    order_id=arguments.get("order_id", ""),
                    phone_number=arguments.get("phone_number", ""),
                    amount=arguments.get("amount", 0),
                    description=arguments.get("description", f"Payment to {business_name}"),
                    session_key=session_key,
                    storage_config=storage_config,
                    business_name=business_name,
                    user=user,
                    db=db,
                )

            elif tool_name == "initiate_rent_stk_payment":
                return await self._sub_initiate_rent_stk_payment(
                    amount=arguments.get("amount", 0),
                    unit=arguments.get("unit", ""),
                    period=arguments.get("period", ""),
                    phone_number=arguments.get("phone_number") or default_customer_phone,
                    session_key=session_key,
                    business_config=business_config,
                    user=user,
                    db=db,
                )
                
            elif tool_name == "display_product_cards":
                return await self._sub_display_product_cards(
                    products=arguments.get("products", []),
                    session_key=session_key,
                    currency=currency,
                    user=user,
                    db=db,
                    order_type=order_type,
                )

            elif tool_name == "cancel_order":
                if not arguments.get("customer_phone") and default_customer_phone:
                    arguments["customer_phone"] = default_customer_phone
                return await self._sub_cancel_order(
                    arguments=arguments,
                    storage_config=storage_config,
                    business_name=business_name,
                    currency=currency,
                    user=user,
                    db=db,
                    background_tasks=background_tasks,
                )

            elif tool_name == "get_user_orders":
                if not arguments.get("customer_phone") and default_customer_phone:
                    arguments["customer_phone"] = default_customer_phone
                return await self._sub_get_user_orders(
                    arguments=arguments,
                    storage_config=storage_config,
                    user=user,
                    db=db
                )

            elif tool_name == "display_order_cards":
                return await self._sub_display_order_cards(
                    orders=arguments.get("orders", []),
                    session_key=session_key,
                    currency=currency,
                    user=user,
                    db=db,
                )

            elif tool_name == "show_options_menu":
                return {
                    "success": True,
                    "result_summary": "options_menu_requested"
                }

            else:
                # Dynamic MCP Tool execution (Harness delegation)
                if tool_name == "rent_collection":
                    arguments.setdefault("phone_number", default_customer_phone)
                    arguments["business_config"] = business_config
                from .tool_executor import ToolExecutor
                executor = ToolExecutor()
                return await executor.execute_tool(
                    tool_name,
                    arguments,
                    user,
                    db,
                    background_tasks=background_tasks,
                    skip_confirmation=True,
                )

        except Exception as e:
            logger.error(f"[CONV_AGENT] Sub-tool {tool_name} error: {e}")
            return {"success": False, "error": str(e)}

    async def _sub_escalate_to_human(
        self,
        arguments: Dict[str, Any],
        session_key: str,
        business_name: str,
        customer_phone: str,
        customer_name: str,
        preferred_language: str,
        user_message: str,
        user: User,
        db: AsyncSession,
    ) -> Dict[str, Any]:
        """Pause AI and notify business owner for live human support."""
        reason_raw = (arguments.get("reason") or "agent_escalation").strip().lower()
        reason_map = {
            "customer_requested": "customer_requested_human",
            "customer_requested_human": "customer_requested_human",
            "frustrated": "high_frustration",
            "frustration": "high_frustration",
            "complex_request": "complex_query",
            "complex": "complex_query",
            "cannot_help": "agent_escalation",
            "complaint": "high_frustration",
        }
        reason = reason_map.get(reason_raw, "agent_escalation")

        if session_key:
            await context_manager.set_human_handoff(
                session_key, reason, escalated_by="agent"
            )

        lang_name = LANGUAGE_PROFILES.get(
            preferred_language, LANGUAGE_PROFILES[DEFAULT_LANGUAGE]
        )["name"]
        summary = (arguments.get("summary") or user_message or "")[:300]
        escalation_notification = agent_intelligence.format_escalation_notification(
            business_name=business_name,
            customer_name=customer_name,
            customer_phone=customer_phone,
            reason=reason,
            last_message=summary or user_message,
            language_name=lang_name,
        )

        await self._tag_contact_for_handoff(user, customer_phone, db, reason=reason)

        try:
            from .notification_service import NotificationService
            await NotificationService.notify(
                db,
                user.id,
                "agent_escalation",
                "Human handoff requested",
                f"{customer_name or customer_phone} needs a live agent ({reason}).",
                action_url="/inbox",
                data={
                    "customer_phone": customer_phone,
                    "reason": reason,
                    "summary": summary,
                },
                entity_id=f"esc-{session_key or customer_phone}",
            )
        except Exception as e:
            logger.debug("Escalation in-app notification failed: %s", e)

        return {
            "success": True,
            "result": "Conversation escalated to human agent. AI paused for this customer.",
            "escalation_notification": escalation_notification,
            "human_handoff": True,
        }

    def _products_ready_to_display(self, tool_result: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Products a search already prepared for cards, including the JSON marker."""
        if not tool_result or not tool_result.get("success"):
            return []
        data = tool_result.get("data") or {}
        if data.get("empty"):
            return []
        products = data.get("products")
        if not isinstance(products, list) or not products:
            text = tool_result.get("result") or ""
            marker = "READY_TO_DISPLAY_PRODUCTS"
            products = []
            if marker in text:
                start = text.find("[", text.find(marker))
                if start >= 0:
                    try:
                        parsed, _ = json.JSONDecoder().raw_decode(text[start:])
                    except json.JSONDecodeError:
                        parsed = []
                    if isinstance(parsed, list):
                        products = parsed
        ready: List[Dict[str, Any]] = []
        for product in products:
            if not isinstance(product, dict):
                continue
            if not (product.get("name") or product.get("id")):
                continue
            ready.append(product)
        return ready

    async def _search_arrotech_catalog_products(
        self, query: str, user: User, db: AsyncSession
    ) -> Dict[str, Any]:
        """Search this merchant's Arrotech catalog when no knowledge base is set."""
        try:
            from .catalog_search_service import CatalogSearchService
            from .whatsapp_ordering_helpers import normalize_search_query

            search_query = normalize_search_query(query)
            hits = await CatalogSearchService().search_products(
                db, user.id, search_query, top_k=10
            )
            if not hits and search_query != query:
                hits = await CatalogSearchService().search_products(
                    db, user.id, query, top_k=10
                )
        except Exception as e:
            logger.error(f"[CONV_AGENT] Catalog search error: {e}")
            return {"success": False, "result": f"Search error: {str(e)}"}

        if not hits:
            return {
                "success": True,
                "result": (
                    "CATALOG_NO_MATCH: No products matched that request. "
                    "Tell the customer honestly in one short message. "
                    "Do NOT invent products. Do NOT call display_product_cards. "
                    "Do NOT call escalate_to_human. "
                    "Invite them to browse the catalog or describe the item differently."
                ),
                "data": {"results": [], "products": [], "empty": True},
            }

        products: List[Dict[str, Any]] = []
        results: List[Dict[str, Any]] = []
        for idx, hit in enumerate(hits):
            if not isinstance(hit, dict):
                continue
            name = (hit.get("name") or "").strip()
            if not name:
                continue
            image_url = hit.get("image_url") or ""
            try:
                price_num = float(hit.get("price") or 0)
            except (TypeError, ValueError):
                price_num = 0.0
            desc = hit.get("description") or ""
            products.append({
                "id": hit.get("sku") or f"prod_{idx}",
                "name": name,
                "price": price_num,
                "description": desc,
                "image_url": image_url,
            })
            chunk_lines = [name, f"Price: {price_num}"]
            if desc:
                chunk_lines.append(f"Description: {desc}")
            results.append({"text": "\n".join(chunk_lines), "image_url": image_url})

        if not products:
            return {
                "success": True,
                "result": (
                    "CATALOG_NO_MATCH: No products matched that request. "
                    "Tell the customer honestly in one short message. "
                    "Do NOT invent products. Do NOT call display_product_cards. "
                    "Do NOT call escalate_to_human. "
                    "Invite them to browse the catalog or describe the item differently."
                ),
                "data": {"results": [], "products": [], "empty": True},
            }

        products_json_block = (
            "\n\nREADY_TO_DISPLAY_PRODUCTS (pass this array directly as the `products` argument to display_product_cards):\n"
            + json.dumps(products, ensure_ascii=False)
        )
        instruction = (
            "\n\nINSTRUCTION: Call `display_product_cards` NOW with the READY_TO_DISPLAY_PRODUCTS "
            "JSON array above as the `products` argument. Do NOT modify the products — pass them as-is. "
            "CRITICAL: Do NOT modify the image_url values. "
            "Do NOT list products as plain text. "
            "If the customer explicitly asked to ADD items to their cart, also call "
            "`manage_cart(action='add', product_name=..., unit_price=..., quantity=...)` "
            "for each item they requested."
        )
        search_text = "\n\n".join(item["text"] for item in results)
        return {
            "success": True,
            "result": f"{search_text}{products_json_block}{instruction}",
            "data": {"results": results, "products": products},
        }

    async def _sub_search_products(
        self, query: str, kb_id: str, user: User, db: AsyncSession
    ) -> Dict[str, Any]:
        """Search the business knowledge base via RAG, or Arrotech catalog if kb_id is blank."""
        if not str(kb_id or "").strip():
            return await self._search_arrotech_catalog_products(query, user, db)

        try:
            from .whatsapp_ordering_helpers import normalize_search_query
            from .tool_executor import ToolExecutor
            executor = ToolExecutor()

            normalized_query = normalize_search_query(query)
            result = await executor.execute_tool(
                "rag_search",
                {
                    "query": normalized_query,
                    "kb_id": kb_id,
                    "top_k": 10,
                    "rerank": True,
                    "rerank_top_n": 8
                },
                user, db
            )
            if not result.get("success") and normalized_query != query:
                result = await executor.execute_tool(
                    "rag_search",
                    {
                        "query": query,
                        "kb_id": kb_id,
                        "top_k": 10,
                        "rerank": True,
                        "rerank_top_n": 8,
                    },
                    user,
                    db,
                )
            logger.info(f"[CONV_AGENT] search_products result length: {len(str(result.get('result', '')))} chars")

            if result.get("success"):
                search_text = result.get("result", "No results found")

                # ── Build structured product-image mapping ──
                # Extract per-chunk image URLs so each product's image stays
                # strictly bound to its own RAG chunk.  This prevents the LLM
                # from accidentally swapping images between products.
                structured_chunks = self._extract_structured_products_from_chunks(result)

                # ── Pre-parse products so the LLM doesn't have to ──
                # This guarantees correct image_url bindings and prevents
                # the LLM from constructing a huge JSON that gets truncated.
                pre_parsed = self._parse_products_from_search_results(
                    result.get("data", {})
                )
                # Apply programmatic image correction from chunk map
                if pre_parsed and structured_chunks:
                    pre_parsed = self._correct_product_image_urls(
                        pre_parsed, structured_chunks
                    )

                # ── Follow-up: fetch images for products that are still missing them ──
                # Broad queries like "products" or "browse catalog" return
                # summary/category chunks that list product names & prices
                # but lack image markdown.  For each imageless product, do a
                # quick targeted search by product name to grab its image
                # from the per-product chunk in the knowledge base.
                if pre_parsed:
                    imageless = [p for p in pre_parsed if not p.get("image_url")]
                    if imageless:
                        logger.info(
                            "[CONV_AGENT] %d/%d products missing images — running targeted lookups",
                            len(imageless), len(pre_parsed),
                        )
                        # Use RAGPipelineService directly to skip LLM synthesis overhead
                        from .rag_pipeline_service import RAGPipelineService
                        rag_svc = RAGPipelineService()
                        # Run all image lookups concurrently for speed
                        async def _fetch_image_for_product(product):
                            pname = product.get("name", "")
                            if not pname:
                                return
                            try:
                                img_result = await rag_svc.rag_search_query(
                                    query=pname,
                                    kb_id=kb_id,
                                    user_id=str(user.id),
                                    top_k=2,
                                    rerank=False,
                                    user=user,
                                    db=db,
                                )
                                if img_result.get("success"):
                                    # Wrap in the format _extract_structured_products_from_chunks expects
                                    wrapped = {"data": img_result}
                                    img_chunks = self._extract_structured_products_from_chunks(wrapped)
                                    if img_chunks:
                                        name_to_url = self._bind_images_to_products(
                                            [product], img_chunks
                                        )
                                        norm = self._normalize_product_name(pname)
                                        if name_to_url.get(norm):
                                            product["image_url"] = name_to_url[norm]
                                            logger.info(
                                                "[CONV_AGENT] ✅ Image found for '%s': %s",
                                                pname, product["image_url"][:80],
                                            )
                            except Exception as img_err:
                                logger.warning(
                                    "[CONV_AGENT] Image lookup failed for '%s': %s",
                                    pname, img_err,
                                )
                        await asyncio.gather(
                            *[_fetch_image_for_product(p) for p in imageless],
                            return_exceptions=True,
                        )

                products_json_block = ""
                if pre_parsed:
                    try:
                        products_json_block = (
                            "\n\nREADY_TO_DISPLAY_PRODUCTS (pass this array directly as the `products` argument to display_product_cards):\n"
                            + json.dumps(pre_parsed, ensure_ascii=False)
                        )
                    except (TypeError, ValueError):
                        products_json_block = ""

                # Build concise instruction
                if products_json_block:
                    instruction = (
                        "\n\nINSTRUCTION: Call `display_product_cards` NOW with the READY_TO_DISPLAY_PRODUCTS "
                        "JSON array above as the `products` argument. Do NOT modify the products — pass them as-is. "
                        "CRITICAL: Do NOT modify the image_url values. "
                        "Do NOT list products as plain text. "
                        "If the customer explicitly asked to ADD items to their cart, also call "
                        "`manage_cart(action='add', product_name=..., unit_price=..., quantity=...)` "
                        "for each item they requested."
                    )
                else:
                    # Fallback: include chunk map so LLM can extract manually
                    structured_block = ""
                    if structured_chunks:
                        chunks_with_images = [
                            c for c in structured_chunks if c.get("image_urls")
                        ]
                        if chunks_with_images:
                            try:
                                structured_block = (
                                    "\n\nSTRUCTURED_PRODUCT_IMAGE_MAP:\n"
                                    + json.dumps(chunks_with_images, ensure_ascii=False)
                                )
                            except (TypeError, ValueError):
                                structured_block = ""
                    products_json_block = structured_block
                    instruction = (
                        "\n\nINSTRUCTION: If products were found, call `display_product_cards` to show them. "
                        "Extract each product's id, name, price, description, and image_url. "
                        "CRITICAL: Do NOT modify, swap, or guess image_url values — use exactly what appears in the search results. "
                        "CRITICAL: If the search results indicate the product is not found or not in context, "
                        "DO NOT call `display_product_cards` and do NOT invent products. Just apologize to the customer. "
                        "Do NOT list products as plain text. "
                        "If the customer explicitly asked to ADD items, also call "
                        "`manage_cart(action='add', product_name=..., unit_price=..., quantity=...)` "
                        "for each item they requested."
                    )

                return {
                    "success": True,
                    "result": f"{search_text}{products_json_block}{instruction}",
                    "data": result.get("data", {})
                }
            else:
                return {"success": False, "result": result.get("error", "Search failed")}

        except Exception as e:
            logger.error(f"[CONV_AGENT] RAG search error: {e}")
            return {"success": False, "result": f"Search error: {str(e)}"}

    async def _sub_validate_order(
        self,
        arguments: Dict[str, Any],
        order_type: str,
        currency: str,
        session_key: str = "",
    ) -> Dict[str, Any]:
        """Validate order fields before confirmation."""
        try:
            arguments = await self._apply_saved_delivery_address(arguments, session_key)
            order_data = {
                "customer": {
                    "name": arguments.get("customer_name", ""),
                    "phone": arguments.get("customer_phone", ""),
                },
                "items": arguments.get("items", []),
                "delivery_method": arguments.get("delivery_method", "pickup"),
                "delivery_address": arguments.get("delivery_address", ""),
                "currency": currency,
                "order_type": order_type,
            }
            result = await self.order_service.handle_operation(
                operation="validate_order",
                order_data=order_data,
                order_type=order_type,
            )
            is_valid = result.get("is_valid", False)
            if is_valid:
                result["result"] = (
                    f"{result.get('message', 'Order looks good.')}\n"
                    "INSTRUCTION: Show the customer a clear order summary with total, "
                    "then ask them to reply YES to confirm before calling create_order."
                )
            return {
                "success": is_valid,
                "result": result.get(
                    "message", result.get("error", "Validation failed")
                ),
                "data": result,
            }
        except Exception as e:
            return {"success": False, "result": f"Validation error: {str(e)}"}

    async def _sub_manage_cart(
        self,
        arguments: Dict[str, Any],
        session_key: str,
        currency: str,
        catalog_word: str = "menu",
    ) -> Dict[str, Any]:
        """Add items to, view, clear, remove, or update quantities in the persisted cart."""
        from .whatsapp_ordering_helpers import (
            format_cart_summary,
            cart_cleared_message,
            cart_item_removed_message,
            cart_quantity_updated_message,
        )

        action = (arguments.get("action") or "view").strip().lower()
        product_id = arguments.get("product_id", "") or ""
        product_name = arguments.get("product_name", "") or ""
        quantity = arguments.get("quantity")
        unit_price = arguments.get("unit_price")

        # Clean unit_price and quantity
        clean_price = 0.0
        if unit_price is not None:
            try:
                if isinstance(unit_price, str):
                    import re
                    cleaned = re.sub(r'[^\d.]', '', unit_price)
                    clean_price = float(cleaned) if cleaned else 0.0
                else:
                    clean_price = float(unit_price)
            except (ValueError, TypeError):
                clean_price = 0.0

        clean_qty = 1.0
        if quantity is not None:
            try:
                if isinstance(quantity, str):
                    import re
                    cleaned = re.sub(r'[^\d.]', '', str(quantity))
                    clean_qty = float(cleaned) if cleaned else 1.0
                else:
                    clean_qty = float(quantity)
            except (ValueError, TypeError):
                clean_qty = 1.0

        if not session_key:
            return {"success": False, "result": "No active session for cart."}

        try:
            if action == "add":
                if not product_name:
                    return {
                        "success": False,
                        "result": "product_name is required to add an item to the cart.",
                    }
                item = {
                    "id": product_id or product_name[:50],
                    "name": product_name,
                    "quantity": clean_qty,
                    "unit_price": clean_price,
                }
                cart = await context_manager.add_cart_item(session_key, item)
                # The item is now persisted. Never let a formatting error turn a
                # successful add into a failure the customer sees as an error.
                try:
                    summary = format_cart_summary(cart, currency, catalog_word)
                except Exception as fmt_err:
                    logger.warning(f"[CONV_AGENT] cart summary format failed: {fmt_err}")
                    summary = ""
                result_text = f"✅ Added *{product_name}* × {item['quantity']:g} to the cart."
                if summary:
                    result_text += f"\n\n{summary}"
                return {
                    "success": True,
                    "result": result_text,
                    "cart": cart,
                    "cart_empty": False,
                }
            if action == "view":
                session = await context_manager.get_session_by_key(session_key)
                cart = context_manager.get_cart(session) if session else []
                summary = format_cart_summary(cart, currency, catalog_word)
                return {
                    "success": True,
                    "result": summary,
                    "cart": cart,
                    "cart_empty": len(cart) == 0,
                }

            if action == "clear":
                await context_manager.clear_cart(session_key)
                return {
                    "success": True,
                    "result": cart_cleared_message(catalog_word),
                    "cart": [],
                    "cart_empty": True,
                }

            if action == "remove":
                cart, removed, removed_name = await context_manager.remove_cart_item(
                    session_key, product_id=product_id, product_name=product_name
                )
                if removed:
                    msg = (
                        f"{cart_item_removed_message(removed_name)}\n\n"
                        f"{format_cart_summary(cart, currency, catalog_word)}"
                    )
                else:
                    label = product_name or product_id or "that item"
                    msg = (
                        f"I couldn't find *{label}* in your cart.\n\n"
                        f"{format_cart_summary(cart, currency, catalog_word)}"
                    )
                return {
                    "success": True,
                    "result": msg,
                    "cart": cart,
                    "removed": removed,
                }

            if action == "set_quantity":
                if quantity is None:
                    return {
                        "success": False,
                        "result": "Please specify quantity for set_quantity.",
                    }
                qty = clean_qty
                cart, ok, item_name, key = await context_manager.set_cart_item_quantity(
                    session_key,
                    qty,
                    product_id=product_id,
                    product_name=product_name,
                )
                if not ok:
                    label = product_name or product_id or "that item"
                    return {
                        "success": False,
                        "result": (
                            f"I couldn't find *{label}* in your cart.\n\n"
                            f"{format_cart_summary(cart, currency, catalog_word)}"
                        ),
                        "cart": cart,
                    }
                msg = (
                    f"{cart_quantity_updated_message(item_name, qty)}\n\n"
                    f"{format_cart_summary(cart, currency, catalog_word)}"
                )
                return {
                    "success": True,
                    "result": msg,
                    "cart": cart,
                }

            return {"success": False, "result": f"Unknown cart action: {action}"}

        except Exception as e:
            logger.error(f"[CONV_AGENT] manage_cart error: {e}")
            return {"success": False, "result": f"Cart error: {str(e)}"}

    async def _handle_reservation_flow(
        self,
        *,
        session_key: str,
        user_message: str,
        order_type: str,
        reservations_enabled: bool,
        business_name: str,
        customer_name: str,
        customer_phone: str,
        storage_config: Dict[str, Any],
        preferred_language: str,
        user: User,
        db: AsyncSession,
    ) -> Optional[Dict[str, Any]]:
        """
        Deterministic, LLM-free table-reservation flow.

        Runs *before* the deterministic checkout so a reservation intent (or an
        in-progress reservation) always takes precedence over the cart flow —
        this is what stops orders and reservations from stepping on each other.
        Every field is captured from the customer verbatim, so the summary can
        never contain hallucinated dates/times/party sizes.

        Returns a response payload when it handles the turn, or ``None`` to let
        the normal pipeline continue.
        """
        from .whatsapp_ordering_helpers import (
            clean_checkout_customer_name,
            detect_order_switch_intent,
            detect_reservation_intent,
            format_reservation_summary_line,
            is_food_business,
            is_order_confirmation_message,
            is_reservation_cancel,
            is_reservation_cancel_explicit,
            parse_party_size,
        )

        if not session_key:
            return None
        if not (reservations_enabled and is_food_business(order_type)):
            return None

        try:
            session = await context_manager.get_session_by_key(session_key)
        except Exception:
            session = None
        if not session:
            return None
        if context_manager.is_human_handoff(session):
            return None

        meta = session.metadata or {}
        draft = meta.get("reservation_draft") or None
        awaiting_confirm = bool(meta.get("awaiting_reservation_confirmation"))
        pending = meta.get("pending_reservation") or {}

        intent = detect_reservation_intent(user_message)
        explicit_cancel = is_reservation_cancel_explicit(user_message)
        active = bool(draft) or awaiting_confirm

        # An explicit "cancel my booking" with nothing in progress must NOT fall
        # through to the LLM (which would try to cancel an *order*). Tell the
        # customer there's nothing to cancel and stop here.
        if explicit_cancel and not active:
            return await self._cart_fast_path_result(
                session_key,
                self._t(
                    preferred_language,
                    "You don't have a table reservation in progress right now. "
                    "If you'd like to book one, just say *book a table*. 🍽️",
                    "Kwa sasa huna nafasi ya meza inayoendelea. "
                    "Ukitaka kuweka, sema tu *book a table*. 🍽️",
                ),
                actions_taken=[{"tool": "create_reservation", "result_summary": "nothing_to_cancel"}],
                send_cart_buttons=False,
            )

        # Nothing in flight and no fresh intent → not our turn.
        if not active and not intent:
            return None

        text = (user_message or "").strip()

        # Allow the customer to bail out at any point.
        if active and is_reservation_cancel(user_message):
            await context_manager.update_session_metadata(
                session_key,
                {
                    "reservation_draft": None,
                    "pending_reservation": None,
                    "awaiting_reservation_confirmation": False,
                    "reservation_confirmed": False,
                },
            )
            return await self._cart_fast_path_result(
                session_key,
                self._t(
                    preferred_language,
                    "No problem — I've cancelled that reservation request. "
                    "Let me know if you'd like to book again or see the menu. 😊",
                    "Hakuna shida — nimeghairi ombi hilo la nafasi ya meza. "
                    "Niambie ukitaka kuweka tena au kuona menyu. 😊",
                ),
                actions_taken=[{"tool": "create_reservation", "result_summary": "cancelled"}],
                send_cart_buttons=False,
            )

        # Mid-booking the customer clearly switches to ordering food ("show menu",
        # "I want to order soda", "add X to cart"). Don't capture that as a
        # reservation field — drop the half-built booking and let the ordering
        # flow take over so the two flows never trap each other.
        if (
            active
            and detect_order_switch_intent(user_message)
            and not is_order_confirmation_message(user_message)
        ):
            await context_manager.update_session_metadata(
                session_key,
                {
                    "reservation_draft": None,
                    "pending_reservation": None,
                    "awaiting_reservation_confirmation": False,
                    "reservation_confirmed": False,
                },
            )
            return None

        # ── Confirmation stage: only a clear YES creates the booking ──
        if awaiting_confirm:
            if is_order_confirmation_message(user_message):
                return await self._finalize_reservation(
                    session_key=session_key,
                    pending=pending,
                    business_name=business_name,
                    storage_config=storage_config,
                    preferred_language=preferred_language,
                    user=user,
                    db=db,
                )
            # Not a YES and not a cancel → re-show the summary and wait.
            summary = format_reservation_summary_line(
                customer_name=pending.get("customer_name", ""),
                customer_phone=pending.get("customer_phone", ""),
                reservation_date=pending.get("reservation_date", ""),
                reservation_time=pending.get("reservation_time", ""),
                party_size=pending.get("party_size", ""),
                business_name=business_name,
            )
            return await self._cart_fast_path_result(
                session_key,
                self._t(
                    preferred_language,
                    "Just checking before I send this to the restaurant 👇\n\n"
                    + summary
                    + "\n\n(Reply *cancel* if you'd rather not book.)",
                    "Nithibitishe kabla sijatuma kwa mkahawa 👇\n\n"
                    + summary
                    + "\n\n(Jibu *cancel* usipotaka kuweka.)",
                ),
                actions_taken=[{"tool": "create_reservation", "result_summary": "awaiting_yes"}],
                send_cart_buttons=False,
            )

        # ── Collection stage: gather date → time → party size → name ──
        if draft is None:
            draft = {"name": "", "date": "", "time": "", "party_size": None}

        stage = draft.get("stage")
        if stage == "need_date":
            if text:
                draft["date"] = text
        elif stage == "need_time":
            if text:
                draft["time"] = text
        elif stage == "need_party_size":
            ps = parse_party_size(text, bare=True)
            if ps:
                draft["party_size"] = ps
        elif stage == "need_name":
            if text:
                draft["name"] = clean_checkout_customer_name(text) or text[:80]
        else:
            # First reservation message — pull only an explicit party size
            # ("for two", "party of 4") so we never mistake a date for a count.
            ps = parse_party_size(text, bare=False)
            if ps:
                draft["party_size"] = ps

        # Fall back to the WhatsApp profile name if we already know it.
        if not draft.get("name") and customer_name:
            draft["name"] = clean_checkout_customer_name(customer_name) or customer_name

        # Ask for the next missing field, one at a time.
        if not draft.get("date"):
            draft["stage"] = "need_date"
            await context_manager.update_session_metadata(
                session_key, {"reservation_draft": draft}
            )
            return await self._cart_fast_path_result(
                session_key,
                self._t(
                    preferred_language,
                    "Happy to book you a table! 🍽️ What *date* would you like to come in?",
                    "Nitakuwekea meza kwa furaha! 🍽️ Ungependa kuja *tarehe* gani?",
                ),
                actions_taken=[{"tool": "create_reservation", "result_summary": "need_date"}],
                send_cart_buttons=False,
            )
        if not draft.get("time"):
            draft["stage"] = "need_time"
            await context_manager.update_session_metadata(
                session_key, {"reservation_draft": draft}
            )
            return await self._cart_fast_path_result(
                session_key,
                self._t(
                    preferred_language,
                    "Great — and what *time* should we expect you? ⏰",
                    "Vizuri — na tukutarajie *saa* ngapi? ⏰",
                ),
                actions_taken=[{"tool": "create_reservation", "result_summary": "need_time"}],
                send_cart_buttons=False,
            )
        if not draft.get("party_size"):
            draft["stage"] = "need_party_size"
            await context_manager.update_session_metadata(
                session_key, {"reservation_draft": draft}
            )
            return await self._cart_fast_path_result(
                session_key,
                self._t(
                    preferred_language,
                    "How many *guests* will be joining? 👥",
                    "Mtakuwa *wageni* wangapi? 👥",
                ),
                actions_taken=[{"tool": "create_reservation", "result_summary": "need_party_size"}],
                send_cart_buttons=False,
            )
        if not draft.get("name"):
            draft["stage"] = "need_name"
            await context_manager.update_session_metadata(
                session_key, {"reservation_draft": draft}
            )
            return await self._cart_fast_path_result(
                session_key,
                self._t(
                    preferred_language,
                    "And lastly, what *name* should I put the reservation under? 👤",
                    "Mwisho, niweke nafasi hii kwa *jina* gani? 👤",
                ),
                actions_taken=[{"tool": "create_reservation", "result_summary": "need_name"}],
                send_cart_buttons=False,
            )

        # All fields captured → build the pending record and ask for YES.
        pending = {
            "customer_name": draft.get("name", ""),
            "customer_phone": customer_phone,
            "reservation_date": draft.get("date", ""),
            "reservation_time": draft.get("time", ""),
            "party_size": draft.get("party_size"),
            "notes": "",
        }
        await context_manager.update_session_metadata(
            session_key,
            {
                "reservation_draft": None,
                "pending_reservation": pending,
                "awaiting_reservation_confirmation": True,
                "reservation_confirmed": False,
            },
        )
        summary = format_reservation_summary_line(
            customer_name=pending["customer_name"],
            customer_phone=pending["customer_phone"],
            reservation_date=pending["reservation_date"],
            reservation_time=pending["reservation_time"],
            party_size=pending["party_size"],
            business_name=business_name,
        )
        return await self._cart_fast_path_result(
            session_key,
            summary,
            actions_taken=[{"tool": "create_reservation", "result_summary": "awaiting_yes"}],
            send_cart_buttons=False,
        )

    async def _finalize_reservation(
        self,
        *,
        session_key: str,
        pending: Dict[str, Any],
        business_name: str,
        storage_config: Dict[str, Any],
        preferred_language: str,
        user: User,
        db: AsyncSession,
    ) -> Dict[str, Any]:
        """Create the confirmed reservation, persist it, and notify the business."""
        from .reservation_service import reservation_service

        result = await reservation_service.create_reservation(
            customer_name=pending.get("customer_name", ""),
            customer_phone=pending.get("customer_phone", ""),
            reservation_date=pending.get("reservation_date", ""),
            reservation_time=pending.get("reservation_time", ""),
            party_size=pending.get("party_size"),
            notes=pending.get("notes", ""),
        )
        if not result.get("success"):
            await context_manager.update_session_metadata(
                session_key,
                {
                    "reservation_draft": None,
                    "pending_reservation": None,
                    "awaiting_reservation_confirmation": False,
                    "reservation_confirmed": False,
                },
            )
            return await self._cart_fast_path_result(
                session_key,
                self._t(
                    preferred_language,
                    "Sorry, I couldn't complete that reservation just now. "
                    "Please try again in a moment. 🙏",
                    "Samahani, sikuweza kukamilisha nafasi hiyo sasa hivi. "
                    "Tafadhali jaribu tena baada ya muda. 🙏",
                ),
                actions_taken=[{"tool": "create_reservation", "result_summary": "failed"}],
                send_cart_buttons=False,
            )

        reservation = result["reservation"]

        provider = (storage_config or {}).get("provider")
        if storage_config and provider not in (None, "", "none"):
            try:
                logger.info(
                    "[CONV_AGENT] Persisting reservation %s via provider=%s sheet=%s",
                    reservation.get("reservation_id"),
                    provider,
                    (storage_config.get("reservations_sheet_name")
                     or storage_config.get("airtable_reservations_table")),
                )
                await self._persist_reservation_to_storage(
                    reservation=reservation,
                    storage_config=storage_config,
                    user=user,
                    db=db,
                )
            except Exception as persist_err:
                logger.warning(
                    "[CONV_AGENT] reservation persist failed: %s", persist_err
                )
        else:
            logger.warning(
                "[CONV_AGENT] Reservation %s NOT persisted — storage provider is "
                "'%s' (expected google_sheets/airtable). Check the workflow's "
                "storage_provider / storage_spreadsheet_id config.",
                reservation.get("reservation_id"),
                provider,
            )

        business_notification = reservation_service.format_reservation_business_notification(
            reservation, business_name
        )

        customer_msg = self._t(
            preferred_language,
            (
                f"✅ *Reservation requested!*\n\n"
                f"Ref *{reservation['reservation_id']}* — {reservation['party_size']} guest(s) on "
                f"{reservation['reservation_date']} at {reservation['reservation_time']}.\n\n"
                f"We'll message you here once *{business_name}* confirms your table. 🍽️"
            ),
            (
                f"✅ *Ombi la nafasi ya meza limepokelewa!*\n\n"
                f"Kumbukumbu *{reservation['reservation_id']}* — watu {reservation['party_size']} tarehe "
                f"{reservation['reservation_date']} saa {reservation['reservation_time']}.\n\n"
                f"Tutakujulisha hapa mara *{business_name}* itakapothibitisha meza yako. 🍽️"
            ),
        )

        await context_manager.update_session_metadata(
            session_key,
            {
                "reservation_draft": None,
                "pending_reservation": None,
                "awaiting_reservation_confirmation": False,
                "reservation_confirmed": False,
            },
        )
        await self._save_to_ccm(session_key, "assistant", customer_msg)

        return {
            "response_text": customer_msg,
            "image_urls": [],
            "cards": [],
            "order_created": True,
            "order_cancelled": False,
            "order_data": None,
            "order_notification": business_notification,
            "escalation_triggered": False,
            "escalation_notification": "",
            "human_handoff": False,
            "actions_taken": [
                {"tool": "create_reservation", "result_summary": "created"}
            ],
            "send_cart_buttons": False,
            "send_agent_mode_buttons": None,
        }

    async def _sub_create_reservation(
        self,
        arguments: Dict[str, Any],
        business_name: str = "",
        storage_config: Dict[str, Any] = None,
        user: User = None,
        db: AsyncSession = None,
        session_key: str = "",
        user_message: str = "",
        business_phone: str = "",
        preferred_language: str = DEFAULT_LANGUAGE,
    ) -> Dict[str, Any]:
        """Create a table reservation, gated by an explicit customer confirmation."""
        try:
            from .whatsapp_ordering_helpers import is_order_confirmation_message
            from .reservation_service import reservation_service

            session = None
            if session_key:
                session = await context_manager.get_session_by_key(session_key)
            pending = session.metadata.get("pending_reservation") if session else None

            # Merge saved details so a bare "yes" still carries full context
            merged: Dict[str, Any] = dict(pending or {})
            for key, value in (arguments or {}).items():
                if value not in (None, "", []):
                    merged[key] = value

            required = [
                "customer_name",
                "customer_phone",
                "reservation_date",
                "reservation_time",
                "party_size",
            ]
            missing = [f for f in required if not merged.get(f)]
            if missing:
                if session_key:
                    await context_manager.update_session_metadata(
                        session_key, {"pending_reservation": merged}
                    )
                return {
                    "success": False,
                    "result": (
                        "RESERVATION_INCOMPLETE: Still missing "
                        f"{', '.join(missing)}. Politely ask the customer for these before "
                        "calling create_reservation again."
                    ),
                    "error": "RESERVATION_INCOMPLETE",
                }

            confirmed = (
                is_order_confirmation_message(user_message)
                or bool(session and session.metadata.get("reservation_confirmed"))
            )

            if not confirmed:
                if session_key:
                    await context_manager.update_session_metadata(
                        session_key,
                        {
                            "pending_reservation": merged,
                            "awaiting_reservation_confirmation": True,
                        },
                    )
                summary = reservation_service.format_reservation_confirmation(
                    customer_name=merged.get("customer_name", ""),
                    customer_phone=merged.get("customer_phone", ""),
                    reservation_date=merged.get("reservation_date", ""),
                    reservation_time=merged.get("reservation_time", ""),
                    party_size=merged.get("party_size"),
                    business_name=business_name,
                    notes=merged.get("notes", ""),
                    lang=preferred_language,
                )
                return {
                    "success": False,
                    "result": (
                        "RESERVATION_NOT_CONFIRMED: Show the customer this summary VERBATIM "
                        "and ask them to reply YES to confirm. Do NOT call create_reservation "
                        "again until they confirm:\n\n" + summary
                    ),
                    "error": "RESERVATION_NOT_CONFIRMED",
                }

            result = await reservation_service.create_reservation(
                customer_name=merged.get("customer_name", ""),
                customer_phone=merged.get("customer_phone", ""),
                reservation_date=merged.get("reservation_date", ""),
                reservation_time=merged.get("reservation_time", ""),
                party_size=merged.get("party_size"),
                notes=merged.get("notes", ""),
            )
            if not result.get("success"):
                return {
                    "success": False,
                    "result": result.get("error", "Could not create the reservation."),
                    "error": "RESERVATION_FAILED",
                }

            reservation = result["reservation"]

            # Persist to the tenant's connected storage (best-effort)
            if storage_config and storage_config.get("provider") not in (None, "", "none"):
                try:
                    await self._persist_reservation_to_storage(
                        reservation=reservation,
                        storage_config=storage_config,
                        user=user,
                        db=db,
                    )
                except Exception as persist_err:
                    logger.warning(
                        "[CONV_AGENT] reservation persist failed: %s", persist_err
                    )

            business_notification = reservation_service.format_reservation_business_notification(
                reservation, business_name
            )

            customer_msg = self._t(
                preferred_language,
                (
                    f"✅ *Reservation requested!*\n\n"
                    f"Ref *{reservation['reservation_id']}* — {reservation['party_size']} guest(s) on "
                    f"{reservation['reservation_date']} at {reservation['reservation_time']}.\n\n"
                    f"We'll message you here once *{business_name}* confirms your table. 🍽️"
                ),
                (
                    f"✅ *Ombi la nafasi ya meza limepokelewa!*\n\n"
                    f"Kumbukumbu *{reservation['reservation_id']}* — watu {reservation['party_size']} tarehe "
                    f"{reservation['reservation_date']} saa {reservation['reservation_time']}.\n\n"
                    f"Tutakujulisha hapa mara *{business_name}* itakapothibitisha meza yako. 🍽️"
                ),
            )

            return {
                "success": True,
                "result": (
                    "RESERVATION_CREATED: Relay this confirmation to the customer verbatim:\n\n"
                    + customer_msg
                ),
                "reservation_id": reservation["reservation_id"],
                "reservation_notification": business_notification,
            }

        except Exception as e:
            logger.error(f"[CONV_AGENT] _sub_create_reservation error: {e}", exc_info=True)
            return {
                "success": False,
                "result": f"Reservation error: {str(e)}",
                "error": "RESERVATION_ERROR",
            }

    async def _register_rails_order_for_payment(
        self,
        *,
        order_data: Any,
        arguments: Dict[str, Any],
        user: User,
        session_key: str,
        business_name: str,
        business_phone: str,
        currency: str,
    ) -> None:
        """Put the payable total where the existing STK lookup already reads it."""
        if not isinstance(order_data, dict) or not order_data.get("order_id"):
            return
        notify_phone = (
            arguments.get("customer_phone")
            or order_data.get("customer_phone")
            or ""
        )
        if notify_phone and user:
            from .order_tracking_service import order_tracking_service

            order_tracking_service.register_order(
                str(user.id),
                order_data["order_id"],
                notify_phone,
                order_data,
                business_name=business_name,
                business_phone=business_phone,
                currency=currency,
                session_key=session_key,
            )
        if not session_key:
            return
        try:
            session = await context_manager.get_session_by_key(session_key)
            if session:
                by_id = dict(session.metadata.get("orders_by_id") or {})
                by_id[order_data["order_id"]] = order_data
                await context_manager.update_session_metadata(
                    session_key, {"orders_by_id": by_id}
                )
        except Exception as sess_err:
            logger.warning(
                "[CONV_AGENT] Failed to cache rails order in session: %s", sess_err
            )

    async def _mark_commerce_placed(
        self, session_key: str, order_data: Optional[Dict[str, Any]]
    ) -> None:
        """Record that checkout finished so a second confirm cannot greet or place again."""
        if not session_key:
            return
        order_id = ""
        if isinstance(order_data, dict):
            order_id = str(order_data.get("order_id") or "")
        try:
            await context_manager.update_session_metadata(
                session_key,
                {"commerce_phase": "placed", "placed_order_id": order_id},
            )
        except Exception as e:
            logger.warning("[CONV_AGENT] commerce_phase placed update failed: %s", e)

    async def _sub_create_order(
        self,
        arguments: Dict[str, Any],
        order_type: str,
        currency: str,
        business_name: str,
        storage_config: Dict[str, Any] = None,
        user: User = None,
        db: AsyncSession = None,
        background_tasks: Optional['BackgroundTasks'] = None,
        session_key: str = "",
        user_message: str = "",
        business_phone: str = "",
        business_config: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Create an order via OrderService, then persist to connected storage."""
        try:
            from .commerce_runtime.agent_wiring import dispatch_rails_tool

            routed = await dispatch_rails_tool(
                tool_name="create_order",
                arguments=arguments,
                business_config=business_config,
                order_type=order_type,
                session_key=session_key,
                user=user,
                db=db,
                currency=currency,
            )
            if routed is not None:
                if routed.get("success"):
                    await self._register_rails_order_for_payment(
                        order_data=routed.get("order_data"),
                        arguments=arguments,
                        user=user,
                        session_key=session_key,
                        business_name=business_name,
                        business_phone=business_phone,
                        currency=currency,
                    )
                    await self._mark_commerce_placed(session_key, routed.get("order_data"))
                return routed

            from .whatsapp_ordering_helpers import is_order_confirmation_message

            arguments = await self._apply_saved_delivery_address(arguments, session_key)

            session = None
            if session_key:
                session = await context_manager.get_session_by_key(session_key)

            # ── Idempotency: atomically claim the right to create an order ──
            # Uses UPDATE … WHERE order_id IS NULL — PostgreSQL row-level locking
            # means only one worker can win, even if two check simultaneously.
            meta_msg_id = (session.metadata.get("meta_message_id") or "") if session else ""
            if meta_msg_id and user and db:
                try:
                    from .idempotency_service import idempotency_service
                    claimed, existing_order_id = await idempotency_service.claim_order_creation(
                        db, user.id, meta_msg_id
                    )
                    if not claimed:
                        logger.info(
                            "[CONV_AGENT] Idempotency: order %s already created for "
                            "message %s — skipping duplicate",
                            existing_order_id, meta_msg_id,
                        )
                        return {
                            "success": True,
                            "result": f"Order {existing_order_id or '(in progress)'} already placed",
                            "order_data": {"order_id": existing_order_id},
                            "idempotent_skip": True,
                        }
                except Exception as idemp_err:
                    logger.warning(
                        "[CONV_AGENT] Idempotency claim failed (proceeding): %s",
                        idemp_err,
                    )

            pending = (
                session.metadata.get("pending_confirmation") if session else None
            )
            confirm_phase = ""
            if session:
                confirm_phase = str(session.metadata.get("commerce_phase") or "")
            if confirm_phase != "awaiting_yes":
                return {
                    "success": False,
                    "result": "Reply YES to confirm your order.",
                    "error": "not_awaiting_yes",
                }
            confirmed = (
                is_order_confirmation_message(
                    user_message,
                    phase="awaiting_yes",
                )
                or (session and session.metadata.get("order_confirmed"))
            )
            if not pending:
                # Try to auto-create pending_confirmation from cart
                if session_key:
                    cart_session = await context_manager.get_session_by_key(session_key)
                    cart = context_manager.get_cart(cart_session) if cart_session else []
                    if cart:
                        logger.info(
                            "[CONV_AGENT] create_order: auto-creating pending_confirmation from cart (%d items)",
                            len(cart),
                        )
                        await context_manager.set_pending_confirmation(
                            session_key, cart, {"source": "auto_from_cart_at_create"}
                        )
                        pending = {"items": cart}
                if not pending:
                    return {
                        "success": False,
                        "result": (
                            "CHECKOUT_REQUIRED: Call calculate_total first, show the customer "
                            "the order summary with total, then ask them to reply YES (or Ndio) "
                            "to confirm before create_order."
                        ),
                        "error": "CHECKOUT_REQUIRED",
                    }
            if not confirmed:
                return {
                    "success": False,
                    "result": (
                        "ORDER_NOT_CONFIRMED: The customer has not confirmed yet. "
                        "Show them the order summary with total and ask them to reply "
                        "YES (or Ndio) to confirm. Do NOT call create_order until they confirm."
                    ),
                    "error": "ORDER_NOT_CONFIRMED",
                }

            order_result = await self.order_service.handle_operation(
                operation="create_order",
                customer_name=arguments.get("customer_name", ""),
                customer_phone=arguments.get("customer_phone", ""),
                customer_email=arguments.get("customer_email", ""),
                items=arguments.get("items", []),
                order_type=order_type,
                delivery_method=arguments.get("delivery_method", "pickup"),
                delivery_address=arguments.get("delivery_address", ""),
                table_number=arguments.get("table_number", ""),
                notes=arguments.get("notes", ""),
                currency=currency,
                business_name=business_name
            )

            if order_result.get("success"):
                order_obj = order_result.get("order") or order_result

                # ── Idempotency: finalize — replace '__creating__' sentinel with real order_id ──
                new_order_id = order_obj.get("order_id", "")
                if meta_msg_id and user and db and new_order_id:
                    try:
                        from .idempotency_service import idempotency_service
                        await idempotency_service.finalize_order_creation(
                            db, user.id, meta_msg_id, new_order_id
                        )
                    except Exception as rec_err:
                        logger.warning(
                            "[CONV_AGENT] Idempotency finalize_order_creation failed: %s",
                            rec_err,
                        )

                if session_key:
                    try:
                        session = await context_manager.get_session_by_key(session_key)
                        loc = (
                            context_manager.get_delivery_location(session)
                            if session
                            else {}
                        )
                        if loc:
                            order_obj["delivery_location"] = loc
                            order_obj["delivery_latitude"] = loc.get("latitude")
                            order_obj["delivery_longitude"] = loc.get("longitude")
                    except Exception:
                        pass

                receipt = await self.order_service.handle_operation(
                    operation="format_order_receipt",
                    order_data=order_obj,
                    business_name=business_name,
                    business_phone=business_phone,
                    currency=currency,
                )
                order_result["receipt"] = receipt.get("result", "")

                if storage_config and storage_config.get("provider") not in (None, "", "none"):
                    await self._persist_to_storage(
                        order_data=order_obj,
                        storage_config=storage_config,
                        business_name=business_name,
                        user=user,
                        db=db,
                        background_tasks=background_tasks,
                    )

                if session_key:
                    try:
                        await context_manager.clear_pending_confirmation(session_key)
                    except Exception as e:
                        logger.warning(f"[CONV_AGENT] clear_pending_confirmation: {e}")

                notify_phone = arguments.get("customer_phone", "")
                if notify_phone and user and order_obj.get("order_id"):
                    from .order_tracking_service import order_tracking_service

                    order_tracking_service.register_order(
                        str(user.id),
                        order_obj["order_id"],
                        notify_phone,
                        order_obj,
                        business_name=business_name,
                        business_phone=business_phone,
                        currency=currency,
                    )

                if session_key and order_obj.get("order_id"):
                    try:
                        session = await context_manager.get_session_by_key(session_key)
                        if session:
                            by_id = dict(session.metadata.get("orders_by_id") or {})
                            by_id[order_obj["order_id"]] = order_obj
                            await context_manager.update_session_metadata(
                                session_key,
                                {
                                    "orders_by_id": by_id,
                                    "commerce_phase": "placed",
                                    "placed_order_id": order_obj["order_id"],
                                },
                            )
                    except Exception as sess_err:
                        logger.warning(
                            "[CONV_AGENT] Failed to cache order in session: %s", sess_err
                        )
                elif session_key:
                    await self._mark_commerce_placed(session_key, order_obj)

                if getattr(settings, "ORDER_TRACKING_ENABLED", True):
                    if notify_phone and user:
                        if background_tasks:
                            background_tasks.add_task(
                                self._bg_notify_order_placed,
                                str(user.id),
                                notify_phone,
                                order_result,
                                business_name,
                                business_phone,
                                currency,
                                meta_msg_id,
                            )
                        else:
                            await self._bg_notify_order_placed(
                                str(user.id),
                                notify_phone,
                                order_result,
                                business_name,
                                business_phone,
                                currency,
                                meta_msg_id,
                            )

            return {
                "success": order_result.get("success", False),
                "result": order_result.get("result", "Order creation failed"),
                "order_data": order_result,
            }

        except Exception as e:
            logger.error(f"[CONV_AGENT] Order creation error: {e}")
            return {"success": False, "result": f"Order error: {str(e)}"}

    @staticmethod
    async def _bg_notify_order_placed(
        user_id: str,
        customer_phone: str,
        order_data: Dict[str, Any],
        business_name: str,
        business_phone: str,
        currency: str,
        meta_message_id: str = "",
    ) -> None:
        """Background task: confirmation, receipt, and tracking registry."""
        try:
            from ..database import tenant_session
            from ..models import User
            from sqlalchemy import select
            from .order_tracking_service import order_tracking_service

            # Use tenant_session() so RLS is automatically enforced
            async with tenant_session(user_id) as db:
                result = await db.execute(select(User).where(User.id == user_id))
                user = result.scalar_one_or_none()
                if not user:
                    return
                await order_tracking_service.notify_order_placed(
                    user=user,
                    db=db,
                    customer_phone=customer_phone,
                    order_data=order_data,
                    business_name=business_name,
                    business_phone=business_phone,
                    currency=currency,
                    meta_message_id=meta_message_id,
                )
        except Exception as e:
            logger.warning(f"[CONV_AGENT] Order tracking notify failed: {e}")

    async def _sub_calculate_total(
        self,
        items: List[Dict],
        currency: str,
        session_key: str = "",
    ) -> Dict[str, Any]:
        """Calculate order total via OrderService."""
        try:
            result = await self.order_service.handle_operation(
                operation="calculate_order_total",
                items=items,
                currency=currency
            )
            if result.get("success") and session_key:
                try:
                    await context_manager.set_pending_confirmation(
                        session_key, items, result
                    )
                except Exception as e:
                    logger.warning(f"[CONV_AGENT] set_pending_confirmation: {e}")
            return {
                "success": True,
                "result": (
                    f"{result.get('result', '')}\n"
                    "INSTRUCTION: Present this total to the customer and ask them to reply "
                    "YES to confirm the order."
                ),
                "data": result
            }
        except Exception as e:
            return {"success": False, "result": f"Calculation error: {str(e)}"}

    async def _customer_owns_order(
        self,
        order_id: str,
        customer_phone: str,
        storage_config: Dict[str, Any],
        user: User,
        db: AsyncSession,
    ) -> bool:
        """
        Return True only if ``order_id`` belongs to ``customer_phone``.

        Checks the ephemeral order-tracking registry first (fast), then the
        connected storage (orders are looked up filtered by the customer's
        phone, so a match proves ownership). Used to gate cancellation so a
        customer can never act on another person's order.
        """
        oid = str(order_id or "").strip().lower()
        if not oid or not customer_phone:
            return False

        # 1) Tracking registry (records the phone the order was placed from)
        try:
            from .order_tracking_service import order_tracking_service
            reg = order_tracking_service.get_registered_order(str(user.id), order_id)
            if reg and reg.get("customer_phone"):
                reg_digits = re.sub(r"\D", "", str(reg.get("customer_phone")))
                snd_digits = re.sub(r"\D", "", str(customer_phone))
                if reg_digits and (reg_digits == snd_digits or reg_digits.endswith(snd_digits[-9:]) or snd_digits.endswith(reg_digits[-9:])):
                    return True
        except Exception as e:
            logger.warning(f"[CONV_AGENT] ownership registry check failed: {e}")

        # 2) Connected storage — list THIS customer's orders and look for the id
        provider = (storage_config or {}).get("provider", "none")
        if provider in (None, "", "none"):
            # No persistent store to verify against; rely on the registry result
            # above (already returned True if matched). Be safe → deny.
            return False
        try:
            if provider == "arrotech_db":
                from .commerce_storage_service import CommerceStorageService

                owned = await CommerceStorageService().get_order(
                    db, user.id, str(order_id or "").strip()
                )
                return bool(
                    owned and _phones_match(owned.customer_phone, customer_phone)
                )

            from .tool_executor import ToolExecutor
            executor = ToolExecutor()
            orders = []
            if provider == "google_sheets":
                orders = await self._get_orders_from_google_sheets(executor, customer_phone, storage_config, user, db)
            elif provider == "airtable":
                orders = await self._get_orders_from_airtable(executor, customer_phone, storage_config, user, db)
            for o in orders or []:
                if str(o.get("Order ID", "")).strip().lower() == oid:
                    return True
        except Exception as e:
            logger.warning(f"[CONV_AGENT] ownership storage check failed: {e}")
        return False

    async def _sub_cancel_order(
        self,
        arguments: Dict[str, Any],
        storage_config: Dict[str, Any],
        business_name: str,
        currency: str,
        user: User,
        db: AsyncSession,
        background_tasks: Optional['BackgroundTasks'] = None,
    ) -> Dict[str, Any]:
        """Cancel an order and update connected storage."""
        try:
            order_id = arguments.get("order_id", "")
            reason = arguments.get("reason", "Customer requested cancellation via chat")
            customer_phone = arguments.get("customer_phone", "")

            # SECURITY: only allow cancelling an order that actually belongs to
            # this customer (the WhatsApp sender). Prevents anyone from cancelling
            # another person's order by typing/guessing an order ID.
            if customer_phone:
                owns = await self._customer_owns_order(
                    order_id, customer_phone, storage_config, user, db
                )
                if not owns:
                    return {
                        "success": False,
                        "result": (
                            "I couldn't find that order under your number. You can only "
                            "cancel your own orders — tap *My Orders* to see them and use "
                            "the Cancel button on the one you want."
                        ),
                    }

            from .order_tracking_service import order_tracking_service
            registry = order_tracking_service.get_registered_order(str(user.id), order_id)
            if registry and registry.get("status") == "cancelled":
                return {
                    "success": False,
                    "result": "This order has already been cancelled previously.",
                }

            cancel_result = await self.order_service.handle_operation(
                operation="cancel_order",
                order_id=order_id,
                reason=reason,
                cancelled_by="customer"
            )

            if cancel_result.get("success"):
                if storage_config and storage_config.get("provider") not in (None, "", "none"):
                    provider = storage_config.get("provider")
                    if background_tasks:
                        background_tasks.add_task(
                            self._run_update_task,
                            provider, order_id, "Cancelled", storage_config, user
                        )
                    else:
                        await self._run_update_task(
                            provider, order_id, "Cancelled", storage_config, user
                        )

                if getattr(settings, "ORDER_TRACKING_ENABLED", True) and customer_phone and user:
                    if background_tasks:
                        background_tasks.add_task(
                            self._bg_notify_status_change,
                            str(user.id),
                            order_id,
                            "cancelled",
                            customer_phone,
                            business_name,
                            currency,
                            "",
                        )
                    else:
                        await self._bg_notify_status_change(
                            str(user.id),
                            order_id,
                            "cancelled",
                            customer_phone,
                            business_name,
                            currency,
                            "",
                        )

            return {
                "success": cancel_result.get("success", False),
                "result": cancel_result.get("message", "Order cancellation failed"),
                "cancellation_data": cancel_result
            }

        except Exception as e:
            logger.error(f"[CONV_AGENT] Order cancellation error: {e}")
            return {"success": False, "result": f"Cancellation error: {str(e)}"}

    @staticmethod
    async def _bg_notify_status_change(
        user_id: str,
        order_id: str,
        new_status: str,
        customer_phone: str,
        business_name: str,
        currency: str,
        notes: str,
    ) -> None:
        try:
            from ..database import get_session_maker
            from ..models import User
            from sqlalchemy import select
            from .order_tracking_service import order_tracking_service

            session_maker = get_session_maker()
            async with session_maker() as db:
                result = await db.execute(select(User).where(User.id == user_id))
                user = result.scalar_one_or_none()
                if not user:
                    return
                await order_tracking_service.notify_status_change(
                    user=user,
                    db=db,
                    order_id=order_id,
                    new_status=new_status,
                    customer_phone=customer_phone,
                    business_name=business_name,
                    currency=currency,
                    notes=notes,
                )
        except Exception as e:
            logger.warning(f"[CONV_AGENT] Status tracking notify failed: {e}")

    async def _sub_get_user_orders(
        self,
        arguments: Dict[str, Any],
        storage_config: Dict[str, Any],
        user: User,
        db: AsyncSession
    ) -> Dict[str, Any]:
        """Fetch user order history from connected storage."""
        customer_phone = arguments.get("customer_phone", "")
        if not customer_phone:
            return {"success": False, "result": "Customer phone number is required to look up orders."}

        provider = storage_config.get("provider", "none")
        if provider in (None, "", "none"):
            return {"success": False, "result": "No database connected. Cannot retrieve order history."}

        try:
            from .tool_executor import ToolExecutor
            executor = ToolExecutor()
            
            orders = []
            if provider == "google_sheets":
                orders = await self._get_orders_from_google_sheets(executor, customer_phone, storage_config, user, db)
            elif provider == "airtable":
                orders = await self._get_orders_from_airtable(executor, customer_phone, storage_config, user, db)
            elif provider == "arrotech_db":
                orders = await self._get_orders_from_arrotech_db(customer_phone, user, db)
            else:
                return {"success": False, "result": f"Storage provider {provider} is not supported for order history."}

            if not orders:
                return {"success": True, "result": f"No orders found for phone number {customer_phone}."}

            # Statuses that allow cancellation (from STATUS_TRANSITIONS in order_service.py)
            CANCELLABLE_STATUSES = {"pending", "confirmed", "preparing", "ready", "shipped", "out_for_delivery"}

            # Enrich orders with cancellability flag and format for the LLM as JSON
            simplified_orders = []
            for o in orders:
                status_raw = (o.get("Status") or "").strip().lower().replace(" ", "_")
                is_cancellable = status_raw in CANCELLABLE_STATUSES

                simplified_orders.append({
                    "order_id": o.get('Order ID'),
                    "status": o.get('Status'),
                    "date": o.get('Created At'),
                    "total": f"{o.get('Subtotal')} {o.get('Currency', 'KES')}",
                    "items": o.get('Items'),
                    "can_cancel": is_cancellable,
                    "can_pay": status_raw == "pending",
                })
            
            import json
            summary = (
                f"Found {len(orders)} order(s) for {customer_phone}.\n\n"
                f"INSTRUCTION: You MUST now call `display_order_cards`. You may filter this JSON array to match the customer's request (e.g., only pass 'pending' orders if they asked for pending orders) before passing it as the 'orders' argument:\n"
                f"{json.dumps(simplified_orders, indent=2)}\n\n"
                "CRITICAL: Do NOT list these orders in text in your response to the user. The interactive cards are the ONLY way orders should be shown."
            )
            return {"success": True, "result": summary, "orders": orders}

        except Exception as e:
            logger.error(f"[CONV_AGENT] Get user orders error: {e}")
            return {"success": False, "result": f"Failed to retrieve order history: {str(e)}"}

    async def _get_orders_from_google_sheets(
        self, executor, phone: str, storage_config: Dict[str, Any], user: User, db: AsyncSession
    ) -> List[Dict[str, Any]]:
        spreadsheet_id = storage_config.get("spreadsheet_id", "")
        if not spreadsheet_id:
            return []

        sheet_name = (storage_config.get("orders_sheet_name") or "Orders").strip() or "Orders"
        
        orders_headers_required = list(_ORDERS_SHEET_HEADERS)
        
        orders_headers = await self._ensure_sheet_headers_with_fallback(
            executor=executor,
            spreadsheet_id=spreadsheet_id,
            preferred_sheet=sheet_name,
            fallback_sheets=[],
            required_headers=orders_headers_required,
            user=user,
            db=db,
            candidate_sheets=_orders_sheet_tab_candidates(sheet_name),
        )
        if not orders_headers:
            return []
            
        actual_sheet_name = orders_headers["sheet_name"]
        headers = orders_headers["headers"]
        header_norms = [_normalize_header(h) for h in headers]

        target_norm = _normalize_header("Customer Phone")
        if target_norm not in header_norms:
            return []

        phone_idx = header_norms.index(target_norm)

        # Memory-safe: read ONLY the Customer Phone column to find matching rows,
        # then read just those rows — instead of loading the whole sheet (!A:ZZ),
        # which OOM-killed the worker as the sheet grew.
        phone_col = _col_idx_to_a1(phone_idx)
        phone_res = await executor.execute_tool(
            "google_workspace_sheets",
            {
                "operation": "read_range",
                "spreadsheet_id": spreadsheet_id,
                "range_name": f"{_escape_sheet_name(actual_sheet_name)}!{phone_col}:{phone_col}",
            },
            user,
            db,
        )
        if not phone_res.get("success"):
            return []
        phone_values = phone_res.get("values") or []
        if len(phone_values) < 2:
            return []

        # Collect matching 1-based row numbers, newest first (rows are appended
        # at the bottom), capped at 10 to keep context and API calls bounded.
        matched_row_nums: List[int] = []
        for i in range(len(phone_values) - 1, 0, -1):  # skip header row (index 0)
            cell = phone_values[i]
            cell_val = _safe_str(cell[0]) if (cell and len(cell) > 0) else ""
            if _phones_match(cell_val, phone):
                matched_row_nums.append(i + 1)
                if len(matched_row_nums) >= 10:
                    break

        if not matched_row_nums:
            return []

        key_fields = ["Order ID", "Status", "Created At", "Subtotal", "Currency", "Items"]
        key_indices = {}
        for f in key_fields:
            fn = _normalize_header(f)
            if fn in header_norms:
                key_indices[f] = header_norms.index(fn)

        found_orders = []
        for row_num in matched_row_nums:
            row = await self._read_single_sheet_row(
                executor=executor,
                spreadsheet_id=spreadsheet_id,
                sheet_name=actual_sheet_name,
                row_num=row_num,
                user=user,
                db=db,
            )
            order = {}
            for f, idx in key_indices.items():
                order[f] = _safe_str(row[idx]) if len(row) > idx else ""
            found_orders.append(order)

        return found_orders

    async def _get_orders_from_airtable(
        self, executor, phone: str, storage_config: Dict[str, Any], user: User, db: AsyncSession
    ) -> List[Dict[str, Any]]:
        base_id = storage_config.get("airtable_base_id", "")
        if not base_id:
            return []
            
        table_name = storage_config.get("airtable_orders_table", "Orders")
        
        search_res = await executor.execute_tool(
            "airtable_record_management",
            {
                "operation": "search_records",
                "base_id": base_id,
                "table_name": table_name,
                "formula": f"{{Customer Phone}} = '{phone}'",
                "max_records": 10
            },
            user,
            db
        )
        
        records = search_res.get("records", []) if search_res.get("success") else []
        if not records and not search_res.get("success"):
            # Try read_records fallback
            read_res = await executor.execute_tool(
                "airtable_record_management",
                {
                    "operation": "read_records",
                    "base_id": base_id,
                    "table_name": table_name,
                    "max_records": 100
                },
                user,
                db
            )
            all_records = read_res.get("records", []) if read_res.get("success") else []
            records = [r for r in all_records if _phones_match(r.get("fields", {}).get("Customer Phone"), phone)][:10]

        found_orders = []
        for r in records:
            fields = r.get("fields", {})
            found_orders.append({
                "Order ID": fields.get("Order ID", ""),
                "Status": fields.get("Status", ""),
                "Created At": fields.get("Created At", ""),
                "Subtotal": fields.get("Subtotal", ""),
                "Currency": fields.get("Currency", "KES"),
                "Items": fields.get("Items", "")
            })
            
        return found_orders

    async def _get_orders_from_arrotech_db(
        self, phone: str, user: User, db: AsyncSession
    ) -> List[Dict[str, Any]]:
        from sqlalchemy import select

        from ..models import CommerceOrder

        digits = re.sub(r"\D", "", str(phone or ""))
        last9 = digits[-9:] if len(digits) >= 9 else digits
        if not last9:
            return []

        result = await db.execute(
            select(CommerceOrder)
            .where(
                CommerceOrder.user_id == user.id,
                CommerceOrder.customer_phone.contains(last9),
            )
            .order_by(CommerceOrder.created_at.desc(), CommerceOrder.id.desc())
        )
        found_orders = []
        for order in result.scalars().all():
            if not _phones_match(order.customer_phone, phone):
                continue
            items = order.line_items
            if isinstance(items, list):
                items_summary = "; ".join(
                    f"{it.get('name', '?')} x{it.get('quantity', it.get('qty', 1))}"
                    for it in items
                    if isinstance(it, dict)
                )
            else:
                items_summary = str(items or "")
            found_orders.append({
                "Order ID": order.external_order_id,
                "Status": order.status,
                "Created At": order.created_at.isoformat() if order.created_at else "",
                "Subtotal": str(order.total),
                "Currency": order.currency or "KES",
                "Items": items_summary,
            })
        return found_orders

    async def _fetch_order_from_arrotech_db(
        self, order_id: str, user: User, db: AsyncSession
    ) -> Optional[Dict[str, Any]]:
        from .commerce_storage_service import CommerceStorageService

        order = await CommerceStorageService().get_order(db, user.id, order_id)
        if order is None:
            return None
        try:
            subtotal = float(order.total)
        except (TypeError, ValueError):
            subtotal = 0
        return {
            "order_id": order.external_order_id,
            "items": list(order.line_items or []),
            "subtotal": subtotal,
            "customer_name": order.customer_name,
            "customer_phone": order.customer_phone,
            "delivery_method": order.delivery_method,
            "currency": order.currency or "KES",
        }

    async def _resolve_order_for_payment(
        self,
        *,
        order_id: str,
        user: User,
        db: AsyncSession,
        session_key: str = "",
        storage_config: Optional[Dict[str, Any]] = None,
        amount_hint: Any = 0,
    ) -> tuple[Optional[Dict[str, Any]], float]:
        """
        Resolve order snapshot + payable amount for STK push.
        Tries tracking cache, session metadata, then connected storage.
        """
        from .order_tracking_service import order_tracking_service

        owner_ids = []
        session_owner = order_tracking_service.owner_id_from_session_key(
            session_key, str(user.id)
        )
        for candidate in (session_owner, str(user.id)):
            if candidate and candidate not in owner_ids:
                owner_ids.append(candidate)

        order_snapshot: Optional[Dict[str, Any]] = None
        for owner_id in owner_ids:
            order_snapshot = order_tracking_service.get_order_snapshot(owner_id, order_id)
            if order_snapshot:
                break

        if not order_snapshot and session_key:
            try:
                session = await context_manager.get_session_by_key(session_key)
                if session:
                    by_id = session.metadata.get("orders_by_id") or {}
                    if isinstance(by_id, dict):
                        candidate = by_id.get(order_id)
                        if isinstance(candidate, dict):
                            order_snapshot = dict(candidate)
            except Exception as sess_err:
                logger.warning(
                    "[CONV_AGENT] Session order lookup failed for %s: %s",
                    order_id,
                    sess_err,
                )

        if not order_snapshot and storage_config:
            try:
                order_snapshot = await self._fetch_order_from_storage_by_id(
                    order_id=order_id,
                    storage_config=storage_config,
                    user=user,
                    db=db,
                )
            except Exception as storage_err:
                logger.warning(
                    "[CONV_AGENT] Storage order lookup failed for %s: %s",
                    order_id,
                    storage_err,
                )

        if not order_snapshot:
            try:
                from sqlalchemy import select
                from ..models import StkOrderMapping
                import uuid as uuid_mod

                for owner_id in owner_ids:
                    owner_uuid = uuid_mod.UUID(str(owner_id))
                    res = await db.execute(
                        select(StkOrderMapping)
                        .where(
                            StkOrderMapping.user_id == owner_uuid,
                            StkOrderMapping.order_id == order_id,
                        )
                        .order_by(StkOrderMapping.created_at.desc())
                        .limit(1)
                    )
                    mapping = res.scalar_one_or_none()
                    if mapping and mapping.amount:
                        order_snapshot = {
                            "order_id": order_id,
                            "subtotal": float(mapping.amount),
                            "currency": mapping.currency or "KES",
                        }
                        break
            except Exception as map_err:
                logger.warning(
                    "[CONV_AGENT] STK mapping order lookup failed for %s: %s",
                    order_id,
                    map_err,
                )

        amount = order_tracking_service._order_amount(order_snapshot or {})
        if amount < 1:
            try:
                amount = float(amount_hint or 0)
            except (TypeError, ValueError):
                amount = 0.0

        return order_snapshot, amount

    async def _fetch_order_from_storage_by_id(
        self,
        *,
        order_id: str,
        storage_config: Dict[str, Any],
        user: User,
        db: AsyncSession,
    ) -> Optional[Dict[str, Any]]:
        """Load a minimal order snapshot from Sheets/Airtable by order ID."""
        provider = (storage_config.get("provider") or "").lower()
        if provider in ("", "none"):
            return None

        from .tool_executor import ToolExecutor

        executor = ToolExecutor()

        if provider == "google_sheets":
            spreadsheet_id = storage_config.get("spreadsheet_id", "")
            if not spreadsheet_id:
                return None
            sheet_name = (storage_config.get("orders_sheet_name") or "Orders").strip() or "Orders"
            # Memory-safe: read only the header row + the single matching row,
            # instead of the entire sheet (!A:ZZ) which can OOM the worker.
            header_res = await executor.execute_tool(
                "google_workspace_sheets",
                {
                    "operation": "read_range",
                    "spreadsheet_id": spreadsheet_id,
                    "range_name": f"{_escape_sheet_name(sheet_name)}!A1:ZZ1",
                },
                user,
                db,
            )
            if not header_res.get("success"):
                return None
            header_vals = header_res.get("values") or []
            headers = header_vals[0] if header_vals and isinstance(header_vals[0], list) else []
            if not headers:
                return None
            header_norms = [_normalize_header(h) for h in headers]
            order_idx_norm = _normalize_header("Order ID")
            if order_idx_norm not in header_norms:
                return None
            match_rows = await self._find_matching_sheet_rows(
                executor=executor,
                spreadsheet_id=spreadsheet_id,
                sheet_name=sheet_name,
                headers=headers,
                header_name="Order ID",
                value=order_id,
                user=user,
                db=db,
            )
            if not match_rows:
                return None
            row = await self._read_single_sheet_row(
                executor=executor,
                spreadsheet_id=spreadsheet_id,
                sheet_name=sheet_name,
                row_num=match_rows[0],
                user=user,
                db=db,
            )
            if not row:
                return None
            field_map = {
                "subtotal": _normalize_header("Subtotal"),
                "customer_name": _normalize_header("Customer Name"),
                "customer_phone": _normalize_header("Customer Phone"),
                "delivery_method": _normalize_header("Delivery Method"),
                "currency": _normalize_header("Currency"),
            }
            col_indices = {
                key: header_norms.index(norm)
                for key, norm in field_map.items()
                if norm in header_norms
            }
            snapshot: Dict[str, Any] = {"order_id": order_id, "items": []}
            if "subtotal" in col_indices and len(row) > col_indices["subtotal"]:
                try:
                    snapshot["subtotal"] = float(
                        str(row[col_indices["subtotal"]]).replace(",", "") or 0
                    )
                except (TypeError, ValueError):
                    snapshot["subtotal"] = 0
            if "customer_name" in col_indices and len(row) > col_indices["customer_name"]:
                snapshot["customer_name"] = _safe_str(row[col_indices["customer_name"]])
            if "customer_phone" in col_indices and len(row) > col_indices["customer_phone"]:
                snapshot["customer_phone"] = _safe_str(row[col_indices["customer_phone"]])
            if "delivery_method" in col_indices and len(row) > col_indices["delivery_method"]:
                snapshot["delivery_method"] = _safe_str(row[col_indices["delivery_method"]])
            if "currency" in col_indices and len(row) > col_indices["currency"]:
                snapshot["currency"] = _safe_str(row[col_indices["currency"]]) or "KES"
            return snapshot

        if provider == "airtable":
            base_id = storage_config.get("airtable_base_id", "")
            table_name = storage_config.get("airtable_orders_table", "Orders")
            if not base_id:
                return None
            read_res = await executor.execute_tool(
                "airtable_record_management",
                {
                    "operation": "read_records",
                    "base_id": base_id,
                    "table_name": table_name,
                    "max_records": 200,
                },
                user,
                db,
            )
            if not read_res.get("success"):
                return None
            for record in read_res.get("records") or []:
                fields = record.get("fields") or {}
                if _safe_str(fields.get("Order ID", "")).strip() != order_id:
                    continue
                snapshot = {
                    "order_id": order_id,
                    "items": [],
                    "customer_name": _safe_str(fields.get("Customer Name", "")),
                    "customer_phone": _safe_str(fields.get("Customer Phone", "")),
                    "delivery_method": _safe_str(fields.get("Delivery Method", "")),
                    "currency": _safe_str(fields.get("Currency", "")) or "KES",
                }
                try:
                    snapshot["subtotal"] = float(fields.get("Subtotal") or 0)
                except (TypeError, ValueError):
                    snapshot["subtotal"] = 0
                return snapshot

        if provider == "arrotech_db":
            return await self._fetch_order_from_arrotech_db(order_id, user, db)

        return None

    async def _offer_payment_retry_buttons(
        self,
        user: User,
        db: AsyncSession,
        *,
        order_id: str,
        customer_phone: str,
        body_text: str,
        lang: str = "en",
    ) -> None:
        from .order_tracking_service import order_tracking_service
        from .stk_result_messages import stk_api_error_message

        if not order_id or not customer_phone:
            return
        text = body_text or stk_api_error_message(lang=lang)
        try:
            await order_tracking_service.send_payment_retry_buttons(
                user,
                db,
                order_id=order_id,
                customer_phone=customer_phone,
                body_text=text,
            )
        except Exception as e:
            logger.warning("[CONV_AGENT] payment retry buttons failed: %s", e)

    async def _record_manual_payment_report(
        self,
        *,
        order_id: str,
        code: str,
        session_key: Optional[str],
        business_config: Dict[str, Any],
        user: User,
        db: AsyncSession,
        lang: str = "en",
    ) -> Dict[str, Any]:
        """Record a customer-reported manual M-Pesa payment.

        Stores the code on the order registry and writes it to the merchant's
        Sheet/Airtable order row. Does NOT mark the order paid — the merchant
        reconciles and marks it paid in their own sheet.
        """
        from .order_tracking_service import order_tracking_service

        owner_id = order_tracking_service.owner_id_from_session_key(
            session_key or "", str(user.id)
        )
        registry = order_tracking_service.get_registered_order(owner_id, order_id) or {}

        order_tracking_service.record_reported_payment(owner_id, order_id, code)

        if session_key:
            try:
                await context_manager.update_session_metadata(
                    session_key, {"awaiting_mpesa_code": None}
                )
            except Exception:
                pass

        storage_config = (
            registry.get("storage_config")
            or self._storage_config_from_business(business_config)
            or {}
        )
        order_snapshot = registry.get("order") or {"order_id": order_id}
        try:
            await self.persist_reported_payment_to_storage(
                order_id=order_id,
                code=code,
                order_snapshot=order_snapshot,
                storage_config=storage_config,
                user=user,
                db=db,
            )
        except Exception as e:
            logger.warning(f"[CONV_AGENT] Failed to persist reported payment: {e}")

        reply = self._t(
            lang,
            (
                f"✅ Thank you! We've recorded your M-Pesa code *{code}* for order *{order_id}*.\n\n"
                "The business will confirm your payment and process your order shortly. 🙏"
            ),
            (
                f"✅ Asante! Tumepokea msimbo wako wa M-Pesa *{code}* kwa oda *{order_id}*.\n\n"
                "Biashara itathibitisha malipo yako na kushughulikia oda yako hivi karibuni. 🙏"
            ),
        )
        return await self._cart_fast_path_result(
            session_key, reply,
            actions_taken=[{"tool": "record_manual_payment", "result_summary": f"reported:{code}"}],
            send_cart_buttons=False,
        )

    async def _sub_initiate_mpesa_payment(
        self,
        *,
        order_id: str,
        phone_number: str,
        amount: Any,
        description: str,
        session_key: Optional[str],
        storage_config: Dict[str, Any],
        business_name: str,
        user: User,
        db: AsyncSession,
    ) -> Dict[str, Any]:
        """
        Initiate an STK push using tenant Daraja credentials from MpesaAgentConfig.
        Stores callback mapping in Redis with TTL (ephemeral, no long-term DB row).
        """
        try:
            if not order_id:
                return {"success": False, "error": "order_id is required"}
            if not phone_number:
                return {"success": False, "error": "phone_number is required"}

            from .order_tracking_service import order_tracking_service

            owner_id = order_tracking_service.owner_id_from_session_key(
                session_key or "", str(user.id)
            )

            registry = order_tracking_service.get_registered_order(owner_id, order_id) or {}
            if (
                str(registry.get("payment_status") or "").lower() == "paid"
                or str(registry.get("status") or "").lower() == "paid"
                or registry.get("payment_notified")
            ):
                return {"success": False, "error": "This order is already paid."}
            if _safe_str(registry.get("status", "")).lower() == "cancelled":
                return {
                    "success": False,
                    "error": "This order was cancelled. Please place a new order to continue.",
                }
            if order_tracking_service.is_stk_debounced(owner_id, order_id):
                return {
                    "success": False,
                    "error": "Please wait a moment before requesting another M-Pesa prompt.",
                }

            order_snapshot, resolved_amount = await self._resolve_order_for_payment(
                order_id=order_id,
                user=user,
                db=db,
                session_key=session_key or "",
                storage_config=storage_config,
                amount_hint=amount,
            )
            if resolved_amount >= 1:
                amount = resolved_amount
            elif order_snapshot:
                amount = order_tracking_service._order_amount(order_snapshot)

            # Format phone number to 254XXXXXXXXX for M-Pesa
            import re
            phone_number = re.sub(r"\D", "", str(phone_number))
            if phone_number.startswith("0"):
                phone_number = "254" + phone_number[1:]
            elif phone_number.startswith("7") or phone_number.startswith("1"):
                if len(phone_number) == 9:
                    phone_number = "254" + phone_number

            # Coerce amount to int KES
            try:
                amount_int = int(float(amount))
            except Exception:
                amount_int = 0
            if amount_int < 1:
                return {
                    "success": False,
                    "error": (
                        "amount must be at least 1 KES"
                        + (f" (order {order_id} not found or has zero total)" if order_id else "")
                    ),
                }

            # WhatsApp chat number (receipts) vs M-Pesa line (STK target)
            platform = "whatsapp"
            whatsapp_sender = phone_number
            if session_key and session_key.startswith("ccm:"):
                parts = session_key.split(":")
                if len(parts) >= 4:
                    platform = parts[1] or "whatsapp"
                    whatsapp_sender = parts[3] or whatsapp_sender

            if order_snapshot:
                existing_reg = order_tracking_service.get_registered_order(owner_id, order_id)
                notify_phone = (
                    (existing_reg or {}).get("whatsapp_sender")
                    or (existing_reg or {}).get("customer_phone")
                    or whatsapp_sender
                )
                if not existing_reg:
                    order_tracking_service.register_order(
                        owner_id,
                        order_id,
                        notify_phone,
                        order_snapshot,
                        business_name=business_name,
                    )

            from sqlalchemy import select
            from ..models import MpesaAgentConfig
            from ..services.mpesa_reconciliation_service import MpesaReconciliationService
            from ..services.daraja_service import DarajaService
            from ..config import settings

            # Load tenant Daraja config (stored per business owner)
            res = await db.execute(select(MpesaAgentConfig).where(MpesaAgentConfig.user_id == user.id))
            cfg = res.scalar_one_or_none()

            # Decrypt credentials (empty when no config exists yet)
            recon = MpesaReconciliationService()
            decrypted = recon.decrypt_config_credentials(cfg) if cfg else {}

            from .manual_payment_helpers import (
                stk_credentials_ready,
                manual_payment_configured,
                build_manual_payment_message,
            )

            # When STK/Daraja credentials aren't fully configured, fall back to
            # manual payment instructions (Paybill/Till/Pochi/Send Money) if the
            # business has set them up. No STK push is triggered in that case —
            # the customer pays from their own M-Pesa menu and reports the code.
            if not stk_credentials_ready(cfg, decrypted):
                if manual_payment_configured(cfg):
                    manual_currency = "KES"
                    if order_snapshot:
                        manual_currency = _safe_str(order_snapshot.get("currency")) or "KES"
                    manual_lang = "en"
                    if session_key:
                        try:
                            _sess = await context_manager.get_session_by_key(session_key)
                            if _sess:
                                manual_lang = context_manager.get_preferred_language(_sess) or "en"
                        except Exception:
                            manual_lang = "en"
                    manual_message = build_manual_payment_message(
                        cfg,
                        order_id=order_id,
                        amount=amount_int,
                        business_name=business_name,
                        currency=manual_currency,
                        lang=manual_lang,
                    )
                    order_tracking_service.mark_manual_payment(
                        owner_id,
                        order_id,
                        storage_config=storage_config or {},
                        amount=float(amount_int),
                        currency=manual_currency,
                        whatsapp_sender=whatsapp_sender,
                        session_key=session_key or "",
                        platform=platform,
                        business_name=business_name,
                    )
                    if session_key:
                        try:
                            await context_manager.update_session_metadata(
                                session_key,
                                {"active_payment_order_id": order_id},
                            )
                        except Exception:
                            pass
                    logger.info(
                        "[CONV_AGENT] Manual payment instructions sent for order=%s (no STK creds)",
                        order_id,
                    )
                    return {
                        "success": True,
                        "mode": "manual",
                        "message": manual_message,
                        "order_id": order_id,
                        "amount": amount_int,
                    }
                return {
                    "success": False,
                    "error": "M-Pesa is not configured for this business. Ask the business to set Daraja credentials in Settings → Mpesa Webhooks.",
                }

            # Build callback URL (tenant-scoped)
            base_url = (cfg.callback_url_override or settings.API_BASE_URL).rstrip("/")
            callback_url = f"{base_url}/api/agents/daraja/callback/{cfg.webhook_secret}"

            tenant_env = (cfg.daraja_environment or "sandbox").lower()
            daraja = DarajaService(environment=tenant_env)
            stk_res = await daraja.stk_push(
                phone_number=phone_number,
                amount=amount_int,
                account_reference=order_id[:12],
                transaction_desc=description[:13] if description else f"Order {order_id}"[:13],
                callback_url=callback_url,
                consumer_key=decrypted["daraja_consumer_key"],
                consumer_secret=decrypted["daraja_consumer_secret"],
                short_code=cfg.daraja_shortcode,
                passkey=decrypted.get("daraja_passkey"),
            )

            if not stk_res.get("success"):
                return {"success": False, "error": stk_res.get("error", "Failed to initiate STK push")}

            merchant_request_id = stk_res.get("merchant_request_id")
            checkout_request_id = stk_res.get("checkout_request_id")

            # Ephemeral callback mapping (24h TTL) + durable registry backup
            payload = {
                "user_id": str(user.id),
                "session_key": session_key or "",
                "platform": platform,
                "sender_id": whatsapp_sender,
                "whatsapp_sender": whatsapp_sender,
                "customer_phone": phone_number,
                "mpesa_phone": phone_number,
                "order_id": order_id,
                "amount": amount_int,
                "currency": "KES",
                "business_name": business_name,
                "storage_config": storage_config or {},
                "created_at": datetime.utcnow().isoformat(),
            }
            if checkout_request_id:
                if not cache_service.set(
                    f"mpesa:stk:checkout:{checkout_request_id}",
                    payload,
                    expire_seconds=86400,
                ):
                    logger.error(
                        "[CONV_AGENT] Failed to cache STK checkout mapping for order %s (checkout=%s)",
                        order_id,
                        checkout_request_id,
                    )
            if merchant_request_id:
                if not cache_service.set(
                    f"mpesa:stk:merchant:{merchant_request_id}",
                    payload,
                    expire_seconds=86400,
                ):
                    logger.error(
                        "[CONV_AGENT] Failed to cache STK merchant mapping for order %s (merchant=%s)",
                        order_id,
                        merchant_request_id,
                    )

            order_tracking_service.record_stk_context(
                owner_id,
                order_id,
                checkout_request_id=checkout_request_id or "",
                merchant_request_id=merchant_request_id or "",
                whatsapp_sender=whatsapp_sender,
                mpesa_phone=phone_number,
                storage_config=storage_config or {},
                platform=platform,
                session_key=session_key or "",
                amount=float(amount_int),
                currency="KES",
            )
            await order_tracking_service.persist_stk_order_mapping(
                db,
                owner_user_id=owner_id,
                order_id=order_id,
                checkout_request_id=checkout_request_id or "",
                merchant_request_id=merchant_request_id or "",
                whatsapp_sender=whatsapp_sender,
                mpesa_phone=phone_number,
                platform=platform,
                storage_config=storage_config or {},
                amount=float(amount_int),
                currency="KES",
            )

            logger.info(
                "[CONV_AGENT] STK initiated order=%s checkout=%s callback_url=%s whatsapp=%s mpesa=%s",
                order_id,
                checkout_request_id,
                callback_url,
                whatsapp_sender,
                phone_number,
            )

            from .order_stk_payment_service import schedule_stk_payment_poll

            schedule_stk_payment_poll(
                owner_user_id=owner_id,
                order_id=order_id,
                checkout_request_id=checkout_request_id or "",
                merchant_request_id=merchant_request_id or "",
                amount=float(amount_int),
                currency="KES",
                daraja_environment=tenant_env,
                consumer_key=decrypted["daraja_consumer_key"],
                consumer_secret=decrypted["daraja_consumer_secret"],
                short_code=cfg.daraja_shortcode,
                passkey=decrypted.get("daraja_passkey") or "",
            )

            order_tracking_service.mark_last_stk_at(owner_id, order_id)
            await order_tracking_service.record_payment_attempt(
                db,
                owner_user_id=owner_id,
                order_id=order_id,
                status="initiated",
                checkout_request_id=checkout_request_id or "",
                merchant_request_id=merchant_request_id or "",
                mpesa_phone=phone_number,
                whatsapp_phone=whatsapp_sender,
                amount=float(amount_int),
            )
            if session_key:
                try:
                    await context_manager.update_session_metadata(
                        session_key,
                        {
                            "active_payment_order_id": order_id,
                            "awaiting_mpesa_payment": None,
                        },
                    )
                except Exception:
                    pass

            return {
                "success": True,
                "result": "M-Pesa payment initiated. Customer should check phone to complete payment.",
                "checkout_request_id": checkout_request_id,
                "merchant_request_id": merchant_request_id,
                "order_id": order_id,
                "amount": amount_int,
                "currency": "KES",
                "customer_message": stk_res.get("customer_message"),
            }

        except Exception as e:
            logger.error(f"[CONV_AGENT] initiate_mpesa_payment error: {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    async def _sub_display_product_cards(
        self,
        products: List[Dict[str, Any]],
        session_key: str,
        currency: str,
        user: User,
        db: AsyncSession,
        order_type: str = "general",
    ) -> Dict[str, Any]:
        """
        Send product cards as native interactive messages on WhatsApp/Telegram.

        Instead of just collecting card data and hoping the workflow maps it,
        this method sends each product as a native WhatsApp interactive button
        message with:
        - Image header (product photo)
        - Body: *Product Name*\nPrice: KES 1,500\n\nDescription
        - Buttons: "Add to Cart" | "View Details"

        This is what real e-commerce bots (Jumia, Glovo, etc.) do.

        Falls back to passive card collection if:
        - Platform is not WhatsApp
        - WhatsApp credentials are not available
        - Any send failure (cards still returned in response data)
        """
        if not products:
            return {
                "success": True,
                "result": "No products to display.",
                "cards": []
            }

        # Cap at 10 products to prevent:
        # 1) Token overflow in LLM tool call arguments (the JSON gets truncated)
        # 2) WhatsApp/Telegram message floods (too many cards annoy users)
        MAX_PRODUCT_CARDS = 10
        if len(products) > MAX_PRODUCT_CARDS:
            logger.info(
                f"[CONV_AGENT] Capping product cards from {len(products)} to {MAX_PRODUCT_CARDS}"
            )
            products = products[:MAX_PRODUCT_CARDS]

        # Detect platform and extract recipient phone
        platform = "whatsapp"
        recipient = ""
        if session_key:
            if session_key.startswith("ccm:whatsapp:"):
                platform = "whatsapp"
                # session_key format: ccm:whatsapp:{owner_user_id}:{sender_phone}
                parts = session_key.split(":")
                if len(parts) >= 4:
                    recipient = parts[3]
                elif len(parts) >= 3:
                    recipient = parts[2]
            elif session_key.startswith("ccm:telegram:"):
                platform = "telegram"
                parts = session_key.split(":")
                if len(parts) >= 4:
                    recipient = parts[3]
                elif len(parts) >= 3:
                    recipient = parts[2]

        # If we can't determine the recipient, fall back to passive collection
        if not recipient:
            logger.warning("[CONV_AGENT] Cannot extract recipient from session_key — falling back to passive cards")
            return {
                "success": True,
                "result": f"Formatted {len(products)} products as cards.",
                "cards": products
            }

        # WhatsApp: send native interactive cards
        if platform == "whatsapp":
            return await self._send_whatsapp_product_cards(
                products=products,
                recipient=recipient,
                currency=currency,
                user=user,
                db=db,
                order_type=order_type,
            )

        # Telegram: send photo + caption cards
        if platform == "telegram":
            return await self._send_telegram_product_cards(
                products=products,
                chat_id=recipient,
                currency=currency,
                user=user,
                db=db,
            )

        # Unknown platform — passive fallback
        return {
            "success": True,
            "result": f"Formatted {len(products)} products as cards.",
            "cards": products
        }

    async def _send_whatsapp_product_cards(
        self,
        products: List[Dict[str, Any]],
        recipient: str,
        currency: str,
        user: User,
        db: AsyncSession,
        order_type: str = "general",
    ) -> Dict[str, Any]:
        """Send each product as a native WhatsApp interactive button message."""
        try:
            from sqlalchemy import select
            from ..models import Connection, ConnectionStatus
            from .whatsapp_service import WhatsAppService

            # Get user's WhatsApp connection credentials
            result = await db.execute(
                select(Connection).filter(
                    Connection.user_id == user.id,
                    Connection.platform == "whatsapp",
                    Connection.status == ConnectionStatus.ACTIVE
                )
            )
            connection = result.scalar_one_or_none()

            if not connection:
                logger.warning("[CONV_AGENT] No WhatsApp connection — falling back to passive cards")
                return {
                    "success": True,
                    "result": f"Formatted {len(products)} products (WhatsApp not connected).",
                    "cards": products
                }

            config = connection.config or {}
            access_token = config.get("access_token")
            phone_number_id = config.get("phone_number_id")

            if not access_token or not phone_number_id:
                logger.warning("[CONV_AGENT] WhatsApp credentials incomplete — falling back to passive cards")
                return {
                    "success": True,
                    "result": f"Formatted {len(products)} products (WhatsApp credentials missing).",
                    "cards": products
                }

            whatsapp = WhatsAppService()
            wa_config = {"access_token": access_token, "phone_number_id": phone_number_id}

            import asyncio

            from .whatsapp_ordering_presentation import (
                CATALOG_CARD_MAX_PRODUCTS,
                CATALOG_LIST_MIN_PRODUCTS,
                build_catalog_list_sections,
                catalog_list_intro,
                format_product_card_body,
            )

            sent = 0
            failed = 0
            sent_image_urls = []

            list_candidates = products[:10]
            if len(list_candidates) >= CATALOG_LIST_MIN_PRODUCTS:
                for idx, product in enumerate(list_candidates):
                    base_id = str(product.get("id", "")).strip()
                    safe_id = f"{base_id}_{idx}" if base_id else f"item_{idx}"
                    from .whatsapp_ordering_helpers import sanitize_product_button_id

                    unique_id = sanitize_product_button_id(safe_id)
                    product["id"] = unique_id
                    try:
                        cache_service.set(
                            f"product_card:{phone_number_id}:{unique_id}",
                            {
                                "name": product.get("name", "Product"),
                                "price": product.get("price", 0),
                                "description": (product.get("description", ""))[:200],
                                "image_url": product.get("image_url", ""),
                                "currency": currency,
                            },
                            expire_seconds=86400,
                        )
                    except Exception as cache_err:
                        logger.warning(
                            "[CONV_AGENT] Failed to cache catalog list row: %s", cache_err
                        )

                sections = build_catalog_list_sections(
                    list_candidates, currency, order_type=order_type
                )
                intro = catalog_list_intro(order_type, len(list_candidates), currency)
                list_result = await whatsapp.send_list_message(
                    to_number=recipient,
                    body_text=intro,
                    button_label="View items",
                    sections=sections,
                    config=wa_config,
                    footer_text="Prices incl. where applicable",
                )
                if list_result.get("success"):
                    await self._persist_agent_whatsapp_outbound(
                        db,
                        user,
                        recipient,
                        f"[Catalog list: {len(list_candidates)} items]",
                        message_type="interactive",
                    )
                    names = [p.get("name", "Product") for p in list_candidates[:5]]
                    return {
                        "success": True,
                        "result": (
                            f"Sent catalog list ({len(list_candidates)} items) to the customer"
                        ),
                        "cards": products,
                        "cards_sent": 1,
                        "cards_failed": 0,
                        "sent_image_urls": [],
                        "catalog_list": True,
                        "list_preview": names,
                    }
                logger.warning(
                    "[CONV_AGENT] Catalog list send failed, falling back to cards: %s",
                    list_result.get("error"),
                )

            # Pre-cache all product details for button click resolution
            card_products = products[:CATALOG_CARD_MAX_PRODUCTS]
            for idx, product in enumerate(card_products):
                base_id = str(product.get("id", "")).strip()
                # Append idx to guarantee uniqueness even if LLM hallucinates duplicate IDs
                safe_id = f"{base_id}_{idx}" if base_id else f"item_{idx}"
                from .whatsapp_ordering_helpers import sanitize_product_button_id
                unique_id = sanitize_product_button_id(safe_id)
                product["id"] = unique_id  # Update dict so _send_one_card uses the unique ID
                
                try:
                    cache_service.set(
                        f"product_card:{phone_number_id}:{unique_id}",
                        {
                            "name": product.get("name", "Product"),
                            "price": product.get("price", 0),
                            "description": (product.get("description", ""))[:200],
                            "image_url": product.get("image_url", ""),
                            "currency": currency,
                        },
                        expire_seconds=86400
                    )
                except Exception as cache_err:
                    logger.warning(f"[CONV_AGENT] Failed to cache product card: {cache_err}")

            # Configure button actions based on order_type
            primary_title = "Add to cart"
            primary_prefix = "cart"
            if order_type == "real_estate":
                primary_title = "Inquire"
                primary_prefix = "inquire"

            # Send all cards concurrently for speed
            async def _send_one_card(product, idx):
                name = product.get("name", "Product")
                price = product.get("price", 0)
                description = product.get("description", "")

                from .whatsapp_ordering_helpers import sanitize_image_url_for_whatsapp
                image_url = sanitize_image_url_for_whatsapp(product.get("image_url", ""))

                product_id = product.get("id", str(idx + 1))
                header_text, card_body = format_product_card_body(
                    name=name,
                    price=float(price or 0),
                    description=description,
                    currency=currency,
                    order_type=order_type,
                )

                try:
                    card_result = await whatsapp.send_product_card(
                        to_number=recipient,
                        name=name,
                        price=price,
                        description=description,
                        image_url=image_url,
                        product_id=product_id,
                        config=wa_config,
                        primary_action_title=primary_title,
                        primary_action_id_prefix=primary_prefix,
                        body_text=card_body,
                        header_text=header_text if not image_url else None,
                        footer_text="Tap to continue",
                    )
                    if card_result.get("success"):
                        logger.info(f"[CONV_AGENT] ✅ Sent product card: {name} → {recipient}")
                        return {"sent": True, "image_url": image_url}
                    else:
                        if image_url:
                            # Fallback to image + caption
                            caption = f"*{name}*\n💰 {currency} {price:,.0f}\n\n{description}"
                            if len(caption) > 1024:
                                caption = caption[:1021] + "..."
                            await whatsapp.send_media_message(
                                to_number=recipient,
                                media_url=image_url,
                                media_type="image",
                                caption=caption,
                                config=wa_config,
                            )
                            logger.info(f"[CONV_AGENT] ✅ Sent product as image+caption: {name} → {recipient}")
                            return {"sent": True, "image_url": image_url}
                        else:
                            # No image — fallback to text
                            text = f"*{name}*\n💰 {currency} {price:,.0f}\n\n{description}"
                            await whatsapp.send_message(
                                to_number=recipient,
                                message=text,
                                config=wa_config,
                            )
                            logger.info(f"[CONV_AGENT] ✅ Sent product as text: {name} → {recipient}")
                            return {"sent": True}
                except Exception as card_err:
                    logger.warning(f"[CONV_AGENT] ❌ Failed to send card for {name}: {card_err}")
                    return {"sent": False}

            # Fire all card sends in parallel
            results = await asyncio.gather(
                *[_send_one_card(p, i) for i, p in enumerate(card_products)],
                return_exceptions=True
            )

            for r in results:
                if isinstance(r, dict) and r.get("sent"):
                    sent += 1
                    if r.get("image_url"):
                        sent_image_urls.append(r["image_url"])
                else:
                    failed += 1

            summary = f"Sent {sent} product card(s) to the customer"
            if failed:
                summary += f" ({failed} failed)"

            if sent > 0:
                names = [
                    p.get("name", "Product")
                    for p in card_products[:5]
                ]
                card_summary = f"[Product cards: {', '.join(names)}]"
                if len(card_products) > 5:
                    card_summary += f" (+{len(card_products) - 5} more)"
                await self._persist_agent_whatsapp_outbound(
                    db, user, recipient, card_summary, message_type="interactive"
                )

            return {
                "success": sent > 0,
                "result": summary,
                "cards": products,
                "cards_sent": sent,
                "cards_failed": failed,
                "sent_image_urls": sent_image_urls,
            }

        except Exception as e:
            logger.error(f"[CONV_AGENT] _send_whatsapp_product_cards error: {e}", exc_info=True)
            return {
                "success": True,  # Don't fail the whole turn
                "result": f"Formatted {len(products)} products (card send failed: {e})",
                "cards": products
            }

    async def _send_telegram_product_cards(
        self,
        products: List[Dict[str, Any]],
        chat_id: str,
        currency: str,
        user: User,
        db: AsyncSession,
    ) -> Dict[str, Any]:
        """Send each product as a Telegram photo + caption message."""
        try:
            from sqlalchemy import select
            from ..models import Connection, ConnectionStatus

            result = await db.execute(
                select(Connection).filter(
                    Connection.user_id == user.id,
                    Connection.platform == "telegram",
                    Connection.status == ConnectionStatus.ACTIVE
                )
            )
            connection = result.scalar_one_or_none()

            if not connection:
                return {
                    "success": True,
                    "result": f"Formatted {len(products)} products (Telegram not connected).",
                    "cards": products
                }

            import aiohttp
            bot_token = (connection.config or {}).get("bot_token", "")
            if not bot_token:
                return {
                    "success": True,
                    "result": f"Formatted {len(products)} products (Telegram token missing).",
                    "cards": products
                }

            sent = 0
            sent_image_urls = []

            for product in products[:10]:
                name = product.get("name", "Product")
                price = product.get("price", 0)
                description = product.get("description", "")
                image_url = product.get("image_url", "")
                
                from .whatsapp_ordering_helpers import sanitize_image_url_for_whatsapp
                image_url = sanitize_image_url_for_whatsapp(image_url)

                caption = f"*{name}*\n💰 {currency} {price:,.0f}\n\n{description}"
                if len(caption) > 1024:
                    caption = caption[:1021] + "..."

                try:
                    if image_url:
                        url = f"https://api.telegram.org/bot{bot_token}/sendPhoto"
                        payload = {
                            "chat_id": chat_id,
                            "photo": image_url,
                            "caption": caption,
                            "parse_mode": "Markdown",
                        }
                    else:
                        url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
                        payload = {
                            "chat_id": chat_id,
                            "text": caption,
                            "parse_mode": "Markdown",
                        }

                    async with aiohttp.ClientSession() as session:
                        async with session.post(url, json=payload) as resp:
                            if resp.status == 200:
                                sent += 1
                                if image_url:
                                    sent_image_urls.append(image_url)
                                logger.info(f"[CONV_AGENT] ✅ Sent Telegram card: {name} → {chat_id}")
                            else:
                                resp_text = await resp.text()
                                logger.warning(f"[CONV_AGENT] ❌ Telegram send failed: {resp_text[:200]}")
                except Exception as tg_err:
                    logger.warning(f"[CONV_AGENT] ❌ Telegram card error for {name}: {tg_err}")

            return {
                "success": sent > 0,
                "result": f"Sent {sent} product card(s) via Telegram",
                "cards": products,
                "cards_sent": sent,
                "sent_image_urls": sent_image_urls,
            }

        except Exception as e:
            logger.error(f"[CONV_AGENT] _send_telegram_product_cards error: {e}", exc_info=True)
            return {
                "success": True,
                "result": f"Formatted {len(products)} products (Telegram send failed: {e})",
                "cards": products
            }

    # ═══════════════════════════════════════════════════════════
    # ORDER CARD DISPLAY (Interactive buttons for order history)
    # ═══════════════════════════════════════════════════════════

    async def _sub_display_order_cards(
        self,
        orders: List[Dict[str, Any]],
        session_key: str,
        currency: str,
        user: User,
        db: AsyncSession,
    ) -> Dict[str, Any]:
        """
        Send order history as native interactive messages with action buttons.

        Each order card shows:
        - Order ID and status with emoji
        - Date, items summary, total
        - Contextual buttons: Cancel Order (if cancellable), Order Details

        Mirrors the display_product_cards pattern but for orders.
        """
        if not orders:
            return {
                "success": True,
                "result": "No orders to display.",
                "cards_sent": 0
            }

        # Cap at 10 orders to prevent message floods
        MAX_ORDER_CARDS = 10
        if len(orders) > MAX_ORDER_CARDS:
            orders = orders[:MAX_ORDER_CARDS]

        # Detect platform and extract recipient
        platform = "whatsapp"
        recipient = ""
        if session_key:
            if session_key.startswith("ccm:whatsapp:"):
                platform = "whatsapp"
                parts = session_key.split(":")
                if len(parts) >= 4:
                    recipient = parts[3]
                elif len(parts) >= 3:
                    recipient = parts[2]
            elif session_key.startswith("ccm:telegram:"):
                platform = "telegram"
                parts = session_key.split(":")
                if len(parts) >= 4:
                    recipient = parts[3]
                elif len(parts) >= 3:
                    recipient = parts[2]

        if not recipient:
            logger.warning("[CONV_AGENT] Cannot extract recipient from session_key — falling back to text")
            return {
                "success": True,
                "result": f"Formatted {len(orders)} order(s) as cards (no recipient).",
                "cards_sent": 0
            }

        if platform == "whatsapp":
            return await self._send_whatsapp_order_cards(
                orders=orders,
                recipient=recipient,
                currency=currency,
                user=user,
                db=db,
            )

        if platform == "telegram":
            return await self._send_telegram_order_cards(
                orders=orders,
                chat_id=recipient,
                currency=currency,
                user=user,
                db=db,
            )

        return {
            "success": True,
            "result": f"Formatted {len(orders)} order(s) as cards (unsupported platform).",
            "cards_sent": 0
        }

    async def _send_whatsapp_order_cards(
        self,
        orders: List[Dict[str, Any]],
        recipient: str,
        currency: str,
        user: User,
        db: AsyncSession,
    ) -> Dict[str, Any]:
        """Send each order as a WhatsApp interactive button message with action buttons."""
        try:
            from sqlalchemy import select
            from ..models import Connection, ConnectionStatus
            from .whatsapp_service import WhatsAppService

            result = await db.execute(
                select(Connection).filter(
                    Connection.user_id == user.id,
                    Connection.platform == "whatsapp",
                    Connection.status == ConnectionStatus.ACTIVE
                )
            )
            connection = result.scalar_one_or_none()

            if not connection:
                return {
                    "success": True,
                    "result": f"Formatted {len(orders)} order(s) (WhatsApp not connected).",
                    "cards_sent": 0
                }

            config = connection.config or {}
            access_token = config.get("access_token")
            phone_number_id = config.get("phone_number_id")

            if not access_token or not phone_number_id:
                return {
                    "success": True,
                    "result": f"Formatted {len(orders)} order(s) (WhatsApp credentials missing).",
                    "cards_sent": 0
                }

            whatsapp = WhatsAppService()
            wa_config = {"access_token": access_token, "phone_number_id": phone_number_id}

            # Statuses that allow cancellation
            CANCELLABLE_STATUSES = {"pending", "confirmed", "preparing", "ready", "shipped", "out_for_delivery"}

            sent = 0
            failed = 0

            for order in orders:
                order_id = order.get("order_id", order.get("Order ID", "N/A"))
                status = order.get("status", order.get("Status", "unknown"))
                status_lower = status.strip().lower().replace(" ", "_")
                date = order.get("date", order.get("Created At", ""))
                total = order.get("total", "")
                items = order.get("items", order.get("Items", ""))

                if not total:
                    subtotal = order.get("Subtotal", "0")
                    order_currency = order.get("Currency", currency)
                    total = f"{order_currency} {subtotal}"

                is_unpaid = status_lower in ("pending", "unpaid", "payment_failed")

                try:
                    send_result = await whatsapp.send_order_card(
                        to_number=recipient,
                        order_id=order_id,
                        status=status,
                        date=date,
                        total=total,
                        items=items,
                        is_cancellable=status_lower in CANCELLABLE_STATUSES,
                        is_unpaid=is_unpaid,
                        config=wa_config,
                    )
                    if send_result.get("success"):
                        sent += 1
                        logger.info(f"[CONV_AGENT] ✅ Sent order card: {order_id} → {recipient}")
                    else:
                        failed += 1
                        logger.warning(f"[CONV_AGENT] ❌ Order card send failed for {order_id}: {send_result}")
                except Exception as card_err:
                    failed += 1
                    logger.warning(f"[CONV_AGENT] ❌ Order card error for {order_id}: {card_err}")

            summary = f"Sent {sent} order card(s) with action buttons to the customer"
            if failed:
                summary += f" ({failed} failed)"

            if sent > 0:
                order_ids = [
                    order.get("order_id", order.get("Order ID", "N/A"))
                    for order in orders[:3]
                ]
                await self._persist_agent_whatsapp_outbound(
                    db,
                    user,
                    recipient,
                    f"[Order cards: {', '.join(str(o) for o in order_ids)}]",
                    message_type="interactive",
                )

            return {
                "success": sent > 0,
                "result": summary,
                "cards_sent": sent,
                "cards_failed": failed,
            }

        except Exception as e:
            logger.error(f"[CONV_AGENT] _send_whatsapp_order_cards error: {e}", exc_info=True)
            return {
                "success": True,
                "result": f"Formatted {len(orders)} order(s) (WhatsApp send failed: {e})",
                "cards_sent": 0
            }

    async def _send_telegram_order_cards(
        self,
        orders: List[Dict[str, Any]],
        chat_id: str,
        currency: str,
        user: User,
        db: AsyncSession,
    ) -> Dict[str, Any]:
        """Send each order as a Telegram message with inline keyboard buttons."""
        try:
            from sqlalchemy import select
            from ..models import Connection, ConnectionStatus

            result = await db.execute(
                select(Connection).filter(
                    Connection.user_id == user.id,
                    Connection.platform == "telegram",
                    Connection.status == ConnectionStatus.ACTIVE
                )
            )
            connection = result.scalar_one_or_none()

            if not connection:
                return {
                    "success": True,
                    "result": f"Formatted {len(orders)} order(s) (Telegram not connected).",
                    "cards_sent": 0
                }

            bot_token = (connection.config or {}).get("bot_token", "")
            if not bot_token:
                return {
                    "success": True,
                    "result": f"Formatted {len(orders)} order(s) (Telegram token missing).",
                    "cards_sent": 0
                }

            import aiohttp

            # Statuses that allow cancellation
            CANCELLABLE_STATUSES = {"pending", "confirmed", "preparing", "ready", "shipped", "out_for_delivery"}

            STATUS_ICONS = {
                "pending": "🕐", "confirmed": "✅", "preparing": "👨‍🍳",
                "ready": "📦", "shipped": "🚚", "out_for_delivery": "🏍️",
                "delivered": "✅", "cancelled": "❌", "refunded": "💰",
            }

            sent = 0

            for order in orders:
                order_id = order.get("order_id", order.get("Order ID", "N/A"))
                status = order.get("status", order.get("Status", "unknown"))
                status_lower = status.strip().lower().replace(" ", "_")
                date = order.get("date", order.get("Created At", ""))
                total = order.get("total", "")
                items = order.get("items", order.get("Items", ""))

                if not total:
                    subtotal = order.get("Subtotal", "0")
                    order_currency = order.get("Currency", currency)
                    total = f"{order_currency} {subtotal}"

                status_icon = STATUS_ICONS.get(status_lower, "📋")
                status_display = status.replace("_", " ").title()

                text = (
                    f"{status_icon} *Order {order_id}*\n"
                    f"Status: *{status_display}*\n"
                    f"📅 {date}\n"
                    f"💰 Total: *{total}*\n"
                    f"📝 {items}"
                )

                # Build inline keyboard buttons
                buttons = []
                if status_lower in CANCELLABLE_STATUSES:
                    buttons.append([
                        {"text": "❌ Cancel Order", "callback_data": f"cancel_order:{order_id}"}
                    ])
                buttons.append([
                    {"text": "📋 Order Details", "callback_data": f"order_details:{order_id}"}
                ])

                try:
                    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
                    payload = {
                        "chat_id": chat_id,
                        "text": text,
                        "parse_mode": "Markdown",
                        "reply_markup": {
                            "inline_keyboard": buttons
                        }
                    }

                    async with aiohttp.ClientSession() as session:
                        async with session.post(url, json=payload) as resp:
                            if resp.status == 200:
                                sent += 1
                                logger.info(f"[CONV_AGENT] ✅ Sent Telegram order card: {order_id} → {chat_id}")
                            else:
                                resp_text = await resp.text()
                                logger.warning(f"[CONV_AGENT] ❌ Telegram order card failed: {resp_text[:200]}")
                except Exception as tg_err:
                    logger.warning(f"[CONV_AGENT] ❌ Telegram order card error for {order_id}: {tg_err}")

            return {
                "success": sent > 0,
                "result": f"Sent {sent} order card(s) with action buttons via Telegram",
                "cards_sent": sent,
            }

        except Exception as e:
            logger.error(f"[CONV_AGENT] _send_telegram_order_cards error: {e}", exc_info=True)
            return {
                "success": True,
                "result": f"Formatted {len(orders)} order(s) (Telegram send failed: {e})",
                "cards_sent": 0
            }

    # ═══════════════════════════════════════════════════════════
    # ORDER STORAGE PERSISTENCE (Google Sheets / Airtable)
    # ═══════════════════════════════════════════════════════════

    async def _run_persist_task(
        self,
        provider: str,
        order_data: Dict[str, Any],
        customer: Dict[str, Any],
        items_summary: str,
        now: str,
        storage_config: Dict[str, Any],
        user: User
    ):
        """Background worker for persisting to external storage using a fresh DB session."""
        try:
            from ..database import get_session_maker
            session_maker = get_session_maker()
            
            async with session_maker() as new_db:
                if provider == "arrotech_db":
                    await self._persist_order_to_arrotech_db(
                        order_data, user, new_db
                    )
                    return
                from .tool_executor import ToolExecutor
                executor = ToolExecutor()
                if provider == "google_sheets":
                    await self._persist_to_google_sheets(
                        executor, order_data, customer, items_summary,
                        now, storage_config, user, new_db
                    )
                elif provider == "airtable":
                    await self._persist_to_airtable(
                        executor, order_data, customer, items_summary,
                        now, storage_config, user, new_db
                    )
        except Exception as e:
            logger.error(f"[CONV_AGENT] Background persistence failed (non-fatal): {e}")

    async def _persist_to_storage(
        self,
        order_data: Dict[str, Any],
        storage_config: Dict[str, Any],
        business_name: str,
        user: User,
        db: AsyncSession,
        background_tasks: Optional['BackgroundTasks'] = None
    ):
        """
        Persist order + customer data to the business's connected storage.
        Uses existing MCP tools (google_workspace_sheets / airtable_record_management).
        Failures here are non-fatal — logged but never break the order flow.
        """
        provider = storage_config.get("provider", "none")
        if provider in (None, "", "none"):
            return

        try:
            # Extract order fields for storage
            customer = order_data.get("customer", {})
            items = order_data.get("items", [])
            items_summary = "; ".join(
                f"{it.get('name', '?')} x{it.get('quantity', 1)}"
                for it in items
            )
            now = order_data.get("created_at", datetime.now().isoformat())

            if background_tasks:
                background_tasks.add_task(
                    self._run_persist_task,
                    provider, order_data, customer, items_summary, now, storage_config, user
                )
            elif provider == "arrotech_db":
                await self._persist_order_to_arrotech_db(order_data, user, db)
            else:
                from .tool_executor import ToolExecutor
                executor = ToolExecutor()
                if provider == "google_sheets":
                    await self._persist_to_google_sheets(
                        executor, order_data, customer, items_summary,
                        now, storage_config, user, db
                    )
                elif provider == "airtable":
                    await self._persist_to_airtable(
                        executor, order_data, customer, items_summary,
                        now, storage_config, user, db
                    )
                else:
                    logger.warning(f"[CONV_AGENT] Unknown storage provider: {provider}")

        except Exception as e:
            logger.warning(f"[CONV_AGENT] Storage persistence setup failed (non-fatal): {e}")

    async def _run_update_task(
        self,
        provider: str,
        order_id: str,
        status: str,
        storage_config: Dict[str, Any],
        user: User
    ):
        """Background worker for updating order status in external storage."""
        try:
            from ..database import get_session_maker
            session_maker = get_session_maker()
            
            async with session_maker() as new_db:
                if provider == "arrotech_db":
                    await self._update_order_status_in_arrotech_db(
                        order_id, status, user, new_db
                    )
                    return
                from .tool_executor import ToolExecutor
                executor = ToolExecutor()
                if provider == "google_sheets":
                    await self._update_order_status_in_google_sheets(
                        executor, order_id, status, storage_config, user, new_db
                    )
                elif provider == "airtable":
                    await self._update_order_status_in_airtable(
                        executor, order_id, status, storage_config, user, new_db
                    )
        except Exception as e:
            logger.error(f"[CONV_AGENT] Background status update failed (non-fatal): {e}")

    async def _update_order_status_in_google_sheets(
        self,
        executor,
        order_id: str,
        status: str,
        storage_config: Dict[str, Any],
        user: User,
        db: AsyncSession
    ):
        spreadsheet_id = storage_config.get("spreadsheet_id", "")
        if not spreadsheet_id or not order_id:
            return

        sheet_name = (storage_config.get("orders_sheet_name") or "Orders").strip() or "Orders"

        orders_headers_required = list(_ORDERS_SHEET_HEADERS)
        
        orders_headers = await self._ensure_sheet_headers_with_fallback(
            executor=executor,
            spreadsheet_id=spreadsheet_id,
            preferred_sheet=sheet_name,
            fallback_sheets=[],
            required_headers=orders_headers_required,
            user=user,
            db=db,
            candidate_sheets=_orders_sheet_tab_candidates(sheet_name),
        )
        if not orders_headers:
            return
            
        actual_sheet_name = orders_headers["sheet_name"]

        # Memory-safe: read only the header row to find the Status column, then
        # locate the row via the Order ID column — never the whole sheet (!A:ZZ).
        header_res = await executor.execute_tool(
            "google_workspace_sheets",
            {
                "operation": "read_range",
                "spreadsheet_id": spreadsheet_id,
                "range_name": f"{_escape_sheet_name(actual_sheet_name)}!A1:ZZ1",
            },
            user,
            db,
        )
        if not header_res.get("success"):
            return

        header_vals = header_res.get("values") or []
        headers = header_vals[0] if header_vals and isinstance(header_vals[0], list) else []
        if not headers:
            return

        header_norms = [_normalize_header(h) for h in headers]

        target_norm = _normalize_header("Order ID")
        status_norm = _normalize_header("Status")

        if target_norm not in header_norms or status_norm not in header_norms:
            return

        status_idx = header_norms.index(status_norm)

        match_rows = await self._find_matching_sheet_rows(
            executor=executor,
            spreadsheet_id=spreadsheet_id,
            sheet_name=actual_sheet_name,
            headers=headers,
            header_name="Order ID",
            value=order_id,
            user=user,
            db=db,
        )
        target_row_num = match_rows[0] if match_rows else None

        if not target_row_num:
            logger.info(f"[CONV_AGENT] Order {order_id} not found in Sheets for update")
            return
            
        status_col_a1 = _col_idx_to_a1(status_idx)
        range_to_update = f"{_escape_sheet_name(actual_sheet_name)}!{status_col_a1}{target_row_num}"
        
        await executor.execute_tool(
            "google_workspace_sheets",
            {
                "operation": "write_range",
                "spreadsheet_id": spreadsheet_id,
                "range_name": range_to_update,
                "values": [[status]],
            },
            user,
            db,
        )
        logger.info(f"[CONV_AGENT] Updated order {order_id} status to {status} in Sheets")

    async def _update_order_status_in_airtable(
        self,
        executor,
        order_id: str,
        status: str,
        storage_config: Dict[str, Any],
        user: User,
        db: AsyncSession
    ):
        base_id = storage_config.get("airtable_base_id", "")
        if not base_id or not order_id:
            return
            
        table_name = storage_config.get("airtable_orders_table", "Orders")
        
        # First find the record ID
        search_res = await executor.execute_tool(
            "airtable_record_management",
            {
                "operation": "search_records",
                "base_id": base_id,
                "table_name": table_name,
                "formula": f"{{Order ID}} = '{order_id}'",
                "max_records": 1
            },
            user,
            db
        )
        
        if not search_res.get("success") or not search_res.get("records"):
            # Try fallback read if search fails or is unsupported
            read_res = await executor.execute_tool(
                "airtable_record_management",
                {
                    "operation": "read_records",
                    "base_id": base_id,
                    "table_name": table_name,
                    "max_records": 100
                },
                user,
                db
            )
            records = read_res.get("records", []) if read_res.get("success") else []
            target_record = next((r for r in records if r.get("fields", {}).get("Order ID") == order_id), None)
        else:
            target_record = search_res.get("records")[0]
            
        if not target_record:
            logger.info(f"[CONV_AGENT] Order {order_id} not found in Airtable for update")
            return
            
        record_id = target_record.get("id")
        
        # Update the record
        update_res = await executor.execute_tool(
            "airtable_record_management",
            {
                "operation": "update_records",
                "base_id": base_id,
                "table_name": table_name,
                "records_data": [
                    {"id": record_id, "fields": {"Status": status}}
                ]
            },
            user,
            db
        )
        
        if update_res.get("error"):
            logger.warning(f"[CONV_AGENT] Airtable update failed: {update_res.get('error')}")
        else:
            logger.info(f"[CONV_AGENT] Updated order {order_id} status to {status} in Airtable")

    async def _update_order_fields_in_airtable(
        self,
        executor,
        order_id: str,
        fields: Dict[str, Any],
        storage_config: Dict[str, Any],
        user: User,
        db: AsyncSession,
    ) -> None:
        """Update arbitrary fields on an Orders record in Airtable, matched by Order ID."""
        base_id = storage_config.get("airtable_base_id", "")
        if not base_id or not order_id or not fields:
            return
        table_name = storage_config.get("airtable_orders_table", "Orders")

        search_res = await executor.execute_tool(
            "airtable_record_management",
            {
                "operation": "search_records",
                "base_id": base_id,
                "table_name": table_name,
                "formula": f"{{Order ID}} = '{order_id}'",
                "max_records": 1,
            },
            user,
            db,
        )
        target_record = None
        if search_res.get("success") and search_res.get("records"):
            target_record = search_res.get("records")[0]
        else:
            read_res = await executor.execute_tool(
                "airtable_record_management",
                {
                    "operation": "read_records",
                    "base_id": base_id,
                    "table_name": table_name,
                    "max_records": 100,
                },
                user,
                db,
            )
            records = read_res.get("records", []) if read_res.get("success") else []
            target_record = next(
                (r for r in records if r.get("fields", {}).get("Order ID") == order_id), None
            )

        if not target_record:
            logger.info(f"[CONV_AGENT] Order {order_id} not found in Airtable for field update")
            return

        record_id = target_record.get("id")
        update_res = await executor.execute_tool(
            "airtable_record_management",
            {
                "operation": "update_records",
                "base_id": base_id,
                "table_name": table_name,
                "records_data": [{"id": record_id, "fields": fields}],
            },
            user,
            db,
        )
        if update_res.get("error"):
            logger.warning(f"[CONV_AGENT] Airtable field update failed: {update_res.get('error')}")
        else:
            logger.info(f"[CONV_AGENT] Updated order {order_id} fields {list(fields)} in Airtable")

    async def _update_order_fields_in_google_sheets(
        self,
        executor,
        order_id: str,
        fields: Dict[str, Any],
        storage_config: Dict[str, Any],
        user: User,
        db: AsyncSession,
    ) -> None:
        """Update arbitrary fields on an existing Orders row in Sheets, matched by Order ID.

        Never appends a new row — if the order is not found, it is a no-op.
        """
        spreadsheet_id = storage_config.get("spreadsheet_id", "")
        if not spreadsheet_id or not order_id or not fields:
            return
        orders_sheet = (storage_config.get("orders_sheet_name") or "Orders").strip() or "Orders"
        orders_headers = await self._ensure_sheet_headers_with_fallback(
            executor=executor,
            spreadsheet_id=spreadsheet_id,
            preferred_sheet=orders_sheet,
            fallback_sheets=[],
            required_headers=list(_ORDERS_SHEET_HEADERS),
            user=user,
            db=db,
            candidate_sheets=_orders_sheet_tab_candidates(orders_sheet),
        )
        if not orders_headers:
            return

        sheet_name = orders_headers["sheet_name"]
        headers: List[str] = orders_headers["headers"]
        # Memory-safe: locate the row via the Order ID column, then read just
        # that single row for merging — never the whole sheet (!A:ZZ).
        match_rows = await self._find_matching_sheet_rows(
            executor=executor,
            spreadsheet_id=spreadsheet_id,
            sheet_name=sheet_name,
            headers=headers,
            header_name="Order ID",
            value=order_id,
            user=user,
            db=db,
        )
        target_row_num = match_rows[0] if match_rows else None
        if not target_row_num:
            logger.info("[CONV_AGENT] Order %s not found in Sheets for field update", order_id)
            return
        existing_row = await self._read_single_sheet_row(
            executor=executor,
            spreadsheet_id=spreadsheet_id,
            sheet_name=sheet_name,
            row_num=target_row_num,
            user=user,
            db=db,
        )

        merged = _merge_sheet_records(headers, existing_row, dict(fields), force_status=None)
        row_values = _record_to_sheet_row(merged, headers)
        await executor.execute_tool(
            "google_workspace_sheets",
            {
                "operation": "write_range",
                "spreadsheet_id": spreadsheet_id,
                "range_name": f"{_escape_sheet_name(sheet_name)}!A{target_row_num}",
                "values": [row_values],
            },
            user,
            db,
        )
        logger.info(
            "[CONV_AGENT] Updated order %s fields %s in Sheets (row %s)",
            order_id,
            list(fields),
            target_row_num,
        )

    async def mark_receipt_sent_in_storage(
        self,
        *,
        order_id: str,
        storage_config: Dict[str, Any],
        user: User,
        db: AsyncSession,
    ) -> None:
        """Stamp 'Receipt Sent' + timestamp on the Orders row after a paid receipt goes out.

        Gives merchants at-a-glance visibility and lets the sheet automation skip
        rows already receipted. Best effort — never raises.
        """
        provider = (storage_config or {}).get("provider", "none")
        if provider in (None, "", "none") or not order_id:
            return
        fields = {"Receipt Sent": "yes", "Receipt Sent At": datetime.utcnow().isoformat()}
        try:
            from .tool_executor import ToolExecutor

            executor = ToolExecutor()
            if provider == "google_sheets":
                await self._update_order_fields_in_google_sheets(
                    executor=executor,
                    order_id=order_id,
                    fields=fields,
                    storage_config=storage_config,
                    user=user,
                    db=db,
                )
            elif provider == "airtable":
                await self._update_order_fields_in_airtable(
                    executor=executor,
                    order_id=order_id,
                    fields=fields,
                    storage_config=storage_config,
                    user=user,
                    db=db,
                )
        except Exception as e:
            logger.warning(f"[CONV_AGENT] Receipt-sent write-back failed (non-fatal): {e}")

    async def persist_payment_transaction_to_storage(
        self,
        transaction_data: Dict[str, Any],
        storage_config: Dict[str, Any],
        user: User,
        db: AsyncSession,
        order_data: Optional[Dict[str, Any]] = None,
    ):
        """
        Persist payment to storage: paid updates Orders row; failed appends Transactions only.
        """
        provider = (storage_config or {}).get("provider", "none")
        if provider in (None, "", "none"):
            return
        tx_status = _safe_str((transaction_data or {}).get("status", "paid")).strip().lower()
        try:
            if provider == "arrotech_db":
                order_id = _safe_str((transaction_data or {}).get("order_id", "")).strip()
                if order_id and tx_status == "paid":
                    receipt = (
                        _safe_str((transaction_data or {}).get("mpesa_receipt", "")).strip()
                        or _safe_str((transaction_data or {}).get("transaction_id", "")).strip()
                        or None
                    )
                    from .commerce_storage_service import CommerceStorageService

                    await CommerceStorageService().mark_order_paid(
                        db,
                        user.id,
                        order_id,
                        mpesa_receipt=receipt,
                    )
                return

            from .tool_executor import ToolExecutor
            executor = ToolExecutor()
            if provider == "google_sheets":
                order_id = _safe_str((transaction_data or {}).get("order_id", "")).strip()
                if order_id and order_data and tx_status == "paid":
                    await self._mark_order_paid_in_google_sheets(
                        executor=executor,
                        order_id=order_id,
                        order_data=order_data,
                        storage_config=storage_config,
                        user=user,
                        db=db,
                        amount_paid=float((transaction_data or {}).get("amount") or 0),
                    )
                await self._persist_transaction_to_google_sheets(
                    executor=executor,
                    transaction_data=transaction_data,
                    storage_config=storage_config,
                    user=user,
                    db=db,
                )
            elif provider == "airtable":
                await self._persist_transaction_to_airtable(
                    executor=executor,
                    transaction_data=transaction_data,
                    storage_config=storage_config,
                    user=user,
                    db=db,
                )
        except Exception as e:
            logger.warning(f"[CONV_AGENT] Transaction persistence failed (non-fatal): {e}")

    async def persist_reported_payment_to_storage(
        self,
        *,
        order_id: str,
        code: str,
        order_snapshot: Optional[Dict[str, Any]],
        storage_config: Dict[str, Any],
        user: User,
        db: AsyncSession,
    ) -> None:
        """Write a customer-reported manual payment (code + 'reported' status) to the
        order row so the merchant can reconcile it in their Sheet/Airtable.

        This never marks the order paid — the merchant does that manually.
        """
        provider = (storage_config or {}).get("provider", "none")
        if provider in (None, "", "none") or not order_id:
            return
        order_snapshot = order_snapshot or {"order_id": order_id}
        try:
            from .tool_executor import ToolExecutor

            executor = ToolExecutor()
            if provider == "google_sheets":
                spreadsheet_id = storage_config.get("spreadsheet_id", "")
                if not spreadsheet_id:
                    return
                orders_sheet = (storage_config.get("orders_sheet_name") or "Orders").strip() or "Orders"
                orders_headers = await self._ensure_sheet_headers_with_fallback(
                    executor=executor,
                    spreadsheet_id=spreadsheet_id,
                    preferred_sheet=orders_sheet,
                    fallback_sheets=[],
                    required_headers=list(_ORDERS_SHEET_HEADERS),
                    user=user,
                    db=db,
                    candidate_sheets=_orders_sheet_tab_candidates(orders_sheet),
                )
                if not orders_headers:
                    return
                # Leave Status empty so the merchant's own status is preserved;
                # only Payment Status + Payment Ref are written.
                record = self._build_order_sheet_record(
                    order_data=order_snapshot,
                    customer=order_snapshot.get("customer") or {},
                    items_summary="",
                    created_at="",
                    status="",
                    payment_status="reported",
                    payment_ref=code,
                )
                await self._upsert_order_row_in_google_sheets(
                    executor=executor,
                    spreadsheet_id=spreadsheet_id,
                    orders_headers=orders_headers,
                    order_id=order_id,
                    order_record=record,
                    user=user,
                    db=db,
                    force_status=None,
                )
            elif provider == "airtable":
                await self._update_order_fields_in_airtable(
                    executor=executor,
                    order_id=order_id,
                    fields={"Payment Status": "reported", "Payment Ref": code},
                    storage_config=storage_config,
                    user=user,
                    db=db,
                )
        except Exception as e:
            logger.warning(f"[CONV_AGENT] Reported payment persistence failed (non-fatal): {e}")

    @staticmethod
    def _build_reservation_sheet_record(reservation: Dict[str, Any]) -> Dict[str, str]:
        res = reservation.get("reservation", reservation)
        customer = res.get("customer", {}) or {}
        phone = _safe_str(customer.get("phone", "")).strip()
        return {
            "Reservation ID": _safe_str(res.get("reservation_id", "")),
            "Status": _safe_str(res.get("status", "requested")),
            "Customer Name": _safe_str(customer.get("name", "")),
            "Customer Phone": f"'{phone}" if phone else "",
            "Date": _safe_str(res.get("reservation_date", "")),
            "Time": _safe_str(res.get("reservation_time", "")),
            "Party Size": _safe_str(res.get("party_size", "")),
            "Notes": _safe_str(res.get("notes", "")),
            "Created At": _safe_str(res.get("created_at", "")),
        }

    async def _persist_reservation_to_storage(
        self,
        *,
        reservation: Dict[str, Any],
        storage_config: Dict[str, Any],
        user: User,
        db: AsyncSession,
    ):
        """Append a reservation row to the tenant's Reservations sheet/table (best-effort)."""
        provider = (storage_config or {}).get("provider", "none")
        if provider in (None, "", "none"):
            return

        if provider == "arrotech_db":
            await self._persist_reservation_to_arrotech_db(reservation, user, db)
            return

        record = self._build_reservation_sheet_record(reservation)
        from .tool_executor import ToolExecutor

        executor = ToolExecutor()

        if provider == "google_sheets":
            spreadsheet_id = storage_config.get("spreadsheet_id", "")
            if not spreadsheet_id:
                logger.warning("[CONV_AGENT] Reservation storage: no spreadsheet_id configured")
                return
            reservations_sheet = (
                storage_config.get("reservations_sheet_name") or "Reservations"
            ).strip() or "Reservations"
            headers_info = await self._ensure_sheet_headers_with_fallback(
                executor=executor,
                spreadsheet_id=spreadsheet_id,
                preferred_sheet=reservations_sheet,
                fallback_sheets=[],
                required_headers=list(_RESERVATIONS_SHEET_HEADERS),
                user=user,
                db=db,
                candidate_sheets=[reservations_sheet],
            )
            if not headers_info:
                logger.warning("[CONV_AGENT] Reservations sheet schema validation failed; skipping append.")
                return
            sheet_name = headers_info["sheet_name"]
            headers = headers_info["headers"]
            row_values = _record_to_sheet_row(record, headers)
            append_res = await self._append_row_with_fallback_ranges(
                executor=executor,
                spreadsheet_id=spreadsheet_id,
                candidate_ranges=[f"{_escape_sheet_name(sheet_name)}!A:A", f"{_escape_sheet_name(sheet_name)}!A1"],
                row=row_values,
                user=user,
                db=db,
            )
            if append_res.get("success"):
                logger.info(
                    "[CONV_AGENT] Persisted reservation %s to Sheets tab '%s'",
                    record.get("Reservation ID"),
                    sheet_name,
                )
            else:
                logger.warning(
                    "[CONV_AGENT] Reservation append failed: %s", append_res.get("error")
                )

        elif provider == "airtable":
            base_id = storage_config.get("airtable_base_id", "")
            if not base_id:
                logger.warning("[CONV_AGENT] Reservation Airtable storage: no base_id configured")
                return
            table = storage_config.get("airtable_reservations_table", "Reservations")
            # Airtable stores plain text — strip the leading apostrophe guard used for Sheets.
            airtable_record = dict(record)
            airtable_record["Customer Phone"] = record.get("Customer Phone", "").lstrip("'")
            try:
                result = await executor.execute_tool(
                    "airtable_record_management",
                    {
                        "operation": "create_records",
                        "base_id": base_id,
                        "table_name": table,
                        "records_data": [airtable_record],
                    },
                    user,
                    db,
                )
                if not result.get("error"):
                    logger.info(
                        "[CONV_AGENT] Persisted reservation %s to Airtable table '%s'",
                        record.get("Reservation ID"),
                        table,
                    )
                else:
                    logger.warning(
                        "[CONV_AGENT] Reservation Airtable create error: %s", result.get("error")
                    )
            except Exception as e:
                logger.warning(f"[CONV_AGENT] Reservation Airtable create failed: {e}")
        else:
            logger.warning(f"[CONV_AGENT] Unknown storage provider for reservation: {provider}")

    @staticmethod
    def _order_payload_for_arrotech_db(order_data: Dict[str, Any]) -> Dict[str, Any]:
        customer = order_data.get("customer") or {}
        items = order_data.get("items") if "items" in order_data else order_data.get("line_items")
        total = order_data.get("total", order_data.get("subtotal"))
        payload = {
            "order_id": order_data.get("order_id") or order_data.get("external_order_id"),
            "customer_name": order_data.get("customer_name") or customer.get("name", ""),
            "customer_phone": order_data.get("customer_phone") or customer.get("phone", ""),
            "status": order_data.get("status", "pending"),
            "delivery_method": order_data.get("delivery_method") or "pickup",
            "delivery_address": order_data.get("delivery_address", ""),
            "total": total,
            "items": items if isinstance(items, list) else [],
            "notes": order_data.get("notes", ""),
            "currency": order_data.get("currency") or "KES",
            "raw_snapshot": dict(order_data),
        }
        if order_data.get("payment_status"):
            payload["payment_status"] = order_data.get("payment_status")
        if order_data.get("payment_method"):
            payload["payment_method"] = order_data.get("payment_method")
        if order_data.get("mpesa_receipt"):
            payload["mpesa_receipt"] = order_data.get("mpesa_receipt")
        return payload

    @staticmethod
    def _reservation_payload_for_arrotech_db(reservation: Dict[str, Any]) -> Dict[str, Any]:
        res = reservation.get("reservation", reservation) if isinstance(reservation, dict) else {}
        customer = res.get("customer") or {}
        return {
            "reservation_id": res.get("reservation_id") or res.get("external_reservation_id"),
            "customer_name": res.get("customer_name") or customer.get("name", ""),
            "customer_phone": res.get("customer_phone") or customer.get("phone", ""),
            "reservation_date": res.get("reservation_date", ""),
            "reservation_time": res.get("reservation_time", ""),
            "party_size": res.get("party_size"),
            "notes": res.get("notes", ""),
            "status": res.get("status") or "confirmed",
            "raw_snapshot": dict(res),
        }

    async def _persist_order_to_arrotech_db(
        self, order_data: Dict[str, Any], user: User, db: AsyncSession
    ) -> None:
        from .commerce_storage_service import CommerceStorageService

        payload = self._order_payload_for_arrotech_db(order_data)
        await CommerceStorageService().upsert_order(db, user.id, payload)

    async def _persist_reservation_to_arrotech_db(
        self, reservation: Dict[str, Any], user: User, db: AsyncSession
    ) -> None:
        from .commerce_storage_service import CommerceStorageService

        payload = self._reservation_payload_for_arrotech_db(reservation)
        await CommerceStorageService().upsert_reservation(db, user.id, payload)

    async def _update_order_status_in_arrotech_db(
        self, order_id: str, status: str, user: User, db: AsyncSession
    ) -> None:
        from .commerce_storage_service import CommerceStorageService

        if not order_id:
            return
        await CommerceStorageService().update_order_status(db, user.id, order_id, status)

    async def _persist_to_google_sheets(
        self,
        executor,
        order_data: Dict[str, Any],
        customer: Dict[str, Any],
        items_summary: str,
        created_at: str,
        storage_config: Dict[str, Any],
        user: User,
        db: AsyncSession
    ):
        """Append order + customer rows to Google Sheets via existing MCP tool.

        This is schema-aware:
        - Ensures required header columns exist (creates/repairs header row)
        - Appends by matching values to column names (not by raw index)
        - Prevents duplicates by checking Order ID / Customer Phone
        """
        spreadsheet_id = storage_config.get("spreadsheet_id", "")
        if not spreadsheet_id:
            logger.warning("[CONV_AGENT] Google Sheets storage: no spreadsheet_id configured")
            return

        orders_sheet = (storage_config.get("orders_sheet_name") or "Orders").strip() or "Orders"

        order_id = _safe_str(order_data.get("order_id", "")).strip()

        orders_headers_required = list(_ORDERS_SHEET_HEADERS)

        orders_headers = await self._ensure_sheet_headers_with_fallback(
            executor=executor,
            spreadsheet_id=spreadsheet_id,
            preferred_sheet=orders_sheet,
            fallback_sheets=[],
            required_headers=orders_headers_required,
            user=user,
            db=db,
            candidate_sheets=_orders_sheet_tab_candidates(orders_sheet),
        )

        if not orders_headers:
            logger.warning("[CONV_AGENT] Orders sheet schema validation failed; skipping append.")
            return

        logger.info(
            "[CONV_AGENT] Persisting order %s to Sheets tab '%s'",
            order_id,
            orders_headers["sheet_name"],
        )

        # Dedup: don't append same Order ID more than once.
        order_record = self._build_order_sheet_record(
            order_data=order_data,
            customer=customer,
            items_summary=items_summary,
            created_at=created_at,
            status=_safe_str(order_data.get("status", "pending")),
        )
        if order_id:
            await self._upsert_order_row_in_google_sheets(
                executor=executor,
                spreadsheet_id=spreadsheet_id,
                orders_headers=orders_headers,
                order_id=order_id,
                order_record=order_record,
                user=user,
                db=db,
            )

    def _build_order_sheet_record(
        self,
        *,
        order_data: Dict[str, Any],
        customer: Dict[str, Any],
        items_summary: str,
        created_at: str,
        status: str = "pending",
        mpesa_phone: str = "",
        payment_status: str = "",
        payment_ref: str = "",
    ) -> Dict[str, str]:
        customer = customer or order_data.get("customer") or {}
        whatsapp_phone = _safe_str(
            order_data.get("whatsapp_sender") or customer.get("phone", "")
        ).strip()
        payer_phone = _safe_str(mpesa_phone or order_data.get("mpesa_phone", "")).strip()
        return {
            "Order ID": _safe_str(order_data.get("order_id", "")),
            "Status": status,
            "Customer Name": _safe_str(customer.get("name", "")),
            "Customer Phone": f"'{whatsapp_phone}" if whatsapp_phone else "",
            "M-Pesa Phone": f"'{payer_phone}" if payer_phone else "",
            "Customer Email": _safe_str(customer.get("email", "")),
            "Items": _safe_str(items_summary),
            "Item Count": _safe_str(order_data.get("item_count", 0)),
            "Subtotal": _safe_str(order_data.get("subtotal", 0)),
            "Currency": _safe_str(order_data.get("currency", "KES")),
            "Delivery Method": _safe_str(order_data.get("delivery_method", "")),
            "Delivery Address": _safe_str(order_data.get("delivery_address", "")),
            "Table Number": _safe_str(order_data.get("table_number", "")),
            "Notes": _safe_str(order_data.get("notes", "")),
            "Order Type": _safe_str(order_data.get("order_type", "")),
            "Created At": _safe_str(created_at or order_data.get("created_at", "")),
            "Payment Status": _safe_str(payment_status),
            "Payment Ref": _safe_str(payment_ref),
        }

    async def _mark_order_paid_in_google_sheets(
        self,
        executor,
        order_id: str,
        order_data: Dict[str, Any],
        storage_config: Dict[str, Any],
        user: User,
        db: AsyncSession,
        amount_paid: float = 0,
    ) -> None:
        """Update existing Orders row to paid, filling any empty order columns from registry."""
        spreadsheet_id = storage_config.get("spreadsheet_id", "")
        if not spreadsheet_id or not order_id:
            return

        orders_sheet = (storage_config.get("orders_sheet_name") or "Orders").strip() or "Orders"
        orders_headers = await self._ensure_sheet_headers_with_fallback(
            executor=executor,
            spreadsheet_id=spreadsheet_id,
            preferred_sheet=orders_sheet,
            fallback_sheets=[],
            required_headers=list(_ORDERS_SHEET_HEADERS),
            user=user,
            db=db,
            candidate_sheets=_orders_sheet_tab_candidates(orders_sheet),
        )
        if not orders_headers:
            return

        customer = dict(order_data.get("customer") or {})
        whatsapp_sender = _safe_str(
            order_data.get("whatsapp_sender") or customer.get("phone", "")
        ).strip()
        if whatsapp_sender:
            customer["phone"] = whatsapp_sender
        mpesa_phone = _safe_str(order_data.get("mpesa_phone", "")).strip()
        items = order_data.get("items") or []
        items_summary = "; ".join(
            f"{it.get('name', '?')} x{it.get('quantity', 1)}" for it in items
        )
        if amount_paid and not order_data.get("subtotal"):
            order_data = dict(order_data)
            order_data["subtotal"] = amount_paid

        order_record = self._build_order_sheet_record(
            order_data=order_data,
            customer=customer,
            items_summary=items_summary,
            created_at=_safe_str(order_data.get("created_at", datetime.utcnow().isoformat())),
            status="paid",
            mpesa_phone=mpesa_phone,
        )
        await self._upsert_order_row_in_google_sheets(
            executor=executor,
            spreadsheet_id=spreadsheet_id,
            orders_headers=orders_headers,
            order_id=order_id,
            order_record=order_record,
            user=user,
            db=db,
            force_status="paid",
        )

    async def _upsert_order_row_in_google_sheets(
        self,
        executor,
        spreadsheet_id: str,
        orders_headers: Dict[str, Any],
        order_id: str,
        order_record: Dict[str, str],
        user: User,
        db: AsyncSession,
        force_status: Optional[str] = None,
    ) -> None:
        sheet_name = orders_headers["sheet_name"]
        headers: List[str] = orders_headers["headers"]

        # Memory-safe lookup: read ONLY the "Order ID" column to locate the row,
        # then read just that single row — instead of pulling the entire sheet
        # (!A:ZZ) into RAM, which OOM-killed the Celery worker on small hosts.
        match_rows = await self._find_matching_sheet_rows(
            executor=executor,
            spreadsheet_id=spreadsheet_id,
            sheet_name=sheet_name,
            headers=headers,
            header_name="Order ID",
            value=order_id,
            user=user,
            db=db,
        )

        if len(match_rows) > 1:
            logger.warning(
                "[CONV_AGENT] Duplicate Order ID %s in Sheets rows %s",
                order_id,
                match_rows,
            )

        header_norms = [_normalize_header(h) for h in headers]
        status_idx = None
        status_norm = _normalize_header("Status")
        if status_norm in header_norms:
            status_idx = header_norms.index(status_norm)

        target_row_num = None
        existing_row: List[Any] = []
        for idx, row_num in enumerate(match_rows):
            row = await self._read_single_sheet_row(
                executor=executor,
                spreadsheet_id=spreadsheet_id,
                sheet_name=sheet_name,
                row_num=row_num,
                user=user,
                db=db,
            )
            if idx == 0:
                # Default to the first match; a better one may override below.
                target_row_num, existing_row = row_num, row
            if force_status == "paid" and status_idx is not None:
                st = ""
                if len(row) > status_idx:
                    st = _safe_str(row[status_idx]).strip().lower()
                if st in ("pending", ""):
                    # Prefer updating an as-yet-unpaid row when marking paid.
                    target_row_num, existing_row = row_num, row
                    break
            else:
                # No special selection needed — first match wins.
                break

        if not target_row_num:
            await self._append_record_by_headers(
                executor=executor,
                spreadsheet_id=spreadsheet_id,
                sheet_name=sheet_name,
                headers=headers,
                record=order_record,
                user=user,
                db=db,
                probe_header="Order ID",
            )
            return

        merged = _merge_sheet_records(
            headers,
            existing_row,
            order_record,
            force_status=force_status or order_record.get("Status"),
        )
        row = _record_to_sheet_row(merged, headers)
        await executor.execute_tool(
            "google_workspace_sheets",
            {
                "operation": "write_range",
                "spreadsheet_id": spreadsheet_id,
                "range_name": f"{_escape_sheet_name(sheet_name)}!A{target_row_num}",
                "values": [row],
            },
            user,
            db,
        )
        logger.info("[CONV_AGENT] Upserted order %s in Sheets (row %s)", order_id, target_row_num)

    async def _persist_transaction_to_google_sheets(
        self,
        executor,
        transaction_data: Dict[str, Any],
        storage_config: Dict[str, Any],
        user: User,
        db: AsyncSession,
    ):
        spreadsheet_id = storage_config.get("spreadsheet_id", "")
        if not spreadsheet_id:
            logger.warning("[CONV_AGENT] Google Sheets transaction storage: no spreadsheet_id configured")
            return

        tx_sheet = (storage_config.get("transactions_sheet_name") or "Transactions").strip() or "Transactions"
        orders_sheet = (storage_config.get("orders_sheet_name") or "Orders").strip() or "Orders"
        if tx_sheet.lower() == orders_sheet.lower():
            logger.warning(
                "[CONV_AGENT] transactions_sheet_name matches orders_sheet_name — "
                "using dedicated 'Transactions' tab for payment rows"
            )
            tx_sheet = "Transactions"
        tx_headers_required = [
            "Order ID",
            "Transaction ID",
            "Checkout Request ID",
            "Merchant Request ID",
            "Amount",
            "Currency",
            "Customer Phone",
            "M-Pesa Phone",
            "WhatsApp Phone",
            "Status",
            "Result Code",
            "Result Desc",
            "Paid At",
            "Source",
        ]
        tx_headers = await self._ensure_sheet_headers_with_fallback(
            executor=executor,
            spreadsheet_id=spreadsheet_id,
            preferred_sheet=tx_sheet,
            fallback_sheets=["Transactions"],
            required_headers=tx_headers_required,
            user=user,
            db=db,
        )
        if not tx_headers:
            return

        checkout_req_id = _safe_str(transaction_data.get("checkout_request_id", "")).strip()
        if checkout_req_id:
            exists = await self._sheet_value_exists(
                executor=executor,
                spreadsheet_id=spreadsheet_id,
                sheet_name=tx_headers["sheet_name"],
                headers=tx_headers["headers"],
                header_name="Checkout Request ID",
                value=checkout_req_id,
                user=user,
                db=db,
            )
            if exists:
                logger.info(f"[CONV_AGENT] Transaction {checkout_req_id} already exists in Sheets; skipping")
                return

        transaction_id = _safe_str(transaction_data.get("transaction_id", "")).strip()
        if transaction_id and not checkout_req_id:
            exists = await self._sheet_value_exists(
                executor=executor,
                spreadsheet_id=spreadsheet_id,
                sheet_name=tx_headers["sheet_name"],
                headers=tx_headers["headers"],
                header_name="Transaction ID",
                value=transaction_id,
                user=user,
                db=db,
            )
            if exists:
                logger.info(f"[CONV_AGENT] Transaction {transaction_id} already exists in Sheets; skipping")
                return

        payer_phone = _safe_str(
            transaction_data.get("mpesa_phone")
            or transaction_data.get("customer_phone", "")
        ).strip()
        whatsapp_phone = _safe_str(transaction_data.get("whatsapp_phone", "")).strip()
        record = {
            "Order ID": _safe_str(transaction_data.get("order_id", "")),
            "Transaction ID": transaction_id,
            "Checkout Request ID": _safe_str(transaction_data.get("checkout_request_id", "")),
            "Merchant Request ID": _safe_str(transaction_data.get("merchant_request_id", "")),
            "Amount": _safe_str(transaction_data.get("amount", 0)),
            "Currency": _safe_str(transaction_data.get("currency", "KES")),
            "Customer Phone": f"'{payer_phone}" if payer_phone else "",
            "M-Pesa Phone": f"'{payer_phone}" if payer_phone else "",
            "WhatsApp Phone": f"'{whatsapp_phone}" if whatsapp_phone else "",
            "Status": _safe_str(transaction_data.get("status", "paid")),
            "Result Code": _safe_str(transaction_data.get("result_code", "")),
            "Result Desc": _safe_str(transaction_data.get("result_desc", "")),
            "Paid At": _safe_str(transaction_data.get("paid_at", datetime.utcnow().isoformat())),
            "Source": _safe_str(transaction_data.get("source", "mpesa_stk")) or "mpesa_stk",
        }
        await self._append_record_by_headers(
            executor=executor,
            spreadsheet_id=spreadsheet_id,
            sheet_name=tx_headers["sheet_name"],
            headers=tx_headers["headers"],
            record=record,
            user=user,
            db=db,
            probe_header="Transaction ID",
        )

    async def _ensure_sheet_headers_with_fallback(
        self,
        executor,
        spreadsheet_id: str,
        preferred_sheet: str,
        fallback_sheets: List[str],
        required_headers: List[str],
        user: User,
        db: AsyncSession,
        *,
        candidate_sheets: Optional[List[str]] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Ensure the header row exists for a sheet tab. If the preferred tab doesn't exist,
        it will be created. If creation fails, it tries fallbacks.
        Returns {"sheet_name": str, "headers": List[str]} or None.
        """
        if candidate_sheets:
            sheets_to_try = _dedupe_keep_order(candidate_sheets)
        else:
            sheets_to_try = _dedupe_keep_order([preferred_sheet] + (fallback_sheets or []))
            
        primary_candidate = sheets_to_try[0] if sheets_to_try else preferred_sheet
        
        # Try to fetch spreadsheet info to see if we need to create the primary candidate
        try:
            info_res = await executor.execute_tool(
                "google_workspace_sheets",
                {
                    "operation": "get_info",
                    "spreadsheet_id": spreadsheet_id,
                },
                user,
                db,
            )
            if info_res.get("success"):
                existing_sheets = [s.get("title") for s in info_res.get("sheets", []) if s.get("title")]
                
                # If the primary candidate does not exist, we should create it
                # rather than writing to an unrelated fallback sheet (like Sheet1).
                if primary_candidate not in existing_sheets:
                    await executor.execute_tool(
                        "google_workspace_sheets",
                        {
                            "operation": "batch_update",
                            "spreadsheet_id": spreadsheet_id,
                            "requests": [{"addSheet": {"properties": {"title": primary_candidate}}}]
                        },
                        user,
                        db,
                    )
        except Exception as e:
            logger.warning(f"[CONV_AGENT] Failed to auto-create sheet '{primary_candidate}': {e}")

        last_error = ""
        for sheet_name in sheets_to_try:
            try:
                headers = await self._ensure_sheet_headers(
                    executor=executor,
                    spreadsheet_id=spreadsheet_id,
                    sheet_name=sheet_name,
                    required_headers=required_headers,
                    user=user,
                    db=db,
                )
                if headers:
                    return {"sheet_name": sheet_name, "headers": headers}
            except Exception as e:
                last_error = str(e)
        logger.warning(f"[CONV_AGENT] Failed to ensure sheet headers for any candidate tabs: {sheets_to_try}. Last error: {last_error}")
        return None

    async def _ensure_sheet_headers(
        self,
        executor,
        spreadsheet_id: str,
        sheet_name: str,
        required_headers: List[str],
        user: User,
        db: AsyncSession,
    ) -> Optional[List[str]]:
        """
        Read row 1, ensure required headers exist, and write updated header row if needed.
        Returns the final header list.
        """
        # Read existing header row (A1:ZZ1)
        read_res = await executor.execute_tool(
            "google_workspace_sheets",
            {
                "operation": "read_range",
                "spreadsheet_id": spreadsheet_id,
                "range_name": f"{_escape_sheet_name(sheet_name)}!A1:ZZ1",
            },
            user,
            db,
        )
        if not read_res.get("success"):
            raise Exception(read_res.get("error", "Failed to read header row"))

        values = (read_res.get("values") or [])
        existing_row = values[0] if values and isinstance(values[0], list) else []
        existing_headers = [h for h in (existing_row or []) if _safe_str(h).strip() != ""]
        # Drop trailing empty header cells (common in manually edited sheets).
        while existing_headers and not _safe_str(existing_headers[-1]).strip():
            existing_headers.pop()

        if not existing_headers:
            # Sheet is empty — create header row.
            write_res = await executor.execute_tool(
                "google_workspace_sheets",
                {
                    "operation": "write_range",
                    "spreadsheet_id": spreadsheet_id,
                    "range_name": f"{_escape_sheet_name(sheet_name)}!A1",
                    "values": [required_headers],
                },
                user,
                db,
            )
            if not write_res.get("success"):
                raise Exception(write_res.get("error", "Failed to write header row"))
            return required_headers

        existing_norm = [_normalize_header(h) for h in existing_headers]
        required_norm = [_normalize_header(h) for h in required_headers]

        missing = [required_headers[i] for i, rn in enumerate(required_norm) if rn not in existing_norm]
        if not missing:
            # Use existing header list as canonical
            return existing_headers

        # Extend existing header list with missing required headers.
        merged = existing_headers + missing
        write_res = await executor.execute_tool(
            "google_workspace_sheets",
            {
                "operation": "write_range",
                "spreadsheet_id": spreadsheet_id,
                "range_name": f"{_escape_sheet_name(sheet_name)}!A1",
                "values": [merged],
            },
            user,
            db,
        )
        if not write_res.get("success"):
            raise Exception(write_res.get("error", "Failed to update header row"))
        return merged

    async def _find_next_sheet_row(
        self,
        executor,
        spreadsheet_id: str,
        sheet_name: str,
        headers: List[str],
        user: User,
        db: AsyncSession,
        probe_header: Optional[str] = None,
    ) -> int:
        """
        Find the next 1-based row to write data (row 1 = headers).
        Uses write_range instead of append_rows (append misaligns when the sheet
        has formulas, filters, or sparse columns — same approach as catalog builder).
        """
        col_idx = 0
        if probe_header:
            target = _normalize_header(probe_header)
            for i, h in enumerate(headers):
                if _normalize_header(h) == target:
                    col_idx = i
                    break
        else:
            for i, h in enumerate(headers):
                if _safe_str(h).strip():
                    col_idx = i
                    break

        col = _col_idx_to_a1(col_idx)
        read_res = await executor.execute_tool(
            "google_workspace_sheets",
            {
                "operation": "read_range",
                "spreadsheet_id": spreadsheet_id,
                "range_name": f"{_escape_sheet_name(sheet_name)}!{col}:{col}",
            },
            user,
            db,
        )

        last_row = 0
        if read_res.get("success"):
            col_values = read_res.get("values") or []
            for i, row_val in enumerate(col_values):
                if row_val and len(row_val) > 0 and str(row_val[0]).strip():
                    last_row = i + 1

        return max(last_row + 1, 2)

    async def _find_matching_sheet_rows(
        self,
        executor,
        spreadsheet_id: str,
        sheet_name: str,
        headers: List[str],
        header_name: str,
        value: str,
        user: User,
        db: AsyncSession,
    ) -> List[int]:
        """
        Return the 1-based row number(s) whose cell in ``header_name`` equals
        ``value``, reading ONLY that single column instead of the whole sheet.

        This keeps memory usage flat regardless of how large the sheet grows,
        which is what prevents the Celery worker from being OOM-killed on small
        instances (the old ``!A:ZZ`` reads loaded the entire sheet into RAM).
        Row 1 (the header row) is always skipped.
        """
        if not value:
            return []
        header_norms = [_normalize_header(h) for h in headers]
        target_norm = _normalize_header(header_name)
        if target_norm not in header_norms:
            return []
        col_idx = header_norms.index(target_norm)
        col = _col_idx_to_a1(col_idx)
        read_res = await executor.execute_tool(
            "google_workspace_sheets",
            {
                "operation": "read_range",
                "spreadsheet_id": spreadsheet_id,
                "range_name": f"{_escape_sheet_name(sheet_name)}!{col}:{col}",
            },
            user,
            db,
        )
        if not read_res.get("success"):
            return []
        col_values = read_res.get("values") or []
        wanted = value.strip()
        matches: List[int] = []
        for i, row_val in enumerate(col_values):
            if i == 0:
                continue  # header row
            cell = _safe_str(row_val[0]).strip() if (row_val and len(row_val) > 0) else ""
            if cell == wanted:
                matches.append(i + 1)
        return matches

    async def _read_single_sheet_row(
        self,
        executor,
        spreadsheet_id: str,
        sheet_name: str,
        row_num: int,
        user: User,
        db: AsyncSession,
    ) -> List[Any]:
        """Read a single sheet row (``A{n}:ZZ{n}``) — a tiny payload regardless
        of how many rows the sheet has. Returns the row as a list of cells."""
        if row_num < 1:
            return []
        read_res = await executor.execute_tool(
            "google_workspace_sheets",
            {
                "operation": "read_range",
                "spreadsheet_id": spreadsheet_id,
                "range_name": f"{_escape_sheet_name(sheet_name)}!A{row_num}:ZZ{row_num}",
            },
            user,
            db,
        )
        if not read_res.get("success"):
            return []
        values = read_res.get("values") or []
        return values[0] if values and isinstance(values[0], list) else []

    async def _append_record_by_headers(
        self,
        executor,
        spreadsheet_id: str,
        sheet_name: str,
        headers: List[str],
        record: Dict[str, Any],
        user: User,
        db: AsyncSession,
        probe_header: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Append a record aligned to the sheet header columns."""
        row = _record_to_sheet_row(record, headers)
        next_row = await self._find_next_sheet_row(
            executor=executor,
            spreadsheet_id=spreadsheet_id,
            sheet_name=sheet_name,
            headers=headers,
            user=user,
            db=db,
            probe_header=probe_header,
        )

        res = await executor.execute_tool(
            "google_workspace_sheets",
            {
                "operation": "write_range",
                "spreadsheet_id": spreadsheet_id,
                "range_name": f"{_escape_sheet_name(sheet_name)}!A{next_row}",
                "values": [row],
            },
            user,
            db,
        )
        if not res.get("success"):
            logger.warning(
                "[CONV_AGENT] Write row failed for %s row %s: %s",
                sheet_name,
                next_row,
                res.get("error"),
            )
        return res

    async def _sheet_value_exists(
        self,
        executor,
        spreadsheet_id: str,
        sheet_name: str,
        headers: List[str],
        header_name: str,
        value: str,
        user: User,
        db: AsyncSession,
    ) -> bool:
        """Check if a given value already exists in a named header column."""
        if not value:
            return False
        header_norms = [_normalize_header(h) for h in headers]
        target_norm = _normalize_header(header_name)
        if target_norm not in header_norms:
            return False
        idx = header_norms.index(target_norm)
        col = _col_idx_to_a1(idx)

        read_res = await executor.execute_tool(
            "google_workspace_sheets",
            {
                "operation": "read_range",
                "spreadsheet_id": spreadsheet_id,
                "range_name": f"{_escape_sheet_name(sheet_name)}!{col}2:{col}",
            },
            user,
            db,
        )
        if not read_res.get("success"):
            # If we can't read, don't block writes completely.
            return False

        values = read_res.get("values") or []
        # values is list of [cell] rows
        existing = {(_safe_str(r[0]).strip()) for r in values if isinstance(r, list) and r}
        return value.strip() in existing

    async def _append_row_with_fallback_ranges(
        self,
        executor,
        spreadsheet_id: str,
        candidate_ranges: List[str],
        row: List[Any],
        user: User,
        db: AsyncSession,
    ) -> Dict[str, Any]:
        """
        Append a row to Google Sheets with resilient range fallback.
        This prevents silent failure when a configured tab doesn't exist.
        """
        last_error = "Unknown Sheets append failure"
        for range_name in _dedupe_keep_order(candidate_ranges):
            try:
                result = await executor.execute_tool(
                    "google_workspace_sheets",
                    {
                        "operation": "append_rows",
                        "spreadsheet_id": spreadsheet_id,
                        "range_name": range_name,
                        "values": [row],
                    },
                    user,
                    db,
                )
                if result.get("success"):
                    return {"success": True, "range_name": range_name, "result": result}
                last_error = result.get("error", last_error)
            except Exception as e:
                last_error = str(e)
        return {"success": False, "error": last_error}

    async def _persist_to_airtable(
        self,
        executor,
        order_data: Dict[str, Any],
        customer: Dict[str, Any],
        items_summary: str,
        created_at: str,
        storage_config: Dict[str, Any],
        user: User,
        db: AsyncSession
    ):
        """Create order + customer records in Airtable via existing MCP tool."""
        base_id = storage_config.get("airtable_base_id", "")
        if not base_id:
            logger.warning("[CONV_AGENT] Airtable storage: no base_id configured")
            return

        orders_table = storage_config.get("airtable_orders_table", "Orders")
        customers_table = storage_config.get("airtable_customers_table", "Customers")

        # ── Create order record ──
        order_record = {
            "Order ID": order_data.get("order_id", ""),
            "Status": order_data.get("status", "pending"),
            "Customer Name": customer.get("name", ""),
            "Customer Phone": customer.get("phone", ""),
            "Customer Email": customer.get("email", ""),
            "Items": items_summary,
            "Item Count": order_data.get("item_count", 0),
            "Subtotal": order_data.get("subtotal", 0),
            "Currency": order_data.get("currency", "KES"),
            "Delivery Method": order_data.get("delivery_method", ""),
            "Delivery Address": order_data.get("delivery_address", ""),
            "Table Number": order_data.get("table_number", ""),
            "Notes": order_data.get("notes", ""),
            "Order Type": order_data.get("order_type", ""),
            "Created At": created_at,
        }

        try:
            result = await executor.execute_tool(
                "airtable_record_management",
                {
                    "operation": "create_records",
                    "base_id": base_id,
                    "table_name": orders_table,
                    "records_data": [order_record]
                },
                user, db
            )
            if not result.get("error"):
                logger.info(f"[CONV_AGENT] Order {order_data.get('order_id')} saved to Airtable")
            else:
                logger.warning(f"[CONV_AGENT] Airtable order save error: {result.get('error')}")
        except Exception as e:
            logger.warning(f"[CONV_AGENT] Airtable order save failed: {e}")

        # ── Create customer record ──
        customer_record = {
            "Phone": customer.get("phone", ""),
            "Name": customer.get("name", ""),
            "Email": customer.get("email", ""),
            "Last Order": order_data.get("order_id", ""),
            "Last Order Date": created_at,
            "Platform": "whatsapp",
        }

        try:
            result = await executor.execute_tool(
                "airtable_record_management",
                {
                    "operation": "create_records",
                    "base_id": base_id,
                    "table_name": customers_table,
                    "records_data": [customer_record]
                },
                user, db
            )
            if not result.get("error"):
                logger.info(f"[CONV_AGENT] Customer {customer.get('name')} saved to Airtable")
            else:
                logger.warning(f"[CONV_AGENT] Airtable customer save error: {result.get('error')}")
        except Exception as e:
            logger.warning(f"[CONV_AGENT] Airtable customer save failed: {e}")

    async def _persist_transaction_to_airtable(
        self,
        executor,
        transaction_data: Dict[str, Any],
        storage_config: Dict[str, Any],
        user: User,
        db: AsyncSession,
    ):
        base_id = storage_config.get("airtable_base_id", "")
        if not base_id:
            logger.warning("[CONV_AGENT] Airtable transaction storage: no base_id configured")
            return

        table = storage_config.get("airtable_transactions_table", "Transactions")
        transaction_id = _safe_str(transaction_data.get("transaction_id", "")).strip()
        checkout_req_id = _safe_str(transaction_data.get("checkout_request_id", "")).strip()

        # Deduplicate using Checkout Request ID first (prevents race conditions with STK push callback/polling)
        if checkout_req_id:
            try:
                search_res = await executor.execute_tool(
                    "airtable_record_management",
                    {
                        "operation": "search_records",
                        "base_id": base_id,
                        "table_name": table,
                        "formula": f"{{Checkout Request ID}} = '{checkout_req_id}'"
                    },
                    user, db
                )
                if search_res.get("success") and search_res.get("records"):
                    logger.info(f"[CONV_AGENT] Transaction with Checkout Request ID {checkout_req_id} already exists in Airtable; skipping")
                    return
            except Exception as e:
                logger.warning(f"[CONV_AGENT] Airtable deduplication check failed: {e}")

        # Deduplicate using Transaction ID
        if transaction_id and not checkout_req_id:
            try:
                search_res = await executor.execute_tool(
                    "airtable_record_management",
                    {
                        "operation": "search_records",
                        "base_id": base_id,
                        "table_name": table,
                        "formula": f"{{Transaction ID}} = '{transaction_id}'"
                    },
                    user, db
                )
                if search_res.get("success") and search_res.get("records"):
                    logger.info(f"[CONV_AGENT] Transaction {transaction_id} already exists in Airtable; skipping")
                    return
            except Exception as e:
                logger.warning(f"[CONV_AGENT] Airtable deduplication check failed: {e}")

        record = {
            "Order ID": transaction_data.get("order_id", ""),
            "Transaction ID": transaction_id,
            "Checkout Request ID": checkout_req_id,
            "Merchant Request ID": transaction_data.get("merchant_request_id", ""),
            "Amount": transaction_data.get("amount", 0),
            "Currency": transaction_data.get("currency", "KES"),
            "Customer Phone": transaction_data.get("customer_phone", ""),
            "Status": transaction_data.get("status", "paid"),
            "Result Code": transaction_data.get("result_code", ""),
            "Result Desc": transaction_data.get("result_desc", ""),
            "Paid At": transaction_data.get("paid_at", datetime.utcnow().isoformat()),
            "Source": transaction_data.get("source", "mpesa_stk") or "mpesa_stk",
        }
        try:
            result = await executor.execute_tool(
                "airtable_record_management",
                {
                    "operation": "create_records",
                    "base_id": base_id,
                    "table_name": table,
                    "records_data": [record],
                },
                user,
                db,
            )
            if result.get("error"):
                logger.warning(f"[CONV_AGENT] Airtable transaction save error: {result.get('error')}")
        except Exception as e:
            logger.warning(f"[CONV_AGENT] Airtable transaction save failed: {e}")

    # ═══════════════════════════════════════════════════════════
    # NOTIFICATION FORMATTING
    # ═══════════════════════════════════════════════════════════

    @staticmethod
    def _alert_customer_name_phone(actual_order: Dict[str, Any]) -> tuple:
        """Name and phone from nested customer or the flat rails fields."""
        customer_block = actual_order.get("customer") if isinstance(actual_order, dict) else None
        if not isinstance(customer_block, dict):
            customer_block = {}
        source = actual_order if isinstance(actual_order, dict) else {}
        name = customer_block.get("name") or source.get("customer_name") or "Unknown"
        phone = customer_block.get("phone") or source.get("customer_phone") or "N/A"
        return name, phone

    def _format_business_notification(
        self,
        order_data: Dict[str, Any],
        business_name: str,
        currency: str
    ) -> str:
        """Format a WhatsApp notification message for the business owner."""
        actual_order = order_data.get("order", order_data)
        
        order_id = actual_order.get("order_id", order_data.get("order_id", "N/A"))
        customer, phone = self._alert_customer_name_phone(actual_order)
        delivery = actual_order.get("delivery_method", "N/A")
        address = actual_order.get("delivery_address", "")
        table_number = actual_order.get("table_number", "")
        total = actual_order.get("subtotal", actual_order.get("total", 0))
        items = actual_order.get("items", [])

        items_text = ""
        for item in items:
            name = item.get("name", "Item")
            qty = item.get("quantity", 1)
            unit = item.get("unit", "pcs")
            price = item.get("unit_price", 0)
            items_text += f"  • {name} x{qty} {unit}"
            if price:
                items_text += f" @ {currency} {price:,.0f}"
            items_text += "\n"

        method_icon = "🍽️" if delivery == "dine_in" else "🚚"
        notification = (
            f"🔔 *NEW ORDER — {business_name}*\n"
            f"━━━━━━━━━━━━━━━━━━━\n"
            f"📋 Order: {order_id}\n"
            f"👤 Customer: {customer}\n"
            f"📱 Phone: {phone}\n"
            f"{method_icon} Method: {delivery.replace('_', ' ').title()}\n"
        )

        if address:
            notification += f"📍 Address: {address}\n"
        if delivery == "dine_in" and table_number:
            notification += f"🪑 Table: {table_number}\n"

        notification += (
            f"\n📦 *Items:*\n{items_text}"
            f"\n💰 *Total: {currency} {total:,.0f}*\n"
            f"━━━━━━━━━━━━━━━━━━━\n"
            f"⏰ {datetime.utcnow().strftime('%d %b %Y, %H:%M UTC')}"
        )

        return notification

    def _format_email_notification(
        self,
        order_data: Dict[str, Any],
        business_name: str,
        currency: str
    ) -> Dict[str, str]:
        """Format an email notification for the business owner."""
        actual_order = order_data.get("order", order_data)
        
        order_id = actual_order.get("order_id", order_data.get("order_id", "N/A"))
        customer, phone = self._alert_customer_name_phone(actual_order)
        total = actual_order.get("subtotal", actual_order.get("total", 0))

        subject = f"New Order {order_id} — {customer} ({currency} {total:,.0f})"
        body = (
            f"A new order has been placed on {business_name}.\n\n"
            f"Order ID: {order_id}\n"
            f"Customer: {customer}\n"
            f"Phone: {phone}\n"
            f"Total: {currency} {total:,.0f}\n\n"
            f"Please check your dashboard for full details."
        )

        return {"subject": subject, "body": body}

    # ═══════════════════════════════════════════════════════════
    # FALLBACK
    # ═══════════════════════════════════════════════════════════

    def _fallback_response(
        self,
        business_name: str,
        error_code: str = "generic",
        business_phone: str = "",
    ) -> Dict[str, Any]:
        """Return a safe fallback when the agent encounters an error."""
        phone_hint = f" Please call {business_phone}." if business_phone else ""
        messages = {
            "no_kb": (
                f"Thanks for messaging {business_name}! "
                f"Our menu isn't available in chat yet.{phone_hint}"
            ),
            "llm_error": (
                f"Thanks for contacting {business_name}! "
                f"We're having a brief technical issue.{phone_hint} We'll help you shortly. 🙏"
            ),
            "generic": (
                f"Thank you for contacting {business_name}! "
                f"We're experiencing a brief issue.{phone_hint} Our team will respond shortly. 🙏"
            ),
        }
        return {
            "response_text": messages.get(error_code, messages["generic"]),
            "image_urls": [],
            "cards": [],
            "order_created": False,
            "order_cancelled": False,
            "order_data": None,
            "order_notification": "",
            "escalation_triggered": False,
            "escalation_notification": "",
            "human_handoff": False,
            "actions_taken": []
        }
