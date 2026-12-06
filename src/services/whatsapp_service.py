"""
WhatsApp Service for integrating with WhatsApp Business API.
"""

import logging
import os
from typing import Any, Dict, List, Optional

import aiohttp

from ..config import settings

logger = logging.getLogger(__name__)


def _cfg_token(config: Optional[Dict[str, Any]]) -> Optional[str]:
    """Resolve access_token from connection config (supports encrypted-at-rest values)."""
    if not config:
        return None
    from ..utils.secret_encryption import decrypt_value
    return decrypt_value(config.get("access_token"))


class WhatsAppService:
    """Service for WhatsApp Business API integration."""

    def __init__(self):
        self._initialized = False

    def _get_credentials(self):
        """Get fresh credentials from settings."""
        from ..config import settings
        return {
            "base_url": settings.WHATSAPP_BASE_URL or "https://graph.facebook.com/v22.0",
            "phone_number_id": settings.WHATSAPP_PHONE_NUMBER_ID,
            "business_account_id": settings.WHATSAPP_BUSINESS_ACCOUNT_ID,
            "access_token": settings.WHATSAPP_TOKEN
        }

    async def initialize(self):
        """Initialize the WhatsApp service."""
        if not self._initialized:
            credentials = self._get_credentials()
            if not credentials["phone_number_id"] or not credentials["access_token"]:
                logger.warning("WhatsApp credentials not configured")
            else:
                logger.info("WhatsApp service initialized")
            self._initialized = True

    async def send_message(
        self,
        to_number: str,
        message: str,
        message_type: str = "text",
        config: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Send a message via WhatsApp."""
        try:
            # Get fresh credentials
            credentials = self._get_credentials()

            # Use provided config or fresh credentials
            if config:
                phone_number_id = config.get("phone_number_id")
                access_token = _cfg_token(config)
                base_url = config.get("base_url", credentials["base_url"])
                business_account_id = config.get(
                    "business_account_id", credentials["business_account_id"])
            else:
                phone_number_id = credentials["phone_number_id"]
                access_token = credentials["access_token"]
                base_url = credentials["base_url"]
                business_account_id = credentials["business_account_id"]

            if not phone_number_id or not access_token:
                return {
                    "success": False,
                    "error": "WhatsApp credentials not configured"
                }

            # Debug logging
            logger.info(f"WhatsApp Debug - Phone Number ID: {phone_number_id}")
            logger.info(
                f"WhatsApp Debug - Access Token Preview: {access_token[:20] if access_token else 'None'}...")
            logger.info(f"WhatsApp Debug - Base URL: {base_url}")

            # Format phone number (remove + and add country code if needed)
            formatted_number = self._format_phone_number(to_number)
            logger.info(
                f"WhatsApp Debug - Formatted Number: {formatted_number}")

            url = f"{base_url}/{phone_number_id}/messages"
            headers = {
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json"
            }

            payload = {
                "messaging_product": "whatsapp",
                "to": formatted_number,
                "type": "text",
                "text": {
                    "body": message,
                    "preview_url": True
                }
            }

            async with aiohttp.ClientSession() as session:
                # Log the request details for debugging.
                # Never log `headers` — it contains the Bearer access token.
                logger.info(f"WhatsApp API Request - URL: {url}")
                logger.info(f"WhatsApp API Request - Payload: {payload}")

                async with session.post(url, json=payload, headers=headers) as response:
                    result = await response.json()
                    logger.info(
                        f"WhatsApp API Response - Status: {response.status}")
                    logger.info(f"WhatsApp API Response - Result: {result}")

                    if response.status == 200:
                        from ..observability.logger import log_event
                        import logging as _logging
                        log_event(
                            level=_logging.INFO,
                            event_type="WA_API_SEND",
                            message=f"Sent WhatsApp message to {formatted_number}",
                            payload={"to_number": formatted_number, "message_id": result.get("messages", [{}])[0].get("id")}
                        )
                        return {
                            "success": True,
                            "message_id": result.get("messages", [{}])[0].get("id"),
                            "result": f"Message sent to {formatted_number}",
                        }
                    else:
                        from ..observability.logger import log_event
                        import logging as _logging
                        log_event(
                            level=_logging.ERROR,
                            event_type="WA_API_SEND_ERROR",
                            status="failed",
                            message=f"WhatsApp API error: {result.get('error', {}).get('message', 'Unknown error')}",
                            payload={"to_number": formatted_number, "status_code": response.status}
                        )
                        return {
                            "success": False,
                            "error": f"WhatsApp API error: {result.get('error', {}).get('message', 'Unknown error')}",
                            "debug_info": {
                                "url": url,
                                "phone_number_id": phone_number_id,
                                "payload": payload,
                                "response": result
                            }
                        }

        except Exception as e:
            from ..observability.logger import log_event
            import logging as _logging
            log_event(
                level=_logging.ERROR,
                event_type="WA_API_SEND_ERROR",
                status="failed",
                message=f"Exception sending WhatsApp message: {str(e)}",
                error_message=str(e)
            )
            logger.error(f"Error sending WhatsApp message: {str(e)}")
            return {
                "success": False,
                "error": str(e)
            }

    async def send_media_message(
        self,
        to_number: str,
        media_url: str,
        media_type: str = "image",
        caption: Optional[str] = None,
        config: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Send a media message (image, document, video, audio) via WhatsApp."""
        try:
            credentials = self._get_credentials()

            if config:
                phone_number_id = config.get("phone_number_id")
                access_token = _cfg_token(config)
                base_url = config.get("base_url", credentials["base_url"])
            else:
                phone_number_id = credentials["phone_number_id"]
                access_token = credentials["access_token"]
                base_url = credentials["base_url"]

            if not phone_number_id or not access_token:
                return {"success": False, "error": "WhatsApp credentials not configured"}

            formatted_number = self._format_phone_number(to_number)
            url = f"{base_url}/{phone_number_id}/messages"
            headers = {
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json"
            }

            # Build media payload per WhatsApp Cloud API spec
            media_object: Dict[str, Any] = {"link": media_url}
            if caption and media_type in ("image", "video", "document"):
                media_object["caption"] = caption
            if media_type == "document":
                media_object["filename"] = media_url.split("/")[-1]

            payload = {
                "messaging_product": "whatsapp",
                "to": formatted_number,
                "type": media_type,
                media_type: media_object
            }

            async with aiohttp.ClientSession() as session:
                async with session.post(url, json=payload, headers=headers) as response:
                    result = await response.json()
                    if response.status == 200:
                        return {
                            "success": True,
                            "message_id": result.get("messages", [{}])[0].get("id"),
                            "result": f"Media message sent to {formatted_number}",
                        }
                    else:
                        return {
                            "success": False,
                            "error": f"WhatsApp API error: {result.get('error', {}).get('message', 'Unknown error')}"
                        }

        except Exception as e:
            logger.error(f"Error sending WhatsApp media message: {str(e)}")
            return {"success": False, "error": str(e)}

    async def mark_message_read(
        self,
        message_id: str,
        show_typing: bool = False,
        to_number: Optional[str] = None,
        config: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Mark a message as read and optionally show a typing indicator.

        Per WhatsApp Cloud API docs, the typing indicator is included
        directly in the read-receipt payload — NOT as a separate message.
        The indicator auto-dismisses after 25 seconds or when a reply
        is sent, whichever comes first.
        """
        try:
            credentials = self._get_credentials()
            
            if config:
                phone_number_id = config.get("phone_number_id")
                access_token = _cfg_token(config)
                base_url = config.get("base_url", credentials["base_url"])
            else:
                phone_number_id = credentials["phone_number_id"]
                access_token = credentials["access_token"]
                base_url = credentials["base_url"]
                
            if not phone_number_id or not access_token:
                return {"success": False, "error": "WhatsApp credentials not configured"}
                
            url = f"{base_url}/{phone_number_id}/messages"
            headers = {
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json"
            }
            
            # Build read receipt payload
            read_payload = {
                "messaging_product": "whatsapp",
                "status": "read",
                "message_id": message_id
            }

            # Include typing indicator in the SAME read-receipt request
            # (WhatsApp Cloud API requires this — it's not a separate message type)
            if show_typing:
                read_payload["typing_indicator"] = {
                    "type": "text"
                }
                logger.info(f"[WA_SERVICE] Sending read receipt + typing indicator for message {message_id}")
            
            async with aiohttp.ClientSession() as session:
                async with session.post(url, json=read_payload, headers=headers) as response:
                    result = await response.json()
                    if response.status != 200:
                        from ..observability.logger import log_event
                        import logging as _logging
                        log_event(
                            level=_logging.ERROR,
                            event_type="WA_API_READ_RECEIPT_ERROR",
                            status="failed",
                            message=f"Failed to mark as read: {result.get('error', {}).get('message', 'Unknown error')}",
                            payload={"message_id": message_id, "status_code": response.status}
                        )
                        logger.warning(f"[WA_SERVICE] Failed to mark as read / send typing: {result}")
                    else:
                        from ..observability.logger import log_event
                        import logging as _logging
                        log_event(
                            level=_logging.INFO,
                            event_type="WA_API_READ_RECEIPT",
                            message=f"Read receipt sent for message {message_id}",
                            payload={"message_id": message_id, "show_typing": show_typing}
                        )
                        if show_typing:
                            logger.info(f"[WA_SERVICE] Read receipt + typing indicator sent successfully")

            return {"success": True, "result": "Read receipt sent"}
                
        except Exception as e:
            from ..observability.logger import log_event
            import logging as _logging
            log_event(
                level=_logging.ERROR,
                event_type="WA_API_READ_RECEIPT_ERROR",
                status="failed",
                message=f"Exception marking message read: {str(e)}",
                error_message=str(e)
            )
            logger.error(f"Error marking message read: {e}")
            return {"success": False, "error": str(e)}

    async def send_product_card(
        self,
        to_number: str,
        name: str,
        price: float,
        description: str,
        image_url: str,
        product_id: str,
        config: Optional[Dict[str, Any]] = None,
        primary_action_title: str = "Add to Cart",
        primary_action_id_prefix: str = "cart",
        *,
        body_text: Optional[str] = None,
        header_text: Optional[str] = None,
        footer_text: str = "",
    ) -> Dict[str, Any]:
        """Send a product card with interactive buttons."""
        try:
            credentials = self._get_credentials()
            
            if config:
                phone_number_id = config.get("phone_number_id")
                access_token = _cfg_token(config)
                base_url = config.get("base_url", credentials["base_url"])
            else:
                phone_number_id = credentials["phone_number_id"]
                access_token = credentials["access_token"]
                base_url = credentials["base_url"]
                
            if not phone_number_id or not access_token:
                return {"success": False, "error": "WhatsApp credentials not configured"}
                
            formatted_number = self._format_phone_number(to_number)
            url = f"{base_url}/{phone_number_id}/messages"
            headers = {
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json"
            }
            
            from .whatsapp_ordering_helpers import sanitize_product_button_id

            card_body = body_text
            if not card_body:
                card_body = f"*{name}*\nPrice: KES {price}\n\n{description}"
            if len(card_body) > 1024:
                card_body = card_body[:1021] + "..."

            pid = sanitize_product_button_id(str(product_id or name))
            safe_title = (primary_action_title or "Add to cart")[:20]
            details_title = "Details" if len("View Details") > 20 else "View Details"
            details_title = details_title[:20]

            interactive: Dict[str, Any] = {
                "type": "button",
                "body": {"text": card_body},
                "action": {
                    "buttons": [
                        {
                            "type": "reply",
                            "reply": {
                                "id": f"{primary_action_id_prefix}:{pid}"[:256],
                                "title": safe_title,
                            },
                        },
                        {
                            "type": "reply",
                            "reply": {
                                "id": f"details:{pid}"[:256],
                                "title": details_title,
                            },
                        },
                    ]
                },
            }
            if footer_text:
                interactive["footer"] = {"text": str(footer_text)[:60]}
            if image_url:
                interactive["header"] = {
                    "type": "image",
                    "image": {"link": image_url},
                }
            elif header_text:
                interactive["header"] = {
                    "type": "text",
                    "text": str(header_text)[:60],
                }

            payload = {
                "messaging_product": "whatsapp",
                "recipient_type": "individual",
                "to": formatted_number,
                "type": "interactive",
                "interactive": interactive,
            }
            
            async with aiohttp.ClientSession() as session:
                async with session.post(url, json=payload, headers=headers) as response:
                    result = await response.json()
                    if response.status == 200:
                        return {"success": True, "message_id": result.get("messages", [{}])[0].get("id")}
                    else:
                        logger.warning(f"Failed to send product card: {result}")
                        return {"success": False, "error": result}
                        
        except Exception as e:
            logger.error(f"Error sending product card: {e}")
            return {"success": False, "error": str(e)}

    async def send_order_card(
        self,
        to_number: str,
        order_id: str,
        status: str,
        date: str,
        total: str,
        items: str,
        is_cancellable: bool = True,
        is_unpaid: bool = False,
        config: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Send an order card with interactive action buttons.

        Renders order details as a WhatsApp interactive button message.
        Buttons are contextual:
        - Cancel Order: only shown if the order is in a cancellable status
        - Order Details: always shown
        Button IDs use the format 'cancel_order:{order_id}' for easy
        webhook parsing without requiring a cache lookup.
        """
        try:
            credentials = self._get_credentials()

            if config:
                phone_number_id = config.get("phone_number_id")
                access_token = _cfg_token(config)
                base_url = config.get("base_url", credentials["base_url"])
            else:
                phone_number_id = credentials["phone_number_id"]
                access_token = credentials["access_token"]
                base_url = credentials["base_url"]

            if not phone_number_id or not access_token:
                return {"success": False, "error": "WhatsApp credentials not configured"}

            formatted_number = self._format_phone_number(to_number)
            url = f"{base_url}/{phone_number_id}/messages"
            headers = {
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json"
            }

            # Status emoji mapping
            status_lower = status.strip().lower().replace(" ", "_")
            status_icon = {
                "pending": "🕐", "confirmed": "✅", "preparing": "👨‍🍳",
                "ready": "📦", "shipped": "🚚", "out_for_delivery": "🏍️",
                "delivered": "✅", "cancelled": "❌", "refunded": "💰",
            }.get(status_lower, "📋")

            status_display = status.replace("_", " ").title()

            from .whatsapp_ordering_presentation import format_order_card_body

            body_text = format_order_card_body(
                order_id=order_id,
                status=status,
                date=date,
                total=total,
                items=items,
            )

            # Build contextual buttons (max 3 per WhatsApp interactive message)
            buttons = []
            status_lower_unpaid = status_lower == "pending" and is_unpaid
            if status_lower_unpaid:
                buttons.append({
                    "type": "reply",
                    "reply": {
                        "id": f"pay_mpesa:{order_id}",
                        "title": "💳 Pay now"
                    }
                })
                buttons.append({
                    "type": "reply",
                    "reply": {
                        "id": f"pay_mpesa_other:{order_id}",
                        "title": "Other number"
                    }
                })
            if is_cancellable:
                buttons.append({
                    "type": "reply",
                    "reply": {
                        "id": f"cancel_order:{order_id}",
                        "title": "❌ Cancel Order"
                    }
                })
            if not status_lower_unpaid:
                buttons.append({
                    "type": "reply",
                    "reply": {
                        "id": f"order_details:{order_id}",
                        "title": "📋 Order Details"
                    }
                })

            payload = {
                "messaging_product": "whatsapp",
                "recipient_type": "individual",
                "to": formatted_number,
                "type": "interactive",
                "interactive": {
                    "type": "button",
                    "body": {
                        "text": body_text
                    },
                    "action": {
                        "buttons": buttons
                    }
                }
            }

            async with aiohttp.ClientSession() as session:
                async with session.post(url, json=payload, headers=headers) as response:
                    result = await response.json()
                    if response.status == 200:
                        return {"success": True, "message_id": result.get("messages", [{}])[0].get("id")}
                    else:
                        logger.warning(f"Failed to send order card: {result}")
                        return {"success": False, "error": result}

        except Exception as e:
            logger.error(f"Error sending order card: {e}")
            return {"success": False, "error": str(e)}

    async def send_template_message(
        self,
        to_number: str,
        template_name: str,
        language_code: str = "en_US",
        components: Optional[List[Dict]] = None,
        config: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Send a template message via WhatsApp."""
        try:
            # Get fresh credentials
            credentials = self._get_credentials()

            # Use provided config or fresh credentials
            if config:
                phone_number_id = config.get("phone_number_id")
                access_token = _cfg_token(config)
                base_url = config.get("base_url", credentials["base_url"])
                business_account_id = config.get(
                    "business_account_id", credentials["business_account_id"])
            else:
                phone_number_id = credentials["phone_number_id"]
                access_token = credentials["access_token"]
                base_url = credentials["base_url"]
                business_account_id = credentials["business_account_id"]

            if not phone_number_id or not access_token:
                return {
                    "success": False,
                    "error": "WhatsApp credentials not configured"
                }

            formatted_number = self._format_phone_number(to_number)

            url = f"{base_url}/{phone_number_id}/messages"
            headers = {
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json"
            }

            payload = {
                "messaging_product": "whatsapp",
                "to": formatted_number,
                "type": "template",
                "template": {
                    "name": template_name,
                    "language": {
                        "code": language_code
                    }
                }
            }

            if components:
                payload["template"]["components"] = components

            async with aiohttp.ClientSession() as session:
                async with session.post(url, json=payload, headers=headers) as response:
                    result = await response.json()

                    if response.status == 200:
                        return {
                            "success": True,
                            "message_id": result.get("messages", [{}])[0].get("id"),
                            "result": f"Template message sent to {formatted_number}"
                        }
                    else:
                        return {
                            "success": False,
                            "error": f"WhatsApp API error: {result.get('error', {}).get('message', 'Unknown error')}"
                        }

        except Exception as e:
            logger.error(f"Error sending WhatsApp template message: {str(e)}")
            return {
                "success": False,
                "error": str(e)
            }

    async def get_phone_number_info(self, config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Get information about the WhatsApp phone number."""
        try:
            # Get fresh credentials
            credentials = self._get_credentials()

            # Use provided config or fresh credentials
            if config:
                phone_number_id = config.get("phone_number_id")
                access_token = _cfg_token(config)
                base_url = config.get("base_url", credentials["base_url"])
            else:
                phone_number_id = credentials["phone_number_id"]
                access_token = credentials["access_token"]
                base_url = credentials["base_url"]

            if not phone_number_id or not access_token:
                return {
                    "success": False,
                    "error": "WhatsApp credentials not configured"
                }

            url = f"{base_url}/{phone_number_id}"
            headers = {
                "Authorization": f"Bearer {access_token}"
            }

            async with aiohttp.ClientSession() as session:
                async with session.get(url, headers=headers) as response:
                    result = await response.json()

                    if response.status == 200:
                        return {
                            "success": True,
                            "data": result
                        }
                    else:
                        return {
                            "success": False,
                            "error": f"WhatsApp API error: {result.get('error', {}).get('message', 'Unknown error')}"
                        }

        except Exception as e:
            logger.error(f"Error getting WhatsApp phone number info: {str(e)}")
            return {
                "success": False,
                "error": str(e)
            }

    async def send_media_message(
        self,
        to_number: str,
        media_url: str,
        media_type: str,
        caption: Optional[str] = None,
        config: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Send a media message via WhatsApp."""
        try:
            # Get fresh credentials
            credentials = self._get_credentials()

            # Use provided config or fresh credentials
            if config:
                phone_number_id = config.get("phone_number_id")
                access_token = _cfg_token(config)
                base_url = config.get("base_url", credentials["base_url"])
                business_account_id = config.get(
                    "business_account_id", credentials["business_account_id"])
            else:
                phone_number_id = credentials["phone_number_id"]
                access_token = credentials["access_token"]
                base_url = credentials["base_url"]
                business_account_id = credentials["business_account_id"]

            if not phone_number_id or not access_token:
                return {
                    "success": False,
                    "error": "WhatsApp credentials not configured"
                }

            formatted_number = self._format_phone_number(to_number)

            url = f"{base_url}/{phone_number_id}/messages"
            headers = {
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json"
            }

            payload = {
                "messaging_product": "whatsapp",
                "to": formatted_number,
                "type": media_type,
                media_type: {
                    "link": media_url
                }
            }

            if caption:
                payload[media_type]["caption"] = caption

            async with aiohttp.ClientSession() as session:
                async with session.post(url, json=payload, headers=headers) as response:
                    result = await response.json()

                    if response.status == 200:
                        return {
                            "success": True,
                            "message_id": result.get("messages", [{}])[0].get("id"),
                            "result": f"Media message sent to {formatted_number}"
                        }
                    else:
                        return {
                            "success": False,
                            "error": f"WhatsApp API error: {result.get('error', {}).get('message', 'Unknown error')}"
                        }

        except Exception as e:
            logger.error(f"Error sending WhatsApp media message: {str(e)}")
            return {
                "success": False,
                "error": str(e)
            }

    async def download_media(
        self, media_id: str, config: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """
        Download inbound media (e.g. a voice note) from Meta.

        Two steps: GET /{media-id} → returns a short-lived download URL, then
        GET that URL with the bearer token to fetch the binary content.
        """
        try:
            credentials = self._get_credentials()
            if config:
                access_token = _cfg_token(config)
                base_url = config.get("base_url", credentials["base_url"])
            else:
                access_token = credentials["access_token"]
                base_url = credentials["base_url"]

            if not access_token or not media_id:
                return {"success": False, "error": "Missing access token or media id"}

            headers = {"Authorization": f"Bearer {access_token}"}
            async with aiohttp.ClientSession() as session:
                meta_url = f"{base_url}/{media_id}"
                async with session.get(meta_url, headers=headers) as resp:
                    info = await resp.json()
                    if resp.status != 200 or not info.get("url"):
                        return {
                            "success": False,
                            "error": f"Media lookup failed: {info.get('error', {}).get('message', info)}",
                        }
                    download_url = info["url"]
                    mime_type = info.get("mime_type", "")

                # The CDN URL still requires the bearer token
                async with session.get(download_url, headers=headers) as media_resp:
                    if media_resp.status != 200:
                        return {"success": False, "error": f"Media download failed: HTTP {media_resp.status}"}
                    content = await media_resp.read()
                    return {"success": True, "content": content, "mime_type": mime_type}
        except Exception as e:
            logger.error(f"Error downloading WhatsApp media: {str(e)}")
            return {"success": False, "error": str(e)}

    async def upload_and_send_document(
        self,
        to_number: str,
        file_bytes: bytes,
        filename: str,
        mime_type: str = "application/pdf",
        caption: Optional[str] = None,
        config: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Upload a binary document to Meta and send it as a WhatsApp document
        message (by media id). Avoids the need to host the file publicly.
        """
        try:
            credentials = self._get_credentials()
            if config:
                phone_number_id = config.get("phone_number_id")
                access_token = _cfg_token(config)
                base_url = config.get("base_url", credentials["base_url"])
            else:
                phone_number_id = credentials["phone_number_id"]
                access_token = credentials["access_token"]
                base_url = credentials["base_url"]

            if not phone_number_id or not access_token:
                return {"success": False, "error": "WhatsApp credentials not configured"}

            formatted_number = self._format_phone_number(to_number)
            headers = {"Authorization": f"Bearer {access_token}"}

            # 1. Upload media → media id
            upload_url = f"{base_url}/{phone_number_id}/media"
            async with aiohttp.ClientSession() as session:
                form = aiohttp.FormData()
                form.add_field("messaging_product", "whatsapp")
                form.add_field("type", mime_type)
                form.add_field(
                    "file", file_bytes, filename=filename, content_type=mime_type
                )
                async with session.post(upload_url, data=form, headers=headers) as resp:
                    up = await resp.json()
                    if resp.status != 200 or not up.get("id"):
                        return {
                            "success": False,
                            "error": f"Media upload failed: {up.get('error', {}).get('message', up)}",
                        }
                    media_id = up["id"]

                # 2. Send document message by media id
                msg_url = f"{base_url}/{phone_number_id}/messages"
                doc_payload: Dict[str, Any] = {"id": media_id, "filename": filename}
                if caption:
                    doc_payload["caption"] = caption[:1024]
                payload = {
                    "messaging_product": "whatsapp",
                    "to": formatted_number,
                    "type": "document",
                    "document": doc_payload,
                }
                json_headers = {**headers, "Content-Type": "application/json"}
                async with session.post(msg_url, json=payload, headers=json_headers) as response:
                    result = await response.json()
                    if response.status == 200:
                        return {
                            "success": True,
                            "message_id": result.get("messages", [{}])[0].get("id"),
                            "media_id": media_id,
                        }
                    return {
                        "success": False,
                        "error": f"WhatsApp API error: {result.get('error', {}).get('message', 'Unknown error')}",
                    }
        except Exception as e:
            logger.error(f"Error uploading/sending WhatsApp document: {str(e)}")
            return {"success": False, "error": str(e)}

    async def send_location_message(
        self,
        to_number: str,
        latitude: str,
        longitude: str,
        name: Optional[str] = None,
        address: Optional[str] = None,
        config: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Send a location message via WhatsApp."""
        try:
            # Get fresh credentials
            credentials = self._get_credentials()

            # Use provided config or fresh credentials
            if config:
                phone_number_id = config.get("phone_number_id")
                access_token = _cfg_token(config)
                base_url = config.get("base_url", credentials["base_url"])
                business_account_id = config.get(
                    "business_account_id", credentials["business_account_id"])
            else:
                phone_number_id = credentials["phone_number_id"]
                access_token = credentials["access_token"]
                base_url = credentials["base_url"]
                business_account_id = credentials["business_account_id"]

            if not phone_number_id or not access_token:
                return {
                    "success": False,
                    "error": "WhatsApp credentials not configured"
                }

            formatted_number = self._format_phone_number(to_number)

            url = f"{base_url}/{phone_number_id}/messages"
            headers = {
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json"
            }

            payload = {
                "messaging_product": "whatsapp",
                "to": formatted_number,
                "type": "location",
                "location": {
                    "latitude": latitude,
                    "longitude": longitude
                }
            }

            if name:
                payload["location"]["name"] = name
            if address:
                payload["location"]["address"] = address

            async with aiohttp.ClientSession() as session:
                async with session.post(url, json=payload, headers=headers) as response:
                    result = await response.json()

                    if response.status == 200:
                        return {
                            "success": True,
                            "message_id": result.get("messages", [{}])[0].get("id"),
                            "result": f"Location message sent to {formatted_number}"
                        }
                    else:
                        return {
                            "success": False,
                            "error": f"WhatsApp API error: {result.get('error', {}).get('message', 'Unknown error')}"
                        }

        except Exception as e:
            logger.error(f"Error sending WhatsApp location message: {str(e)}")
            return {
                "success": False,
                "error": str(e)
            }

    async def list_templates(self, config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """List available WhatsApp templates."""
        try:
            # Get fresh credentials
            credentials = self._get_credentials()

            # Use provided config or fresh credentials
            if config:
                phone_number_id = config.get("phone_number_id")
                access_token = _cfg_token(config)
                base_url = config.get("base_url", credentials["base_url"])
                business_account_id = config.get(
                    "business_account_id", credentials["business_account_id"])
            else:
                phone_number_id = credentials["phone_number_id"]
                access_token = credentials["access_token"]
                base_url = credentials["base_url"]
                business_account_id = credentials["business_account_id"]

            if not phone_number_id or not access_token:
                return {
                    "success": False,
                    "error": "WhatsApp credentials not configured"
                }

            waba_id = business_account_id or phone_number_id
            url = f"{base_url}/{waba_id}/message_templates"
            headers = {
                "Authorization": f"Bearer {access_token}"
            }

            async with aiohttp.ClientSession() as session:
                async with session.get(url, headers=headers) as response:
                    result = await response.json()

                    if response.status == 200:
                        return {
                            "success": True,
                            "data": result,
                            "result": f"Retrieved {len(result.get('data', []))} templates"
                        }
                    else:
                        return {
                            "success": False,
                            "error": f"WhatsApp API error: {result.get('error', {}).get('message', 'Unknown error')}"
                        }

        except Exception as e:
            logger.error(f"Error listing WhatsApp templates: {str(e)}")
            return {
                "success": False,
                "error": str(e)
            }

    async def create_template(
        self,
        template_name: str,
        language_code: str = "en_US",
        category: str = "MARKETING",
        components: List[Dict] = None,
        config: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Create a new WhatsApp template."""
        try:
            # Get fresh credentials
            credentials = self._get_credentials()

            # Use provided config or fresh credentials
            if config:
                phone_number_id = config.get("phone_number_id")
                access_token = _cfg_token(config)
                base_url = config.get("base_url", credentials["base_url"])
                business_account_id = config.get(
                    "business_account_id", credentials["business_account_id"])
            else:
                phone_number_id = credentials["phone_number_id"]
                access_token = credentials["access_token"]
                base_url = credentials["base_url"]
                business_account_id = credentials["business_account_id"]

            if not phone_number_id or not access_token:
                return {
                    "success": False,
                    "error": "WhatsApp credentials not configured"
                }

            url = f"{base_url}/{phone_number_id}/message_templates"
            headers = {
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json"
            }

            payload = {
                "name": template_name,
                "language": language_code,
                "category": category
            }

            if components:
                payload["components"] = components

            async with aiohttp.ClientSession() as session:
                async with session.post(url, json=payload, headers=headers) as response:
                    result = await response.json()

                    if response.status == 200:
                        return {
                            "success": True,
                            "data": result,
                            "result": f"Template '{template_name}' created successfully"
                        }
                    else:
                        return {
                            "success": False,
                            "error": f"WhatsApp API error: {result.get('error', {}).get('message', 'Unknown error')}"
                        }

        except Exception as e:
            logger.error(f"Error creating WhatsApp template: {str(e)}")
            return {
                "success": False,
                "error": str(e)
            }

    @staticmethod
    def _product_button_id(product_id: str) -> str:
        """Stable Meta reply button id (max 256 chars)."""
        from .whatsapp_ordering_helpers import sanitize_product_button_id
        return sanitize_product_button_id(product_id)

    async def send_list_message(
        self,
        to_number: str,
        body_text: str,
        button_label: str,
        sections: List[Dict[str, Any]],
        config: Optional[Dict[str, Any]] = None,
        footer_text: str = "",
    ) -> Dict[str, Any]:
        """
        Send WhatsApp interactive list (e.g. pick an item to remove from cart).
        sections: [{"title": "Section", "rows": [{"id", "title", "description"}, ...]}]
        """
        try:
            credentials = self._get_credentials()
            if config:
                phone_number_id = config.get("phone_number_id")
                access_token = _cfg_token(config)
                base_url = config.get("base_url", credentials["base_url"])
            else:
                phone_number_id = credentials["phone_number_id"]
                access_token = credentials["access_token"]
                base_url = credentials["base_url"]

            if not phone_number_id or not access_token:
                return {"success": False, "error": "WhatsApp credentials not configured"}

            wa_sections = []
            for section in sections[:10]:
                rows = []
                for row in (section.get("rows") or [])[:10]:
                    rows.append({
                        "id": str(row.get("id", ""))[:200],
                        "title": str(row.get("title", "Item"))[:24],
                        "description": str(row.get("description", ""))[:72],
                    })
                if rows:
                    wa_sections.append({
                        "title": str(section.get("title", "Options"))[:24],
                        "rows": rows,
                    })

            if not wa_sections:
                return {"success": False, "error": "No list rows provided"}

            formatted_number = self._format_phone_number(to_number)
            url = f"{base_url}/{phone_number_id}/messages"
            headers = {
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json",
            }
            interactive: Dict[str, Any] = {
                "type": "list",
                "body": {"text": body_text[:1024]},
                "action": {
                    "button": (button_label or "Options")[:20],
                    "sections": wa_sections,
                },
            }
            if footer_text:
                interactive["footer"] = {"text": footer_text[:60]}

            payload = {
                "messaging_product": "whatsapp",
                "to": formatted_number,
                "type": "interactive",
                "interactive": interactive,
            }

            async with aiohttp.ClientSession() as session:
                async with session.post(url, json=payload, headers=headers) as response:
                    result = await response.json()
                    if response.status == 200:
                        return {
                            "success": True,
                            "message_id": result.get("messages", [{}])[0].get("id"),
                        }
                    logger.warning(f"Failed to send list message: {result}")
                    return {"success": False, "error": result}
        except Exception as e:
            logger.error(f"Error sending list message: {e}")
            return {"success": False, "error": str(e)}

    async def send_quick_reply_buttons(
        self,
        to_number: str,
        body_text: str,
        buttons: List[Dict[str, str]],
        config: Optional[Dict[str, Any]] = None,
        *,
        header_text: str = "",
        footer_text: str = "",
    ) -> Dict[str, Any]:
        """
        Send WhatsApp interactive reply buttons.
        Automatically falls back to a list message if there are >3 buttons.
        """
        if len(buttons) > 3:
            return await self.send_list_message(
                to_number=to_number,
                body_text=body_text,
                button_label="Options",
                sections=[{
                    "title": "Options",
                    "rows": [
                        {
                            "id": (btn.get("id") or f"btn_{i}")[:200],
                            "title": (btn.get("title") or "Option")[:24],
                            "description": btn.get("description", "")[:72]
                        } for i, btn in enumerate(buttons)
                    ]
                }],
                config=config
            )

        try:
            credentials = self._get_credentials()
            if config:
                phone_number_id = config.get("phone_number_id")
                access_token = _cfg_token(config)
                base_url = config.get("base_url", credentials["base_url"])
            else:
                phone_number_id = credentials["phone_number_id"]
                access_token = credentials["access_token"]
                base_url = credentials["base_url"]

            if not phone_number_id or not access_token:
                return {"success": False, "error": "WhatsApp credentials not configured"}

            wa_buttons = []
            for btn in buttons[:3]:
                title = (btn.get("title") or "Option")[:20]
                btn_id = (btn.get("id") or "menu:option")[:256]
                wa_buttons.append({
                    "type": "reply",
                    "reply": {"id": btn_id, "title": title},
                })

            if not wa_buttons:
                return {"success": False, "error": "No buttons provided"}

            formatted_number = self._format_phone_number(to_number)
            url = f"{base_url}/{phone_number_id}/messages"
            headers = {
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json",
            }
            interactive_btn: Dict[str, Any] = {
                "type": "button",
                "body": {"text": body_text[:1024]},
                "action": {"buttons": wa_buttons},
            }
            if header_text:
                interactive_btn["header"] = {
                    "type": "text",
                    "text": str(header_text)[:60],
                }
            if footer_text:
                interactive_btn["footer"] = {"text": str(footer_text)[:60]}

            payload = {
                "messaging_product": "whatsapp",
                "to": formatted_number,
                "type": "interactive",
                "interactive": interactive_btn,
            }

            async with aiohttp.ClientSession() as session:
                async with session.post(url, json=payload, headers=headers) as response:
                    result = await response.json()
                    if response.status == 200:
                        return {
                            "success": True,
                            "message_id": result.get("messages", [{}])[0].get("id"),
                        }
                    logger.warning(f"Failed to send quick reply buttons: {result}")
                    return {"success": False, "error": result}
        except Exception as e:
            logger.error(f"Error sending quick reply buttons: {e}")
            return {"success": False, "error": str(e)}

    def _format_phone_number(self, phone_number: str) -> str:
        """Format phone number for WhatsApp API (E.164 without +)."""
        cleaned = phone_number.replace("+", "").replace("-", "").replace(" ", "")

        # Kenyan mobiles: 07XXXXXXXX or 7XXXXXXXX -> 2547XXXXXXXX
        if cleaned.startswith("0") and len(cleaned) == 10:
            cleaned = "254" + cleaned[1:]
        elif len(cleaned) == 9 and cleaned[0] in ("7", "1"):
            cleaned = "254" + cleaned
        elif len(cleaned) == 10 and cleaned[0] in ("7", "1"):
            # 10-digit KE without leading 0
            cleaned = "254" + cleaned
        elif len(cleaned) == 10:
            # US fallback only when not a Kenyan-style 10-digit number
            cleaned = "1" + cleaned

        return cleaned

    async def test_connection(self, config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Test WhatsApp connection by getting phone number info."""
        try:
            # Get fresh credentials
            credentials = self._get_credentials()

            # Use provided config or fresh credentials
            if config:
                phone_number_id = config.get("phone_number_id")
                access_token = _cfg_token(config)
                base_url = config.get("base_url", credentials["base_url"])
                business_account_id = config.get(
                    "business_account_id", credentials["business_account_id"])
            else:
                phone_number_id = credentials["phone_number_id"]
                access_token = credentials["access_token"]
                base_url = credentials["base_url"]
                business_account_id = credentials["business_account_id"]

            if not phone_number_id or not access_token:
                return {
                    "success": False,
                    "error": "WhatsApp credentials not configured"
                }

            # Test by getting phone number info
            url = f"{base_url}/{phone_number_id}"
            headers = {
                "Authorization": f"Bearer {access_token}"
            }

            async with aiohttp.ClientSession() as session:
                async with session.get(url, headers=headers) as response:
                    result = await response.json()

                    if response.status == 200:
                        return {
                            "success": True,
                            "message": "WhatsApp connection successful",
                            "data": result
                        }
                    else:
                        return {
                            "success": False,
                            "error": f"WhatsApp API error: {result.get('error', {}).get('message', 'Unknown error')}"
                        }

        except Exception as e:
            logger.error(f"WhatsApp connection test failed: {e}")
            return {
                "success": False,
                "error": f"WhatsApp connection test failed: {str(e)}"
            }
