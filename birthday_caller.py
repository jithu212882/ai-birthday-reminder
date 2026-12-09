import logging
from typing import Any, Dict, Optional

import phonenumbers
from phonenumbers import NumberParseException
from twilio.base.exceptions import TwilioRestException
from twilio.rest import Client
from twilio.twiml.voice_response import VoiceResponse

from app.config import settings

logger = logging.getLogger("birthday_caller")


def validate_e164(raw_phone: str, default_region: str = "IN") -> str:
    """Validate and format a phone number into strict E.164 format (e.g. +919876543210)."""
    cleaned = (raw_phone or "").strip()
    if not cleaned:
        raise ValueError("Phone number is required.")

    try:
        parsed = phonenumbers.parse(cleaned, default_region)
    except NumberParseException as exc:
        raise ValueError(f"Invalid phone number format: {exc}") from exc

    if not phonenumbers.is_valid_number(parsed):
        raise ValueError("Phone number is not a valid number for the specified region.")

    return phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)


def build_birthday_twiml(
    recipient_name: str,
    sender_name: str,
    custom_message: Optional[str] = None,
) -> str:
    """Build TwiML for an AI birthday wish call with mandatory AI self-disclosure."""
    recipient = (recipient_name or "Friend").strip() or "Friend"
    sender = (sender_name or "your friend").strip() or "your friend"
    extra = (custom_message or "").strip()

    greeting = (
        f"Hello {recipient}! I am an AI assistant calling on behalf of {sender} "
        f"to wish you a very happy birthday!"
    )
    if extra:
        full_message = f"{greeting} {extra}"
    else:
        full_message = (
            f"{greeting} {sender} wanted to make sure you have a wonderful day filled with joy and celebration."
        )

    response = VoiceResponse()
    response.say(full_message, voice="Polly.Aditi", language="en-IN")
    return str(response)


def trigger_birthday_call(
    recipient_phone: str,
    recipient_name: str,
    sender_name: str = "a friend",
    custom_message: Optional[str] = None,
) -> Dict[str, Any]:
    """Place an outbound AI birthday wish call via Twilio and return a structured status."""
    try:
        to_number = validate_e164(recipient_phone, default_region="IN")
    except ValueError as exc:
        logger.warning(f"Birthday call validation failed: {exc}")
        return {
            "status": "failed",
            "error_code": "INVALID_PHONE",
            "message": str(exc),
        }

    account_sid = (settings.TWILIO_ACCOUNT_SID or "").strip()
    auth_token = (settings.TWILIO_AUTH_TOKEN or "").strip()
    from_number = (settings.TWILIO_FROM_NUMBER or "").strip()

    if not account_sid or not auth_token or not from_number:
        msg = "Twilio credentials (TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, TWILIO_FROM_NUMBER) are not configured in .env."
        logger.warning(msg)
        return {
            "status": "failed",
            "error_code": "MISSING_CREDENTIALS",
            "message": msg,
        }

    twiml = build_birthday_twiml(
        recipient_name=recipient_name,
        sender_name=sender_name,
        custom_message=custom_message,
    )

    try:
        client = Client(account_sid, auth_token)
        call = client.calls.create(
            to=to_number,
            from_=from_number,
            twiml=twiml,
        )
        logger.info(f"Birthday call initiated to {to_number} (SID: {call.sid})")
        return {
            "status": "initiated",
            "call_sid": call.sid,
            "to": to_number,
            "message": f"Birthday call initiated to {recipient_name} ({to_number}).",
        }
    except TwilioRestException as exc:
        if exc.code == 21219:
            human_msg = (
                f"Twilio Trial Error (21219): The destination number {to_number} is unverified. "
                "Please verify this number in your Twilio Console or upgrade your Twilio account."
            )
        else:
            human_msg = f"Twilio error ({exc.code}): {exc.msg}"
        logger.error(human_msg)
        return {
            "status": "failed",
            "error_code": str(exc.code),
            "message": human_msg,
        }
    except Exception as exc:
        human_msg = f"Unexpected error placing birthday call: {exc}"
        logger.exception(human_msg)
        return {
            "status": "failed",
            "error_code": "UNEXPECTED_ERROR",
            "message": human_msg,
        }

