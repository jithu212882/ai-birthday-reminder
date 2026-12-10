import logging
import re
from typing import Any, Dict, Optional
from urllib.parse import quote
from xml.sax.saxutils import escape as xml_escape

import httpx
from google import genai
from twilio.base.exceptions import TwilioRestException
from twilio.rest import Client
from twilio.twiml.voice_response import VoiceResponse

from app.config import settings

logger = logging.getLogger("birthday_caller")
TRIAL_TEMPLATE_URLS = {
    "voice_text_to_speech": "https://webhooks.twilio.com/v1/Voice/Template/voice_text_to_speech",
    "voice_keyboard_input": "https://webhooks.twilio.com/v1/Voice/Template/voice_keyboard_input",
    "voice_speech_recognition": "https://webhooks.twilio.com/v1/Voice/Template/voice_speech_recognition",
    "voice_play_audio": "https://webhooks.twilio.com/v1/Voice/Template/voice_play_audio",
}
TRIAL_TEMPLATE_URL = TRIAL_TEMPLATE_URLS["voice_text_to_speech"]
E164_REGEX = re.compile(r"^\+[1-9]\d{7,14}$")


def validate_e164(raw_phone: str, default_region: str = "IN") -> str:
    """Normalize and validate a phone number into strict E.164 format (e.g. +917708656064)."""
    cleaned = re.sub(r"[\s\-\(\)]+", "", (raw_phone or "").strip())
    if not cleaned:
        raise ValueError("Phone number is required.")

    if re.fullmatch(r"[6-9]\d{9}", cleaned):
        cleaned = f"+91{cleaned}"
    elif re.fullmatch(r"91\d{10}", cleaned):
        cleaned = f"+{cleaned}"

    if not E164_REGEX.fullmatch(cleaned):
        raise ValueError("Invalid phone number. Must be in E.164 format (e.g. +917708656064).")

    return cleaned


def is_verified_trial_number(e164_phone: str) -> bool:
    """Check whether an E.164 phone number is listed in TWILIO_VERIFIED_NUMBERS."""
    raw_list = (settings.TWILIO_VERIFIED_NUMBERS or "+917708656064").split(",")
    verified_set = set()
    for item in raw_list:
        item = item.strip()
        if not item:
            continue
        try:
            verified_set.add(validate_e164(item))
        except ValueError:
            continue
    return e164_phone in verified_set


def generate_ai_wish(
    recipient_name: str,
    sender_name: str,
    event_title: Optional[str] = None,
) -> str:
    """Generate a warm 2-3 sentence spoken greeting using Gemini, with deterministic fallback."""
    recipient = (recipient_name or "Friend").strip() or "Friend"
    sender = (sender_name or "your friend").strip() or "your friend"
    event = (event_title or "your special occasion").strip() or "your special occasion"

    fallback = (
        f"I am calling to wish you all the best on {event}! "
        f"{sender} wanted to make sure you feel celebrated today and have a wonderful time ahead."
    )

    project = (settings.GOOGLE_CLOUD_PROJECT or "").strip()
    location = (settings.GOOGLE_CLOUD_LOCATION or "us-central1").strip()
    if not project:
        return fallback

    prompt = (
        f"Write a warm, natural, 2 to 3 sentence spoken phone greeting for {recipient} "
        f"on behalf of {sender} for the occasion: '{event}'. "
        "Do NOT include any intro like 'Hello, I am an AI assistant' (that is already spoken). "
        "Keep it conversational, cheerful, and suitable for text-to-speech."
    )
    try:
        client = genai.Client(vertexai=True, project=project, location=location)
        response = client.models.generate_content(
            model=settings.GEMINI_MODEL or "gemini-3-flash-preview",
            contents=prompt,
        )
        text = (response.text or "").strip()
        return text if text else fallback
    except Exception as exc:
        logger.warning(f"Gemini wish generation failed, using fallback: {exc}")
        return fallback


def build_birthday_twiml(
    recipient_name: str,
    sender_name: str,
    custom_message: Optional[str] = None,
    event_title: Optional[str] = None,
) -> str:
    """Build TwiML for an AI celebration/birthday call with mandatory AI self-disclosure."""
    recipient = (recipient_name or "Friend").strip() or "Friend"
    sender = (sender_name or "your friend").strip() or "your friend"
    extra = (custom_message or "").strip()

    disclosure = f"Hello {recipient}! I am an AI assistant calling on behalf of {sender}."
    if extra:
        full_message = f"{disclosure} {extra}"
    else:
        ai_wish = generate_ai_wish(recipient, sender, event_title)
        full_message = f"{disclosure} {ai_wish}"

    response = VoiceResponse()
    response.say(full_message, voice="Polly.Aditi", language="en-IN")
    return str(response)


def sanitize_twiml_text(text: str, max_chars: int = 300) -> str:
    """Strip emojis/markdown/control chars, cap length, and XML-escape for Twilio <Say>."""
    cleaned = re.sub(r"[\U0001F300-\U0001FAFF]", "", text or "")
    cleaned = re.sub(r"[*_`#]", "", cleaned)
    cleaned = re.sub(r"[\x00-\x1f\x7f]", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()[:max_chars]
    return xml_escape(cleaned)


def place_call(reminder: Dict[str, Any]) -> Dict[str, Any]:
    """
    Unified entry point for placing reminder calls.
    - TRIAL_MODE=true: places a Twilio trial call using To + Url (+ optional StatusCallback) only.
    - TRIAL_MODE=false: TODO stub for paid Twilio account (from_=TWILIO_FROM_NUMBER, Url=PUBLIC_BASE_URL/twiml/wish/{id}).
    """
    if settings.TRIAL_MODE:
        return trigger_birthday_call(
            recipient_phone=(
                reminder.get("phone_number")
                or settings.USER_PHONE_NUMBER
                or settings.TRIAL_VERIFIED_NUMBER
            ),
            recipient_name=reminder.get("title") or "Friend",
            sender_name="a friend",
            custom_message=reminder.get("custom_message"),
            event_title=reminder.get("title"),
            call_type=reminder.get("call_type") or "voice_text_to_speech",
            reminder_id=reminder.get("id"),
        )

    # Paid Twilio account path (TODO: implement when upgrading from trial)
    # Example:
    # client = Client(settings.TWILIO_ACCOUNT_SID, settings.TWILIO_AUTH_TOKEN)
    # call = client.calls.create(
    #     to=reminder["phone_number"],
    #     from_=settings.TWILIO_FROM_NUMBER,
    #     url=f"{settings.PUBLIC_BASE_URL}/twiml/wish/{reminder['id']}",
    # )
    return {
        "status": "skipped",
        "to": reminder.get("phone_number"),
        "message": "TRIAL_MODE=false paid TwiML call is a TODO stub.",
    }


def trigger_birthday_call(
    recipient_phone: str,
    recipient_name: str,
    sender_name: str = "a friend",
    custom_message: Optional[str] = None,
    event_title: Optional[str] = None,
    call_type: str = "voice_text_to_speech",
    reminder_id: Optional[int] = None,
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

    account_sid = (settings.TWILIO_ACCOUNT_SID or "").strip().strip('"').strip("'")
    auth_token = (settings.TWILIO_AUTH_TOKEN or "").strip().strip('"').strip("'")
    from_number = (settings.TWILIO_FROM_NUMBER or "").strip().strip('"').strip("'")

    if not account_sid or not auth_token or (not settings.TRIAL_MODE and not from_number):
        msg = "Twilio credentials (TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, TWILIO_FROM_NUMBER) are not configured in .env."
        logger.warning(msg)
        return {
            "status": "failed",
            "error_code": "MISSING_CREDENTIALS",
            "message": msg,
        }

    if settings.TRIAL_MODE:
        from app.database import get_calls_today_count, get_total_minutes_used

        if get_total_minutes_used() >= 75:
            return {
                "status": "failed",
                "error_code": "TRIAL_MINUTES_EXCEEDED",
                "message": "Trial limit reached: 75 / 75 estimated minutes used. Upgrade your Twilio account to place more calls.",
            }
        daily_limit = settings.MAX_DAILY_CALLS if settings.MAX_DAILY_CALLS is not None else settings.MAX_CALLS_PER_DAY
        if daily_limit > 0 and get_calls_today_count() >= daily_limit:
            return {
                "status": "failed",
                "error_code": "MAX_DAILY_CALLS_EXCEEDED",
                "message": f"Daily call limit reached ({daily_limit} calls/day).",
            }
        if not is_verified_trial_number(to_number):
            return {
                "status": "failed",
                "error_code": "UNVERIFIED_TRIAL_NUMBER",
                "message": (
                    "Trial accounts can only call verified numbers. Verify it in Twilio Console "
                    "(Verified Caller IDs), then add it to TWILIO_VERIFIED_NUMBERS."
                ),
            }

        from app.database import build_default_wish_text, ensure_sender_attribution

        raw_wish = (custom_message or "").strip() or build_default_wish_text(
            event_title or recipient_name or "Reminder",
            "General",
            sender_name=sender_name,
        )
        raw_wish = ensure_sender_attribution(raw_wish, "Birthday", event_title or recipient_name or "", sender_name)
        escaped_wish = sanitize_twiml_text(raw_wish)
        twiml_xml = f'<Response><Pause length="1"/><Say voice="Polly.Aditi">{escaped_wish}</Say><Pause length="1"/></Response>'
        echo_url = f"https://twimlets.com/echo?Twiml={quote(twiml_xml)}"

        if from_number:
            print(
                "\n"
                "================ OUTBOUND TWILIO CALL ================\n"
                f"Reminder ID : {reminder_id}\n"
                f"Title       : {event_title or recipient_name}\n"
                f"To          : {to_number}\n"
                f"Echo URL    : {echo_url}\n"
                "======================================================"
            )
            try:
                client = Client(account_sid, auth_token)
                call = client.calls.create(
                    to=to_number,
                    from_=from_number,
                    url=echo_url,
                )
                print(f"Twilio Result: SID={call.sid} | Status={getattr(call, 'status', 'queued')}\n")
                return {
                    "status": "initiated",
                    "call_sid": call.sid,
                    "to": to_number,
                    "message": f"Twilio call initiated to {to_number}.",
                }
            except TwilioRestException as exc:
                return {
                    "status": "failed",
                    "error_code": str(exc.code),
                    "http_status": exc.status,
                    "message": f"Twilio error (code={exc.code}, status={exc.status}): {exc.msg}",
                }
            except Exception as exc:
                logger.exception(f"Unexpected error placing Twilio call: {exc}")
                return {
                    "status": "failed",
                    "error_code": "UNEXPECTED_ERROR",
                    "message": str(exc),
                }

        form_data: Dict[str, str] = {"To": to_number, "Twiml": twiml_xml}
        url = f"https://api.twilio.com/2010-04-01/Accounts/{account_sid}/Calls.json"
        logger.info(
            f"Placing Twilio TRIAL call with inline TwiML: sid={account_sid[:6]}... to={to_number}"
        )
        try:
            resp = httpx.post(
                url,
                auth=(account_sid, auth_token),
                data=form_data,
                timeout=20.0,
            )
            logger.info(f"Twilio TRIAL response ({resp.status_code}): {resp.text}")
            if resp.status_code >= 400:
                try:
                    err_json = resp.json()
                    err_msg = err_json.get("message") or resp.text
                    err_code = str(err_json.get("code", resp.status_code))
                except Exception:
                    err_msg = resp.text
                    err_code = str(resp.status_code)
                return {
                    "status": "failed",
                    "error_code": err_code,
                    "http_status": resp.status_code,
                    "message": err_msg,
                }
            data = resp.json()
            return {
                "status": "initiated",
                "call_sid": data.get("sid"),
                "to": to_number,
                "message": f"Twilio trial call initiated to {to_number}.",
            }
        except Exception as exc:
            logger.exception(f"Unexpected error placing Twilio trial call: {exc}")
            return {
                "status": "failed",
                "error_code": "UNEXPECTED_ERROR",
                "message": str(exc),
            }

    if not settings.TRIAL_MODE:
        logger.info("TRIAL_MODE=false: custom TwiML call is a no-op placeholder.")
        return {
            "status": "skipped",
            "to": to_number,
            "message": "TRIAL_MODE=false custom TwiML call is a no-op placeholder.",
        }

