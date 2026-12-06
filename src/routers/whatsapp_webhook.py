"""
WhatsApp Webhook Handler for receiving incoming messages.
This is the critical piece for enabling auto-reply and chatbot features.
"""

from fastapi import APIRouter, Depends, HTTPException, Request, Query, BackgroundTasks
from fastapi.responses import PlainTextResponse
import asyncio
import logging
from datetime import datetime
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from sqlalchemy.orm import selectinload
from typing import Optional
import uuid

from ..database import get_db, get_session_maker, set_rls_bypass
from ..models import (
    User, Connection, WhatsAppContact, WhatsAppMessage,
    WhatsAppMessageDirection, WhatsAppMessageStatus,
    WhatsAppBroadcast, WhatsAppBroadcastRecipient,
)
from ..services.idempotency_service import (
    AcceptResult,
    InboundPersistError,
    idempotency_service,
)
from ..config import settings
from ..services import WhatsAppService

router = APIRouter(
    prefix="/api/whatsapp",
    tags=["whatsapp-webhook"]
)

logger = logging.getLogger(__name__)

# Initialize WhatsApp service
whatsapp_service = WhatsAppService()


@router.get("/webhook")
async def verify_webhook(
    hub_mode: str = Query(None, alias="hub.mode"),
    hub_verify_token: str = Query(None, alias="hub.verify_token"),
    hub_challenge: str = Query(None, alias="hub.challenge")
):
    """
    Verify webhook for Meta/WhatsApp.
    Meta sends a GET request to verify the webhook endpoint.
    """
    logger.info(f"[WHATSAPP WEBHOOK] Verification request received")
    logger.info(f"[WHATSAPP WEBHOOK] Mode: {hub_mode}, Token: {hub_verify_token}")
    
    # Check verification token (required in production)
    verify_token = settings.WHATSAPP_VERIFY_TOKEN
    env = getattr(settings, "ENVIRONMENT", "development").lower()
    if not verify_token and env in ("development", "testing"):
        verify_token = "arrotech_whatsapp_webhook_2024"
    if not verify_token:
        logger.error("[WHATSAPP WEBHOOK] WHATSAPP_VERIFY_TOKEN is not configured")
        raise HTTPException(status_code=503, detail="Webhook verify token not configured")
    
    if hub_mode == "subscribe" and hub_verify_token == verify_token:
        logger.info("[WHATSAPP WEBHOOK] Verification successful!")
        return PlainTextResponse(content=hub_challenge, status_code=200)
    else:
        logger.warning(f"[WHATSAPP WEBHOOK] Verification failed! Expected: {verify_token}, Got: {hub_verify_token}")
        raise HTTPException(status_code=403, detail="Verification failed")


@router.post("/webhook")
async def receive_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db)
):
    """
    Receive incoming WhatsApp messages and status updates.
    This is where all the magic happens for auto-reply!
    """
    await set_rls_bypass(db)
    try:
        raw_body = await request.body()
        signature_header = request.headers.get("X-Hub-Signature-256", "")
        app_secret = settings.WHATSAPP_APP_SECRET or settings.FACEBOOK_APP_SECRET
        require_sig = getattr(settings, "WHATSAPP_WEBHOOK_REQUIRE_SIGNATURE", False)

        if app_secret and require_sig:
            from ..services.whatsapp_ordering_helpers import verify_whatsapp_signature
            if not verify_whatsapp_signature(raw_body, signature_header, app_secret):
                logger.warning("[WHATSAPP WEBHOOK] Invalid or missing signature")
                raise HTTPException(status_code=403, detail="Invalid signature")
        elif require_sig and not app_secret:
            logger.warning(
                "[WHATSAPP WEBHOOK] WHATSAPP_APP_SECRET not set — skipping signature check"
            )

        import json as _json
        body = _json.loads(raw_body.decode("utf-8") if raw_body else "{}")
        from ..config import settings as app_settings
        from ..observability.logger import log_event
        import logging as _logging
        
        entry_count = len(body.get("entry", []))
        
        log_event(
            level=_logging.INFO,
            event_type="WEBHOOK_RECEIVED",
            message=f"Received WhatsApp webhook with {entry_count} entries",
            payload={"entry_count": entry_count, "hub_mode": "subscribe" if not body else "webhook"}
        )
        
        if getattr(app_settings, "ENVIRONMENT", "development") == "production":
            logger.info(
                "[WHATSAPP WEBHOOK] Received webhook (entry_count=%s)",
                entry_count,
            )
        else:
            logger.info("[WHATSAPP WEBHOOK] Received webhook payload: %s", body)
        
        # Extract the entry array
        entries = body.get("entry", [])
        
        for entry in entries:
            # Each entry has changes
            changes = entry.get("changes", [])
            
            for change in changes:
                value = change.get("value", {})
                
                # Handle different types of updates
                if "messages" in value:
                    await accept_and_dispatch_whatsapp_incoming(
                        value, db, background_tasks
                    )

                if "statuses" in value:
                    # Message status update (sent, delivered, read)
                    await process_status_updates(value, db)
        
        return {"status": "ok"}

    except InboundPersistError as e:
        logger.error("[WHATSAPP WEBHOOK] Durable inbound persist failed: %s", e)
        raise HTTPException(
            status_code=503,
            detail="Inbound message persist failed",
        ) from e
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"[WHATSAPP WEBHOOK] Error processing webhook: {e}")
        raise HTTPException(status_code=500, detail="Webhook processing failed") from e


async def _resolve_whatsapp_owner_user_id(
    db: AsyncSession, phone_number_id: Optional[str]
) -> Optional[uuid.UUID]:
    """Resolve tenant user_id for the WhatsApp Business phone_number_id."""
    if not phone_number_id:
        return None
    result = await db.execute(
        select(Connection).filter(
            Connection.platform == "whatsapp",
            Connection.status == "active",
        )
    )
    for conn in result.scalars().all():
        config = conn.config or {}
        if config.get("phone_number_id") == phone_number_id:
            return conn.user_id
    return None


async def accept_and_dispatch_whatsapp_incoming(
    value: dict,
    db: AsyncSession,
    background_tasks: Optional[BackgroundTasks],
) -> None:
    """Persist inbound wamids before ACK; enqueue processing only for new accepts."""
    metadata = value.get("metadata", {})
    phone_number_id = metadata.get("phone_number_id") or ""
    owner_user_id = await _resolve_whatsapp_owner_user_id(db, phone_number_id)

    should_dispatch = False
    for msg in value.get("messages", []):
        wamid = msg.get("id")
        if not wamid or not owner_user_id:
            continue
        ts = msg.get("timestamp")
        from datetime import timezone as dt_timezone

        try:
            received_at = (
                datetime.fromtimestamp(int(ts), tz=dt_timezone.utc)
                if ts is not None
                else datetime.now(dt_timezone.utc)
            )
        except (TypeError, ValueError, OSError):
            received_at = datetime.now(dt_timezone.utc)
        payload_ref = f"wa:{phone_number_id}:{wamid}"

        sender_wa_id = msg.get("from") or ""
        inbound_snapshot = {
            "metadata": value.get("metadata") or {"phone_number_id": phone_number_id},
            "messages": [msg],
            "contacts": value.get("contacts") or [],
        }
        accept = await idempotency_service.accept_inbound_message(
            db,
            user_id=owner_user_id,
            phone_number_id=phone_number_id,
            wa_message_id=wamid,
            payload_ref=payload_ref,
            received_at=received_at,
            sender_wa_id=sender_wa_id or None,
            inbound_snapshot=inbound_snapshot,
        )
        if accept == AcceptResult.created:
            should_dispatch = True
        elif accept == AcceptResult.duplicate and await idempotency_service.inbound_needs_processing_wakeup(
            db, owner_user_id, wamid
        ):
            should_dispatch = True

    if should_dispatch:
        _dispatch_whatsapp_incoming(value, background_tasks)


def _dispatch_whatsapp_incoming(value: dict, background_tasks: Optional[BackgroundTasks]) -> None:
    """Queue to Celery, or process inline when broker/worker unavailable."""
    use_celery = getattr(settings, "WHATSAPP_USE_CELERY_WEBHOOK", True)
    inline_fallback = getattr(settings, "WHATSAPP_WEBHOOK_INLINE_FALLBACK", True)
    queued = False

    if use_celery:
        try:
            from ..tasks.webhook_tasks import process_whatsapp_message_task
            from ..observability.tracer import get_trace_id, get_customer_id, get_phone_number_hash
            process_whatsapp_message_task.delay(
                value, 
                trace_id=get_trace_id(),
                customer_id=get_customer_id(),
                phone_number_hash=get_phone_number_hash()
            )
            queued = True
            from ..observability.logger import log_event
            import logging as _logging
            log_event(
                level=_logging.INFO,
                event_type="WEBHOOK_DISPATCH",
                message="WhatsApp message queued to Celery",
                status="success"
            )
            logger.info("[WHATSAPP WEBHOOK] Message queued to Celery")
        except Exception as e:
            logger.warning(
                f"[WHATSAPP WEBHOOK] Celery dispatch failed, will use inline fallback: {e}"
            )

    if not queued and inline_fallback:
        if background_tasks is not None:
            background_tasks.add_task(_process_whatsapp_payload_inline, value)
            logger.info("[WHATSAPP WEBHOOK] Message scheduled for inline background processing")
        else:
            logger.warning(
                "[WHATSAPP WEBHOOK] No Celery and no BackgroundTasks — message may not be processed"
            )


async def _process_whatsapp_payload_inline(value: dict) -> None:
    """Process webhook payload in-process (when Celery is not running)."""
    from ..database import system_session
    async with system_session() as db:
        try:
            await process_incoming_messages(value, db, background_tasks=None)
        except Exception as e:
            logger.error(f"[WHATSAPP WEBHOOK] Inline processing error: {e}", exc_info=True)


async def process_incoming_messages(
    value: dict,
    db: AsyncSession,
    background_tasks: Optional[BackgroundTasks] = None,
    lease_owner: Optional[str] = None,
):
    """Process incoming WhatsApp messages."""
    
    messages = value.get("messages", [])
    metadata = value.get("metadata", {})
    contacts = value.get("contacts", [])
    
    # Get the phone number ID that received this message
    phone_number_id = metadata.get("phone_number_id")
    
    logger.info(f"[WHATSAPP WEBHOOK] Processing {len(messages)} incoming message(s)")
    
    for msg in messages:
        pending_cart_item = None
        pending_delivery_location = None
        try:
            # Extract message details
            msg_id = msg.get("id")
            
            # ── Idempotency Layer 1: skip if message already saved ──
            # The unique constraint on WhatsAppMessage.whatsapp_message_id
            # prevents duplicate rows; if a row already exists it means a
            # prior webhook delivery already saved and processed this message.
            existing_msg = await db.execute(
                select(WhatsAppMessage).filter(WhatsAppMessage.whatsapp_message_id == msg_id)
            )
            existing_row = existing_msg.scalar_one_or_none()
            if existing_row:
                logger.info(
                    f"[WHATSAPP WEBHOOK] Duplicate message {msg_id} — already saved"
                )
                if msg_id and existing_row.user_id:
                    try:
                        from ..services.idempotency_service import idempotency_service

                        action = await idempotency_service.duplicate_delivery_action(
                            db, existing_row.user_id, msg_id
                        )
                    except Exception as dup_err:
                        logger.warning(
                            "[WHATSAPP WEBHOOK] Duplicate claim failed for %s: %s",
                            msg_id,
                            dup_err,
                        )
                        action = "skip"
                    if action == "reprocess" and existing_row.contact_id:
                        logger.info(
                            "[WHATSAPP WEBHOOK] Reprocessing failed wamid %s",
                            msg_id,
                        )
                        if background_tasks:
                            background_tasks.add_task(
                                background_process_message,
                                existing_row.user_id,
                                existing_row.contact_id,
                                existing_row.id,
                                True,
                                lease_owner,
                            )
                        else:
                            await background_process_message(
                                existing_row.user_id,
                                existing_row.contact_id,
                                existing_row.id,
                                True,
                                lease_owner,
                            )
                    else:
                        logger.info(
                            "[WHATSAPP WEBHOOK] Duplicate wamid %s is a no-op (%s)",
                            msg_id,
                            action,
                        )
                continue

            from_number = msg.get("from")  # Sender's phone number
            msg_type = msg.get("type", "text")
            timestamp = msg.get("timestamp")
            
            if from_number:
                from ..utils.pii import hash_phone_number
                from ..observability.tracer import set_phone_number_hash
                set_phone_number_hash(hash_phone_number(from_number))
                
            from ..observability.logger import log_event
            import logging as _logging
            log_event(
                level=_logging.INFO,
                event_type="MESSAGE_RECEIVED",
                message=f"Processing incoming {msg_type} message from {from_number}",
                payload={"msg_id": msg_id, "msg_type": msg_type}
            )
            
            # Get contact info
            contact_info = next((c for c in contacts if c.get("wa_id") == from_number), {})
            profile_name = contact_info.get("profile", {}).get("name", "")
            
            # Extract content based on message type
            content = ""
            media_url = None
            media_mime_type = None
            
            if msg_type == "text":
                content = msg.get("text", {}).get("body", "")
            elif msg_type == "image":
                image = msg.get("image", {})
                content = image.get("caption", "")
                media_url = image.get("id")  # This is media ID, need to download
                media_mime_type = image.get("mime_type", "image/jpeg")
            elif msg_type == "document":
                doc = msg.get("document", {})
                content = doc.get("caption", "") or doc.get("filename", "")
                media_url = doc.get("id")
                media_mime_type = doc.get("mime_type", "application/pdf")
            elif msg_type == "audio":
                # Voice notes & audio. Store the Meta media id; the background
                # processor downloads and transcribes it before the agent runs.
                audio = msg.get("audio", {})
                media_url = audio.get("id")
                media_mime_type = audio.get("mime_type", "audio/ogg")
                content = ""  # filled with the transcript in background_process_message
            elif msg_type == "location":
                from ..services.whatsapp_location_service import (
                    normalize_whatsapp_location_payload,
                    enrich_location_with_reverse_geocode,
                    build_location_agent_message,
                )

                loc = msg.get("location", {})
                location_data = normalize_whatsapp_location_payload(loc)
                if location_data:
                    location_data = await enrich_location_with_reverse_geocode(
                        location_data
                    )
                    pending_delivery_location = location_data
                    content = build_location_agent_message(location_data)
                else:
                    content = "I shared my location but it could not be read."
            elif msg_type == "button":
                content = msg.get("button", {}).get("text", "")
            elif msg_type == "interactive":
                interactive = msg.get("interactive", {})
                
                title = ""
                btn_id = ""
                
                if interactive.get("type") == "button_reply":
                    title = interactive.get("button_reply", {}).get("title", "")
                    btn_id = interactive.get("button_reply", {}).get("id", "")
                elif interactive.get("type") == "list_reply":
                    title = interactive.get("list_reply", {}).get("title", "")
                    btn_id = interactive.get("list_reply", {}).get("id", "")

                if title or btn_id:
                    # ── Parse order card action button clicks ──
                    # Format: "cancel_order:{order_id}", "order_details:{order_id}",
                    #          "confirm_cancel:{order_id}", "keep_order:{order_id}"
                    order_action = None
                    order_id_from_btn = None

                    if btn_id.startswith("cancel_order:"):
                        order_action = "cancel"
                        order_id_from_btn = btn_id.split(":", 1)[1]
                    elif btn_id.startswith("order_details:"):
                        order_action = "details"
                        order_id_from_btn = btn_id.split(":", 1)[1]
                    elif btn_id.startswith("confirm_cancel:"):
                        order_action = "confirm_cancel"
                        order_id_from_btn = btn_id.split(":", 1)[1]
                    elif btn_id.startswith("keep_order:"):
                        order_action = "keep"
                        order_id_from_btn = btn_id.split(":", 1)[1]

                    if order_action and order_id_from_btn:
                        if order_action == "cancel":
                            content = (
                                f"I want to cancel order {order_id_from_btn}. "
                                f"Please proceed with the cancellation."
                            )
                        elif order_action == "details":
                            content = (
                                f"Show me the full details of order {order_id_from_btn}."
                            )
                        elif order_action == "confirm_cancel":
                            content = (
                                f"Yes, please confirm the cancellation of order {order_id_from_btn}."
                            )
                        elif order_action == "keep":
                            content = (
                                f"No, I changed my mind. Please keep order {order_id_from_btn} active."
                            )
                        msg_type = "text"

                    elif btn_id.startswith("pay_mpesa_other:"):
                        from ..services.whatsapp_ordering_helpers import (
                            PAY_MPESA_OTHER_PREFIX,
                        )
                        pay_order_id = btn_id.split(":", 1)[1].strip()
                        content = f"{PAY_MPESA_OTHER_PREFIX}{pay_order_id}"
                        msg_type = "text"

                    # ── Pay with M-Pesa button → deterministic STK push ──
                    # Format: "pay_mpesa:{order_id}". Convert to an internal marker
                    # the conversational agent recognises and acts on without the LLM.
                    elif btn_id.startswith("pay_mpesa:"):
                        from ..services.whatsapp_ordering_helpers import (
                            PAY_MPESA_AGENT_PREFIX,
                        )
                        pay_order_id = btn_id.split(":", 1)[1].strip()
                        content = f"{PAY_MPESA_AGENT_PREFIX}{pay_order_id}"
                        msg_type = "text"

                    # ── "Pay with M-Pesa" on the checkout confirmation screen ──
                    # One tap confirms + creates the order AND triggers STK push.
                    elif btn_id == "checkout_confirm_pay":
                        from ..services.whatsapp_ordering_helpers import (
                            CONFIRM_PAY_AGENT_MARKER,
                        )
                        content = CONFIRM_PAY_AGENT_MARKER
                        msg_type = "text"

                    elif btn_id == "checkout_confirm_yes":
                        content = "YES"
                        msg_type = "text"

                    elif btn_id == "checkout_cancel":
                        content = "cancel"
                        msg_type = "text"

                    # ── "I've paid" on the manual payment prompt (no STK) ──
                    # Customer paid via Paybill/Till/Pochi/Send Money and taps to
                    # report it. The agent asks for the M-Pesa confirmation code.
                    elif btn_id.startswith("reported_paid:"):
                        from ..services.whatsapp_ordering_helpers import (
                            REPORTED_PAID_AGENT_PREFIX,
                        )
                        pay_order_id = btn_id.split(":", 1)[1].strip()
                        content = f"{REPORTED_PAID_AGENT_PREFIX}{pay_order_id}"
                        msg_type = "text"

                    # ── Staff ↔ AI assistant toggle buttons ──
                    elif btn_id in ("agent:human", "agent:staff"):
                        content = "I'd like to speak with a person, please."
                        msg_type = "text"
                    elif btn_id == "agent:ai":
                        content = "/bot"
                        msg_type = "text"

                    # ── Rent collection quick-reply buttons ──
                    elif btn_id.startswith("rent:"):
                        rent_action = btn_id.split(":", 1)[1] if ":" in btn_id else ""
                        rent_messages = {
                            "balance": "What's my rent balance?",
                            "pay": "I'd like to pay my rent",
                            "arrears": "What are my rent arrears?",
                        }
                        content = rent_messages.get(
                            rent_action,
                            title or "What's my rent balance?",
                        )
                        msg_type = "text"

                    # ── Welcome / menu quick-reply buttons ──
                    elif btn_id.startswith("menu:"):
                        menu_action = btn_id.split(":", 1)[1] if ":" in btn_id else ""
                        menu_messages = {
                            "browse": "I'd like to browse your catalog/products. Please show me what you have.",
                            "add_more": "I'd like to browse your catalog/products and add more items to my cart.",
                            "cart": "view my cart",
                            "clear_cart": "clear cart",
                            "checkout": "checkout",
                            "orders": "I'd like to see my order history and status.",
                            "new_arrivals": "I'd like to see your new arrivals.",
                            "offers": "I'd like to see your special offers and discounts.",
                            "human": "I'd like to speak with a person, please.",
                            "reset": "reset",
                        }
                        content = menu_messages.get(
                            menu_action,
                            title or "Hello, I need help with my order.",
                        )
                        msg_type = "text"

                    # ── Cart remove list logic ──
                    elif btn_id.startswith("cart_rm:"):
                        product_ref = btn_id.split(":", 1)[1]
                        remove_label = title or product_ref
                        content = f"remove {remove_label}"
                        msg_type = "text"

                    # ── Catalog list picker (multi-product search) ──
                    elif btn_id.startswith("catalog_pick:"):
                        product_id = btn_id.split(":", 1)[1]
                        product_name = title or product_id
                        product_price = ""
                        price_val = 0.0
                        if product_id:
                            try:
                                from ..services.cache_service import cache_service

                                cached = cache_service.get(
                                    f"product_card:{phone_number_id}:{product_id}"
                                )
                                if cached and isinstance(cached, dict):
                                    product_name = cached.get("name", product_id)
                                    price_val = float(cached.get("price", 0) or 0)
                                    if price_val:
                                        product_price = f" (KES {price_val:,.0f})"
                            except Exception as cache_err:
                                logger.warning(
                                    "[WHATSAPP WEBHOOK] Catalog list cache lookup: %s",
                                    cache_err,
                                )
                        content = (
                            f"I want to add {product_name}{product_price} to my cart. "
                            f"Please show my cart and help me complete the order."
                        )
                        pending_cart_item = {
                            "id": product_id or product_name,
                            "name": product_name,
                            "price": price_val,
                        }
                        msg_type = "text"

                    # ── Parse product card button clicks ──
                    # New format: cart:{product_id} / details:{product_id}
                    # Legacy: cart:Chicken Stew:400
                    elif btn_id.startswith("cart:") or btn_id.startswith("details:"):
                        from ..services.whatsapp_ordering_helpers import parse_product_button_id

                        is_add_to_cart = btn_id.startswith("cart:")
                        _action, product_id = parse_product_button_id(btn_id)
                        product_name = None
                        product_price = ""
                        price_val = 0.0
                        cache_key_id = product_id

                        if product_id:
                            try:
                                from ..services.cache_service import cache_service
                                cached = cache_service.get(
                                    f"product_card:{phone_number_id}:{product_id}"
                                )
                                if cached and isinstance(cached, dict):
                                    product_name = cached.get("name", product_id)
                                    price_val = float(cached.get("price", 0) or 0)
                                    if price_val:
                                        product_price = f" (KES {price_val:,.0f})"
                            except Exception as cache_err:
                                logger.warning(
                                    f"[WHATSAPP WEBHOOK] Product cache lookup failed: {cache_err}"
                                )
                            if not product_name:
                                product_name = product_id
                        else:
                            # Legacy name:price format
                            parts = btn_id.split(":", 2)
                            product_name = parts[1] if len(parts) >= 2 else None
                            if len(parts) >= 3:
                                try:
                                    price_val = float(parts[2])
                                    product_price = f" (KES {price_val:,.0f})"
                                except (ValueError, TypeError):
                                    pass
                            cache_key_id = product_name

                        if product_name:
                            if is_add_to_cart:
                                content = (
                                    f"I want to add {product_name}{product_price} to my cart. "
                                    f"Please show my cart and help me complete the order."
                                )
                                pending_cart_item = {
                                    "id": cache_key_id or product_name,
                                    "name": product_name,
                                    "unit_price": price_val,
                                    "quantity": 1,
                                }
                            else:
                                content = (
                                    f"I want to see more details about {product_name}{product_price}. "
                                    f"Please show me the full description, availability, and options."
                                )
                        else:
                            content = f"{title}" if title else f"Button clicked: {btn_id}"
                        msg_type = "text"

                    elif btn_id.startswith("add_to_cart_") or btn_id.startswith("view_details_"):
                        # Old format — try Redis cache for product name
                        is_add_to_cart = btn_id.startswith("add_to_cart_")
                        product_id = btn_id.replace("add_to_cart_", "").replace("view_details_", "")
                        product_name = product_id  # fallback to opaque ID
                        product_price = ""
                        legacy_price = 0.0
                        try:
                            from ..services.cache_service import cache_service
                            cached = cache_service.get(f"product_card:{phone_number_id}:{product_id}")
                            if cached and isinstance(cached, dict):
                                product_name = cached.get("name", product_id)
                                legacy_price = float(cached.get("price", 0) or 0)
                                currency = cached.get("currency", "KES")
                                if legacy_price:
                                    product_price = f" ({currency} {legacy_price:,.0f})"
                        except Exception as cache_err:
                            logger.warning(f"[WHATSAPP WEBHOOK] Product cache lookup failed: {cache_err}")

                        if is_add_to_cart:
                            content = (
                                f"I want to add {product_name}{product_price} to my cart. "
                                f"Please show my cart and help me complete the order."
                            )
                            pending_cart_item = {
                                "id": product_id or product_name,
                                "name": product_name,
                                "unit_price": legacy_price,
                                "quantity": 1,
                            }
                        else:
                            content = (
                                f"I want to see more details about {product_name}{product_price}. "
                                f"Please show me the full description, availability, and options."
                            )
                        msg_type = "text"

                    else:
                        # Generic interactive button
                        content = f"{title}" if title else f"Interaction: {btn_id}"
                        msg_type = "text"
            
            logger.info(f"[WHATSAPP WEBHOOK] Message from {from_number}: {content[:50]}...")
            
            # Find the user who owns this phone number ID
            # Look up by their WhatsApp connection config
            result = await db.execute(
                select(Connection).filter(
                    Connection.platform == "whatsapp",
                    Connection.status == "active"
                )
            )
            connections = result.scalars().all()
            
            logger.info(f"[WHATSAPP WEBHOOK] Found {len(connections)} active WhatsApp connection(s)")
            for c in connections:
                # Never log the full config — it contains the WhatsApp access token.
                _cfg = c.config or {}
                logger.info(
                    "[WHATSAPP WEBHOOK] Connection %s: user_id=%s, phone_number_id=%s, waba_id=%s, phone_status=%s",
                    c.id,
                    c.user_id,
                    _cfg.get("phone_number_id"),
                    _cfg.get("waba_id"),
                    _cfg.get("phone_status"),
                )
            
            owner_user_id = None
            for conn in connections:
                config = conn.config or {}
                if config.get("phone_number_id") == phone_number_id:
                    owner_user_id = conn.user_id
                    break
            
            if not owner_user_id:
                log_event(
                    level=_logging.ERROR,
                    event_type="CONNECTION_LOOKUP",
                    status="failed",
                    message=f"No connection found for phone_number_id={phone_number_id}",
                    payload={"phone_number_id": phone_number_id}
                )
                logger.error(
                    f"[WHATSAPP WEBHOOK] No connection found for phone_number_id={phone_number_id}. "
                    f"Checked {len(connections)} active connection(s). Message from {from_number} will be skipped. "
                    f"Ensure the customer's connection config has the correct phone_number_id."
                )
                continue
                
            log_event(
                level=_logging.INFO,
                event_type="CONNECTION_LOOKUP",
                status="success",
                message=f"Found connection for user {owner_user_id}",
                customer_id=str(owner_user_id)
            )

            from ..observability.tracer import set_customer_id
            set_customer_id(str(owner_user_id))

            # ── RLS: set tenant context now that we know who owns this message ──
            from ..database import set_tenant_context
            await set_tenant_context(db, owner_user_id)
            
            # Find or create contact
            contact = await get_or_create_contact(
                db, owner_user_id, from_number, profile_name
            )

            if msg_type == "text":
                from ..services.whatsapp_inbox_helpers import (
                    OPT_IN_KEYWORDS,
                    OPT_OUT_KEYWORDS,
                    record_csat_score,
                )

                normalized = (content or "").strip().lower()
                if normalized in OPT_OUT_KEYWORDS:
                    contact.opted_out = True
                    contact.opted_out_at = datetime.utcnow()
                elif normalized in OPT_IN_KEYWORDS:
                    contact.opted_out = False
                    contact.opted_out_at = None
                elif (contact.metadata_ or {}).get("csat_pending") and normalized.isdigit():
                    score = int(normalized)
                    if 1 <= score <= 5:
                        record_csat_score(contact, score)
            
            # Save the message
            message = WhatsAppMessage(
                user_id=owner_user_id,
                contact_id=contact.id,
                direction=WhatsAppMessageDirection.INCOMING,
                message_type=msg_type,
                content=content,
                media_url=media_url,
                media_mime_type=media_mime_type,
                whatsapp_message_id=msg_id,
                status=WhatsAppMessageStatus.DELIVERED
            )
            db.add(message)
            
            log_event(
                level=_logging.INFO,
                event_type="MESSAGE_SAVED",
                message=f"Saved incoming message {msg_id}",
                customer_id=str(owner_user_id),
                payload={"msg_type": msg_type}
            )
            
            # Update contact's last message timestamp and count
            contact.last_message_at = datetime.utcnow()
            contact.message_count = (contact.message_count or 0) + 1
            contact.unread_count = (contact.unread_count or 0) + 1
            try:
                from ..services.whatsapp_compliance_service import WhatsAppComplianceService
                await WhatsAppComplianceService.touch_inbound_customer_message(contact, db)
            except Exception:
                pass
            if not contact.first_message_at:
                contact.first_message_at = datetime.utcnow()
            if (contact.status or "open") == "open" and not contact.first_inbound_at:
                contact.first_inbound_at = datetime.utcnow()

            from ..services.whatsapp_inbox_settings import maybe_auto_assign_contact
            await maybe_auto_assign_contact(db, owner_user_id, contact)
            
            await db.commit()
            
            logger.info(f"[WHATSAPP WEBHOOK] Saved message {msg_id} from {from_number}")

            try:
                from ..services.whatsapp_inbox_events import emit_to_org_members
                payload = {
                    "contact_id": str(contact.id),
                    "message_id": str(message.id),
                    "direction": "incoming",
                }
                await emit_to_org_members(
                    owner_user_id,
                    "whatsapp_new_message",
                    payload,
                    db=db,
                )
                await emit_to_org_members(
                    owner_user_id,
                    "whatsapp_contact_updated",
                    {"contact_id": str(contact.id)},
                    db=db,
                )
            except Exception:
                pass

            if pending_cart_item:
                try:
                    from ..services.conversation_context_manager import (
                        context_manager,
                        _build_session_key,
                    )
                    sk = _build_session_key("whatsapp", str(owner_user_id), from_number)
                    await context_manager.add_cart_item(sk, pending_cart_item)
                except Exception as cart_err:
                    logger.warning(f"[WHATSAPP WEBHOOK] Cart update failed: {cart_err}")

            if pending_delivery_location:
                try:
                    from ..services.conversation_context_manager import (
                        context_manager,
                        _build_session_key,
                    )

                    sk = _build_session_key(
                        "whatsapp", str(owner_user_id), from_number
                    )
                    await context_manager.set_delivery_location(
                        sk, pending_delivery_location
                    )
                except Exception as loc_err:
                    logger.warning(
                        f"[WHATSAPP WEBHOOK] Delivery location save failed: {loc_err}"
                    )

            # Trigger processing
            if background_tasks:
                background_tasks.add_task(
                    background_process_message,
                    owner_user_id,
                    contact.id,
                    message.id,
                    False,
                    lease_owner,
                )
            else:
                # If no background_tasks (e.g. running inside Celery), await directly
                await background_process_message(
                    owner_user_id,
                    contact.id,
                    message.id,
                    False,
                    lease_owner,
                )
            
        except Exception as e:
            logger.error(f"[WHATSAPP WEBHOOK] Error processing message: {e}")
            continue

async def background_process_message(
    user_id: uuid.UUID,
    contact_id: uuid.UUID,
    message_id: uuid.UUID,
    already_claimed: bool = False,
    lease_owner: Optional[str] = None,
):
    """Process auto-reply and workflow triggers in the background with a fresh DB session."""
    session_maker = get_session_maker()
    meta_message_id = ""  # Meta's wam.xxx message ID, threaded to downstream ops
    conv_key_for_lease: Optional[str] = None
    fifo_owner_for_lease: Optional[str] = None
    lease_heartbeat_stop: Optional[asyncio.Event] = None
    lease_heartbeat_task = None
    fifo_lease_lost: Optional[asyncio.Event] = None
    async with session_maker() as db:
        try:
            # ── RLS: set tenant context for this background session ──
            from ..database import set_tenant_context
            await set_tenant_context(db, user_id)
            # Fetch contact and message freshly
            contact_res = await db.execute(select(WhatsAppContact).filter(WhatsAppContact.id == contact_id))
            contact = contact_res.scalar_one_or_none()
            
            message_res = await db.execute(select(WhatsAppMessage).filter(WhatsAppMessage.id == message_id))
            message = message_res.scalar_one_or_none()
            
            if not contact or not message:
                logger.error(f"[WHATSAPP WEBHOOK BG] Contact or message not found")
                return

            meta_message_id = message.whatsapp_message_id or ""
            fifo_gate_passed = False

            if meta_message_id:
                from ..services.whatsapp_conversation_fifo import (
                    DEFAULT_LEASE_TTL_SECONDS,
                    conversation_key,
                    evaluate_fifo_gate,
                    make_worker_owner,
                    renew_lease,
                    resolve_inbound_event_identity,
                )

                fallback_sender = (contact.phone_number or "").strip()
                fallback_phone = ""
                try:
                    from ..models import Connection

                    conn_res = await db.execute(
                        select(Connection).filter(
                            Connection.user_id == user_id,
                            Connection.platform == "whatsapp",
                            Connection.status == "active",
                        )
                    )
                    conn = conn_res.scalars().first()
                    if conn and conn.config:
                        fallback_phone = conn.config.get("phone_number_id") or ""
                except Exception:
                    pass

                auth_phone, auth_sender = await resolve_inbound_event_identity(
                    db,
                    user_id,
                    meta_message_id,
                    fallback_phone_number_id=fallback_phone,
                    fallback_sender_wa_id=fallback_sender,
                )
                fifo_owner_for_lease = lease_owner or make_worker_owner()
                gate = await evaluate_fifo_gate(
                    db,
                    user_id=user_id,
                    phone_number_id=auth_phone or fallback_phone,
                    sender_wa_id=auth_sender or fallback_sender,
                    wa_message_id=meta_message_id,
                    owner=fifo_owner_for_lease,
                )
                if not gate.proceed:
                    logger.info(
                        "[WHATSAPP WEBHOOK BG] FIFO defer %s (%s)",
                        meta_message_id,
                        gate.reason,
                    )
                    return
                fifo_gate_passed = True
                if auth_phone and auth_sender:
                    conv_key_for_lease = conversation_key(
                        user_id, auth_phone, auth_sender
                    )
                    from ..services.whatsapp_conversation_fifo import lease_heartbeat_loop

                    lease_heartbeat_stop = asyncio.Event()
                    fifo_lease_lost = asyncio.Event()
                    lease_heartbeat_task = asyncio.create_task(
                        lease_heartbeat_loop(
                            conv_key_for_lease,
                            fifo_owner_for_lease,
                            lease_heartbeat_stop,
                            fifo_lease_lost,
                        )
                    )

            # ── Idempotency Layer 2: two-phase claim prevents duplicate processing ──
            # Phase 1: INSERT with processing_status='started' (or skip if already
            # completed). The UNIQUE constraint on (user_id, whatsapp_message_id)
            # guarantees only one worker can claim a message, even under race.
            # Phase 2: After all side effects finish, mark_completed() transitions
            # the status to 'completed'. On error, mark_failed() allows retry.
            # Callers that already claimed (duplicate redelivery of a failed
            # wamid) must not claim again or the second claim looks in-progress
            # and this turn would no-op.
            if meta_message_id and not already_claimed:
                try:
                    from ..services.idempotency_service import idempotency_service, ClaimResult
                    claim = await idempotency_service.claim_message(
                        db,
                        user_id,
                        meta_message_id,
                        lease_owner=fifo_owner_for_lease,
                        fifo_gate_passed=fifo_gate_passed,
                    )
                    if claim == ClaimResult.ALREADY_COMPLETED:
                        logger.info(
                            "[WHATSAPP WEBHOOK BG] Idempotency guard: message "
                            "%s already completed — skipping",
                            meta_message_id,
                        )
                        return
                    if claim == ClaimResult.ALREADY_IN_PROGRESS:
                        logger.info(
                            "[WHATSAPP WEBHOOK BG] Idempotency guard: message "
                            "%s is being processed by another worker — skipping",
                            meta_message_id,
                        )
                        return
                    if claim in (ClaimResult.CLAIMED, ClaimResult.STALE_RETRY):
                        logger.info(
                            "[WHATSAPP WEBHOOK BG] Idempotency: claimed message %s (result=%s)",
                            meta_message_id, claim.value,
                        )
                        if conv_key_for_lease and fifo_owner_for_lease:
                            renewed = await renew_lease(
                                conv_key_for_lease,
                                fifo_owner_for_lease,
                                ttl_seconds=DEFAULT_LEASE_TTL_SECONDS,
                            )
                            if not renewed:
                                logger.warning(
                                    "[WHATSAPP WEBHOOK BG] FIFO lease lost after claim %s",
                                    meta_message_id,
                                )
                                if fifo_lease_lost is not None:
                                    fifo_lease_lost.set()
                                try:
                                    await idempotency_service.mark_failed(
                                        db, user_id, meta_message_id
                                    )
                                except Exception:
                                    pass
                                return
                except Exception as idemp_err:
                    # If the idempotency check itself fails (e.g. table doesn't
                    # exist yet during migration rollout), log and continue
                    # processing rather than dropping the message silently.
                    logger.warning(
                        "[WHATSAPP WEBHOOK BG] Idempotency check failed, "
                        "proceeding with processing: %s",
                        idemp_err,
                    )

            wa_config = None

            # Mark message as read and show typing indicator
            try:
                from ..models import Connection
                from sqlalchemy import and_
                conn_res = await db.execute(
                    select(Connection).where(
                        and_(
                            Connection.user_id == user_id,
                            Connection.platform == "whatsapp",
                            Connection.status == "active"
                        )
                    )
                )
                connection = conn_res.scalar_one_or_none()
                if not connection:
                    logger.warning(f"[WHATSAPP WEBHOOK BG] No active WhatsApp connection found for user {user_id}")
                wa_config = connection.config if connection else None
                if wa_config:
                    logger.info(f"[WHATSAPP WEBHOOK BG] Found connection config, phone_id: {wa_config.get('phone_number_id')}")

                if message.whatsapp_message_id:
                    from ..services.whatsapp_service import WhatsAppService
                    wa_svc = WhatsAppService()
                    await wa_svc.mark_message_read(
                        message.whatsapp_message_id,
                        show_typing=True,
                        to_number=contact.phone_number,
                        config=wa_config
                    )
            except Exception as e:
                logger.error(f"[WHATSAPP WEBHOOK BG] Failed to send typing indicator: {e}")

            # Transcribe inbound voice notes so they flow through the normal
            # text ordering pipeline (the agent reads message.content).
            if message.message_type == "audio" and message.media_url and not (message.content or "").strip():
                try:
                    from ..services.whatsapp_service import WhatsAppService
                    from ..services.voice_transcription_service import voice_transcription_service

                    if voice_transcription_service.enabled:
                        dl = await WhatsAppService().download_media(
                            message.media_url, config=wa_config
                        )
                        if dl.get("success"):
                            tr = await voice_transcription_service.transcribe(
                                dl["content"],
                                dl.get("mime_type") or message.media_mime_type or "audio/ogg",
                            )
                            if tr.get("success") and tr.get("text"):
                                message.content = tr["text"]
                                # Persist detected language for the agent to honor
                                detected_lang = tr.get("language") or ""
                                if detected_lang:
                                    try:
                                        from ..services.conversation_context_manager import (
                                            context_manager,
                                            _build_session_key,
                                        )
                                        sk = _build_session_key(
                                            "whatsapp", str(user_id), contact.phone_number
                                        )
                                        await context_manager.set_preferred_language(
                                            sk, detected_lang
                                        )
                                    except Exception as lang_err:
                                        logger.warning(f"[WHATSAPP WEBHOOK BG] voice language save failed: {lang_err}")
                                await db.commit()
                                logger.info(f"[WHATSAPP WEBHOOK BG] Transcribed voice note ({detected_lang or 'unknown'})")
                            else:
                                logger.warning(f"[WHATSAPP WEBHOOK BG] Voice transcription empty/failed: {tr.get('error')}")
                        else:
                            logger.warning(f"[WHATSAPP WEBHOOK BG] Voice media download failed: {dl.get('error')}")
                    else:
                        logger.info("[WHATSAPP WEBHOOK BG] Voice transcription disabled (no OPENAI_API_KEY)")
                except Exception as voice_err:
                    logger.error(f"[WHATSAPP WEBHOOK BG] Voice note handling error: {voice_err}")

                # If we still have no transcript, give the agent something actionable
                # so it can politely ask the customer to retry or type their request.
                if not (message.content or "").strip():
                    message.content = (
                        "[The customer sent a voice note that could not be transcribed. "
                        "Politely ask them to send it again or type their request.]"
                    )
                    try:
                        await db.commit()
                    except Exception:
                        pass

            # Per-sender rate limit
            try:
                from ..services.cache_service import cache_service
                from ..services.whatsapp_ordering_helpers import (
                    check_whatsapp_rate_limit,
                    rate_limit_message,
                )
                limit = getattr(settings, "WHATSAPP_WEBHOOK_RATE_LIMIT", 15)
                window = getattr(settings, "WHATSAPP_WEBHOOK_RATE_WINDOW", 60)
                allowed, count = check_whatsapp_rate_limit(
                    cache_service.redis_client,
                    str(user_id),
                    contact.phone_number,
                    limit=limit,
                    window_seconds=window,
                )
                if not allowed:
                    logger.warning(
                        f"[WHATSAPP WEBHOOK BG] Rate limit exceeded for {contact.phone_number} ({count})"
                    )
                    if wa_config:
                        from ..services.whatsapp_service import WhatsAppService
                        biz_phone = (wa_config or {}).get("business_phone", "")
                        await WhatsAppService().send_message(
                            contact.phone_number,
                            rate_limit_message(biz_phone),
                            config=wa_config,
                        )
                    if meta_message_id:
                        try:
                            from ..services.idempotency_service import idempotency_service
                            await idempotency_service.mark_completed(
                                db,
                                user_id,
                                meta_message_id,
                                processing_result="rate_limited",
                            )
                        except Exception as rate_done_err:
                            logger.warning(
                                "[WHATSAPP WEBHOOK BG] rate-limit finalize failed: %s",
                                rate_done_err,
                            )
                    return
            except Exception as e:
                logger.error(f"[WHATSAPP WEBHOOK BG] Rate limit check error: {e}")

            if fifo_lease_lost is not None and fifo_lease_lost.is_set():
                logger.warning(
                    "[WHATSAPP WEBHOOK BG] FIFO lease lost mid-turn — stopping %s",
                    meta_message_id,
                )
                if meta_message_id:
                    try:
                        from ..services.idempotency_service import idempotency_service
                        await idempotency_service.mark_failed(
                            db, user_id, meta_message_id
                        )
                    except Exception:
                        pass
                return

            has_agent_workflow = False
            try:
                from ..services.whatsapp_workflow_trigger import WhatsAppWorkflowTrigger
                has_agent_workflow = await WhatsAppWorkflowTrigger.has_active_conversational_agent(
                    user_id, db
                )
            except Exception as e:
                logger.warning(f"[WHATSAPP WEBHOOK BG] Agent workflow check failed: {e}")

            from ..services.whatsapp_conversation_fifo import (
                FifoLeaseLost,
                run_until_lease_lost,
            )

            # Skip auto-reply when a conversational ordering workflow is active.
            # Side effects race the lease heartbeat so a renew failure cancels them.
            lease_aborted = False
            if not has_agent_workflow:
                try:
                    from ..services.whatsapp_auto_reply import auto_reply_engine
                    await run_until_lease_lost(
                        auto_reply_engine.process_incoming_message(
                            db, user_id, contact, message
                        ),
                        fifo_lease_lost,
                    )
                except FifoLeaseLost:
                    lease_aborted = True
                except Exception as e:
                    logger.error(f"[WHATSAPP WEBHOOK BG] Auto-reply error: {e}")
            else:
                logger.info(
                    "[WHATSAPP WEBHOOK BG] Skipping auto-reply — conversational agent workflow active"
                )

            # Trigger workflow automation (always — cart commands handled inside agent).
            # A failed turn stays reprocessable. Do not mark the wamid completed.
            # The heartbeat keeps renewing during this call; renew failure cancels it.
            workflow_failed = False
            if not lease_aborted:
                try:
                    from ..services.whatsapp_workflow_trigger import WhatsAppWorkflowTrigger
                    await run_until_lease_lost(
                        WhatsAppWorkflowTrigger.on_message_received(
                            user_id, contact, message
                        ),
                        fifo_lease_lost,
                    )
                except FifoLeaseLost:
                    lease_aborted = True
                except Exception as e:
                    logger.error(f"[WHATSAPP WEBHOOK BG] Workflow trigger error: {e}")
                    workflow_failed = True

            if lease_aborted:
                logger.warning(
                    "[WHATSAPP WEBHOOK BG] FIFO lease lost during turn — stopping %s",
                    meta_message_id,
                )
                if meta_message_id:
                    try:
                        from ..services.idempotency_service import idempotency_service
                        await idempotency_service.mark_failed(
                            db, user_id, meta_message_id
                        )
                    except Exception:
                        pass
                return

            # ── Idempotency Phase 2: completed only when the turn finished ──
            if meta_message_id:
                try:
                    from ..services.idempotency_service import idempotency_service
                    if workflow_failed:
                        await idempotency_service.mark_failed(
                            db, user_id, meta_message_id
                        )
                    else:
                        await idempotency_service.mark_completed(
                            db, user_id, meta_message_id
                        )
                except Exception as mc_err:
                    logger.warning(
                        "[WHATSAPP WEBHOOK BG] idempotency finalize failed (non-fatal): %s",
                        mc_err,
                    )

        except Exception as e:
            logger.error(f"[WHATSAPP WEBHOOK BG] Error in background processing: {e}")
            # ── Idempotency: mark as failed so the message can be retried ──
            if meta_message_id:
                try:
                    from ..services.idempotency_service import idempotency_service
                    await idempotency_service.mark_failed(
                        db, user_id, meta_message_id
                    )
                except Exception:
                    pass
        finally:
            if lease_heartbeat_stop is not None:
                lease_heartbeat_stop.set()
            if lease_heartbeat_task is not None:
                lease_heartbeat_task.cancel()
                try:
                    await lease_heartbeat_task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    pass
            if conv_key_for_lease and fifo_owner_for_lease:
                from ..services.whatsapp_conversation_fifo import release_lease

                await release_lease(conv_key_for_lease, fifo_owner_for_lease)


async def _update_broadcast_recipient_status(
    db: AsyncSession,
    whatsapp_message_id: str,
    status_value: str,
) -> None:
    """Update broadcast recipient and campaign counters from webhook status."""
    if not whatsapp_message_id:
        return

    result = await db.execute(
        select(WhatsAppBroadcastRecipient)
        .where(WhatsAppBroadcastRecipient.whatsapp_message_id == whatsapp_message_id)
        .options(selectinload(WhatsAppBroadcastRecipient.broadcast))
    )
    recipient = result.scalar_one_or_none()
    if not recipient or not recipient.broadcast:
        return

    broadcast = recipient.broadcast
    now = datetime.utcnow()

    if status_value == "delivered" and recipient.status == "sent":
        recipient.status = "delivered"
        recipient.delivered_at = now
        broadcast.delivered_count = (broadcast.delivered_count or 0) + 1
    elif status_value == "read":
        if recipient.status == "sent":
            broadcast.delivered_count = (broadcast.delivered_count or 0) + 1
            recipient.delivered_at = now
        if recipient.status != "read":
            recipient.status = "read"
            recipient.read_at = now
            broadcast.read_count = (broadcast.read_count or 0) + 1
    elif status_value == "failed" and recipient.status not in ("failed",):
        recipient.status = "failed"
        broadcast.failed_count = (broadcast.failed_count or 0) + 1


async def process_status_updates(value: dict, db: AsyncSession):
    """Process message status updates (sent, delivered, read)."""
    
    statuses = value.get("statuses", [])
    
    for status in statuses:
        try:
            msg_id = status.get("id")
            status_value = status.get("status")  # sent, delivered, read, failed
            timestamp = status.get("timestamp")
            
            logger.info(f"[WHATSAPP WEBHOOK] Status update: {msg_id} -> {status_value}")
            
            # Map status to our enum
            status_map = {
                "sent": WhatsAppMessageStatus.SENT,
                "delivered": WhatsAppMessageStatus.DELIVERED,
                "read": WhatsAppMessageStatus.READ,
                "failed": WhatsAppMessageStatus.FAILED
            }
            
            new_status = status_map.get(status_value)
            if not new_status:
                continue
            
            # Update the message status
            result = await db.execute(
                select(WhatsAppMessage).filter(
                    WhatsAppMessage.whatsapp_message_id == msg_id
                )
            )
            message = result.scalar_one_or_none()
            
            if message:
                message.status = new_status
                if status_value == "delivered":
                    message.delivered_at = datetime.utcnow()
                elif status_value == "read":
                    message.read_at = datetime.utcnow()
                elif status_value == "failed":
                    errors = status.get("errors", [])
                    if errors:
                        message.error_message = errors[0].get("message", "Unknown error")

                await _update_broadcast_recipient_status(db, msg_id, status_value)
                await db.commit()
                logger.info(f"[WHATSAPP WEBHOOK] Updated message {msg_id} status to {status_value}")
            
        except Exception as e:
            logger.error(f"[WHATSAPP WEBHOOK] Error processing status update: {e}")
            continue


async def get_or_create_contact(
    db: AsyncSession,
    user_id: uuid.UUID,
    phone_number: str,
    profile_name: str = None
) -> WhatsAppContact:
    """Get existing contact or create a new one."""
    
    # Clean phone number
    phone_number = phone_number.replace("+", "").replace(" ", "").replace("-", "")
    
    # Try to find existing contact
    result = await db.execute(
        select(WhatsAppContact).filter(
            WhatsAppContact.user_id == user_id,
            WhatsAppContact.phone_number == phone_number
        )
    )
    contact = result.scalar_one_or_none()
    
    if contact:
        # Update profile name if we have a new one
        if profile_name and not contact.profile_name:
            contact.profile_name = profile_name
            await db.commit()
        return contact
    
    # Create new contact
    contact = WhatsAppContact(
        user_id=user_id,
        phone_number=phone_number,
        profile_name=profile_name,
        name=profile_name,  # Use profile name as initial name
        tags=[],
        message_count=0
    )
    db.add(contact)
    await db.commit()
    
    logger.info(f"[WHATSAPP WEBHOOK] Created new contact: {phone_number} for user {user_id}")
    
    return contact
