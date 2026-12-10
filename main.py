import asyncio
import json
import logging
import re
import smtplib
import traceback
import uuid
from email.message import EmailMessage
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional
from urllib.parse import urlencode
from zoneinfo import ZoneInfo
from dateutil.relativedelta import relativedelta

import httpx
import websockets
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import FastAPI, Form, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app.config import settings
from app.database import (
    build_default_wish_text,
    create_reminder,
    create_scheduled_call,
    delete_reminder,
    get_calls_today_count,
    get_due_reminders,
    get_reminder_by_id,
    get_reminders,
    get_scheduled_calls,
    get_total_minutes_used,
    init_db,
    mark_wish_played,
    update_reminder,
    update_reminder_generated_wish,
    update_scheduled_call_by_sid,
    update_scheduled_call_status,
)
from birthday_caller import is_verified_trial_number, sanitize_twiml_text, trigger_birthday_call, validate_e164
from twilio.request_validator import RequestValidator
from pipecat.transports.smallwebrtc.connection import SmallWebRTCConnection
from pipecat_wish_bot import run_ai_wish_bot, validate_pipecat_keys
from app.parser.base import ReminderSchema
from app.parser.semantic_parser import (
    GeminiSemanticParser,
    ReminderIntent,
    rrule_to_repeat_label,
)

# Structured logging configuration for DevOps
class DevOpsJsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        log_payload = {
            "timestamp": datetime.now().isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if record.exc_info:
            log_payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(log_payload)

log_handler = logging.StreamHandler()
log_handler.setFormatter(DevOpsJsonFormatter())
logging.basicConfig(level=logging.INFO, handlers=[log_handler])
logger = logging.getLogger("voice_reminder_service")

LANGUAGE_ROUTING = {
    "en": {"provider": "sarvam", "language": "en-IN", "model": "saaras:v4"},
    "hi": {"provider": "sarvam", "language": "hi-IN", "model": "saaras:v4"},
    "ta": {"provider": "sarvam", "language": "ta-IN", "model": "saaras:v4"},
}

sarvam_http_client = httpx.AsyncClient(timeout=30.0)

async def transcribe_with_sarvam(audio_bytes: bytes, language_code: str) -> str:
    if not settings.SARVAM_API_KEY:
        raise ValueError("SARVAM_API_KEY is not configured on the server.")
    if not audio_bytes:
        return ""

    sarvam_key = settings.SARVAM_API_KEY.strip().strip('"').strip("'")
    headers = {"api-subscription-key": sarvam_key}
    files = {"file": ("audio.webm", audio_bytes, "audio/webm")}
    data = {
        "model": "saaras:v4",
        "mode": "transcribe" if language_code == "en-IN" else "codemix",
        "language_code": language_code,
    }
    response = await sarvam_http_client.post(
        "https://api.sarvam.ai/speech-to-text",
        headers=headers,
        files=files,
        data=data,
    )
    if response.status_code >= 400:
        raise RuntimeError(f"Sarvam API HTTP {response.status_code}: {response.text}")
    return response.json().get("transcript", "").strip()

DEEPGRAM_KEYTERMS = [
    "Zunotel",
    "birthday",
    "anniversary",
    "wedding anniversary",
    "piranthanaal",
    "janamdin",
    "salgirah",
    "Amma",
    "Appa",
    "Anna",
    "Akka",
    "Thambi",
    "Thangachi",
    "Anni",
    "Bhai",
    "Didi",
    "Bhabhi",
    "Pongal",
    "Deepavali",
    "Diwali",
    "Onam",
    "Eid",
    "bouquet",
    "grahapravesam",
    "valai kaappu",
    "naalaiku",
    "subah",
    "shaam",
    "GPay",
    "PhonePe",
    "UPI",
    "EMI",
    "dentist",
    "standup",
]

FILLER_WORDS = {"uh", "um", "ah", "hmm", "aa", "eh"}
CLARIFICATION_SINGLE_WORDS = {"cancel", "delete", "yes", "vendam", "haan", "nahi"}

def filter_noise_transcript(raw_transcript: str, in_clarification: bool = False) -> Optional[str]:
    """Strip filler vocalizations and reject noise/gibberish before calling Gemini."""
    if not raw_transcript or not raw_transcript.strip():
        return None

    tokens = raw_transcript.strip().split()
    meaningful = [
        t for t in tokens
        if re.sub(r"[^\w]", "", t).lower() not in FILLER_WORDS
        and re.sub(r"[^\w]", "", t) != ""
    ]

    if not meaningful:
        return None

    if len(meaningful) < 2:
        single = re.sub(r"[^\w]", "", meaningful[0]).lower()
        if in_clarification and single in CLARIFICATION_SINGLE_WORDS:
            return " ".join(meaningful)
        return None

    return " ".join(meaningful)

class DeepgramLiveConnection:
    """Manages a live WebSocket connection to Deepgram's streaming API."""

    def __init__(self, lang: str, api_key: str):
        route = LANGUAGE_ROUTING.get(lang, LANGUAGE_ROUTING["en"])
        params = urlencode(
            {
                "model": route["model"],
                "language": route["language"],
                "smart_format": "true",
                "interim_results": "true",
                "endpointing": "400",
                "keyterm": DEEPGRAM_KEYTERMS,
            },
            doseq=True,
        )
        self.url = f"wss://api.deepgram.com/v1/listen?{params}"
        self.headers = {"Authorization": f"Token {api_key}"}
        self.ws: Optional[websockets.WebSocketClientProtocol] = None

    async def connect(self) -> None:
        self.ws = await websockets.connect(self.url, additional_headers=self.headers)

    async def send_audio(self, data: bytes) -> None:
        if self.ws:
            await self.ws.send(data)

    async def finish(self) -> None:
        if self.ws:
            try:
                await self.ws.send(json.dumps({"type": "CloseStream"}))
            except Exception:
                pass
            try:
                await self.ws.close()
            except Exception:
                pass
            self.ws = None

def execute_reminder_intent(intent: ReminderIntent) -> Dict[str, Any]:
    """Execute create, update, or delete against reminders.db when clarification is not needed."""
    result: Dict[str, Any] = {"executed": False, "record": None}
    if intent.needs_clarification:
        return result

async def process_final_utterance(
    websocket: WebSocket,
    raw_transcript: str,
    provider_used: str,
    selected_lang: str,
    semantic_parser: GeminiSemanticParser,
    session_state: Dict[str, bool],
) -> None:
    logger.info(
        json.dumps({
            "event": "stt_final_transcript",
            "provider_used": provider_used,
            "raw_stt_transcript": raw_transcript,
        })
    )
    cleaned_transcript = filter_noise_transcript(
        raw_transcript, in_clarification=session_state.get("in_clarification", False)
    )
    if not cleaned_transcript:
        await websocket.send_json({"type": "ignored", "transcript": raw_transcript})
        return

    active_reminders = get_reminders()
    intent = await semantic_parser.parse(cleaned_transcript, selected_lang, active_reminders)

    if intent.action == "ignore":
        session_state["in_clarification"] = False
        await websocket.send_json({"type": "ignored", "transcript": raw_transcript})
        return

    session_state["in_clarification"] = bool(intent.needs_clarification)
    db_result = execute_reminder_intent(intent) or {"executed": False, "record": None}

    date_str = ""
    time_str = "09:00"
    if intent.due_datetime_ist:
        try:
            dt = datetime.fromisoformat(intent.due_datetime_ist)
            date_str = dt.strftime("%Y-%m-%d")
            time_str = dt.strftime("%H:%M")
        except ValueError:
            pass
    repeat_label = rrule_to_repeat_label(intent.recurrence_rrule)

    final_payload = {
        "type": "final",
        "transcript": cleaned_transcript,
        "action": intent.action,
        "title": intent.title,
        "category": intent.category,
        "date": date_str,
        "time": time_str,
        "repeat": repeat_label,
        "intent": intent.model_dump(),
        "executed": db_result.get("executed", False),
        "record": db_result.get("record"),
        "reminders": get_reminders(),
    }
    print("[WS FINAL SENT]", json.dumps({
        "type": "final",
        "transcript": cleaned_transcript,
        "action": intent.action,
        "title": intent.title,
        "category": intent.category,
        "date": date_str,
        "time": time_str,
        "repeat": repeat_label,
    }, ensure_ascii=False))
    await websocket.send_json(final_payload)

    date_str = datetime.now().strftime("%Y-%m-%d")
    time_str = "09:00"
    if intent.due_datetime_ist:
        try:
            dt = datetime.fromisoformat(intent.due_datetime_ist)
            date_str = dt.strftime("%Y-%m-%d")
            time_str = dt.strftime("%H:%M")
        except ValueError:
            pass

    repeat_label = rrule_to_repeat_label(intent.recurrence_rrule)

    if intent.action == "create":
        record = create_reminder({
            "title": intent.title or "Untitled Reminder",
            "category": intent.category,
            "date": date_str,
            "time": time_str,
            "repeat": repeat_label,
            "advance_alert": "Morning of event",
            "recurrence_rrule": intent.recurrence_rrule,
        })
        result = {"executed": True, "record": record}
    elif intent.action == "update" and intent.target_reminder_id is not None:
        update_payload: Dict[str, Any] = {
            "category": intent.category,
            "repeat": repeat_label,
            "recurrence_rrule": intent.recurrence_rrule,
        }
        if intent.title:
            update_payload["title"] = intent.title
        if intent.due_datetime_ist:
            update_payload["date"] = date_str
            update_payload["time"] = time_str
        record = update_reminder(intent.target_reminder_id, update_payload)
        result = {"executed": record is not None, "record": record}
    elif intent.action == "delete" and intent.target_reminder_id is not None:
        deleted = delete_reminder(intent.target_reminder_id)
        result = {"executed": deleted, "record": {"id": intent.target_reminder_id}}

    return result

async def process_final_utterance(
    websocket: WebSocket,
    raw_transcript: str,
    provider_used: str,
    selected_lang: str,
    semantic_parser: GeminiSemanticParser,
    session_state: Dict[str, bool],
) -> None:
    logger.info(
        json.dumps({
            "event": "stt_final_transcript",
            "provider_used": provider_used,
            "raw_stt_transcript": raw_transcript,
        })
    )
    cleaned_transcript = filter_noise_transcript(
        raw_transcript, in_clarification=session_state.get("in_clarification", False)
    )
    if not cleaned_transcript:
        await websocket.send_json({"type": "ignored", "transcript": raw_transcript})
        return

    active_reminders = get_reminders()
    intent = await semantic_parser.parse(cleaned_transcript, selected_lang, active_reminders)

    if intent.action == "ignore":
        session_state["in_clarification"] = False
        await websocket.send_json({"type": "ignored", "transcript": raw_transcript})
        return

    session_state["in_clarification"] = bool(intent.needs_clarification)
    db_result = execute_reminder_intent(intent) or {"executed": False, "record": None}

    date_str = ""
    time_str = "09:00"
    if intent.due_datetime_ist:
        try:
            dt = datetime.fromisoformat(intent.due_datetime_ist)
            date_str = dt.strftime("%Y-%m-%d")
            time_str = dt.strftime("%H:%M")
        except ValueError:
            pass
    repeat_label = rrule_to_repeat_label(intent.recurrence_rrule)

    final_payload = {
        "type": "final",
        "transcript": cleaned_transcript,
        "action": intent.action,
        "title": intent.title,
        "category": intent.category,
        "date": date_str,
        "time": time_str,
        "repeat": repeat_label,
        "intent": intent.model_dump(),
        "executed": db_result.get("executed", False),
        "record": db_result.get("record"),
        "reminders": get_reminders(),
    }
    print("[WS FINAL SENT]", json.dumps({
        "type": "final",
        "transcript": cleaned_transcript,
        "action": intent.action,
        "title": intent.title,
        "category": intent.category,
        "date": date_str,
        "time": time_str,
        "repeat": repeat_label,
    }, ensure_ascii=False))
    await websocket.send_json(final_payload)

IST_TZ = ZoneInfo("Asia/Kolkata")
scheduler = AsyncIOScheduler(timezone=IST_TZ)


def compute_advance_alert_dt(main_dt: datetime, advance_alert: str) -> Optional[datetime]:
    """Compute the Asia/Kolkata datetime for an advance alert, or None if not applicable."""
    label = (advance_alert or "").strip().lower()
    if not label or label in ("none", "at time"):
        return None
    if "morning" in label:
        return main_dt.replace(hour=9, minute=0, second=0, microsecond=0)
    if "10 min" in label:
        return main_dt - timedelta(minutes=10)
    if "1 hour" in label:
        return main_dt - timedelta(hours=1)
    if "1 day" in label:
        return main_dt - timedelta(days=1)
    if "2 day" in label:
        return main_dt - timedelta(days=2)
    if "1 week" in label:
        return main_dt - timedelta(weeks=1)
    return None


def compute_next_occurrence(main_dt: datetime, repeat: str) -> Optional[datetime]:
    """Compute the next occurrence in Asia/Kolkata for Daily/Weekly/Monthly/Yearly repeats."""
    r = (repeat or "").strip().lower()
    if r == "daily":
        return main_dt + timedelta(days=1)
    if r == "weekly":
        return main_dt + timedelta(weeks=1)
    if r == "monthly":
        return main_dt + relativedelta(months=1)
    if r == "yearly":
        return main_dt + relativedelta(years=1)
    return None


def send_backup_notifications(
    title: str,
    wish_text: str,
    notify_email: bool = False,
    notify_telegram: bool = False,
) -> Dict[str, str]:
    results: Dict[str, str] = {}
    if notify_email:
        if settings.SMTP_HOST and settings.SMTP_USER and settings.SMTP_PASS and settings.NOTIFY_EMAIL:
            try:
                msg = EmailMessage()
                msg["Subject"] = f"Reminder: {title}"
                msg["From"] = settings.SMTP_USER
                msg["To"] = settings.NOTIFY_EMAIL
                msg.set_content(wish_text)
                with smtplib.SMTP(settings.SMTP_HOST, settings.SMTP_PORT, timeout=10) as server:
                    server.starttls()
                    server.login(settings.SMTP_USER, settings.SMTP_PASS)
                    server.send_message(msg)
                results["email"] = "sent"
            except Exception as exc:
                results["email"] = f"failed ({exc})"
        else:
            results["email"] = "skipped (SMTP not configured)"

    if notify_telegram:
        if settings.TELEGRAM_BOT_TOKEN and settings.TELEGRAM_CHAT_ID:
            try:
                tg_url = f"https://api.telegram.org/bot{settings.TELEGRAM_BOT_TOKEN}/sendMessage"
                resp = httpx.post(
                    tg_url,
                    json={"chat_id": settings.TELEGRAM_CHAT_ID, "text": f"{title}\n\n{wish_text}"},
                    timeout=10.0,
                )
                results["telegram"] = "sent" if resp.status_code == 200 else f"failed ({resp.status_code})"
            except Exception as exc:
                results["telegram"] = f"failed ({exc})"
        else:
            results["telegram"] = "skipped (Telegram not configured)"
    return results


async def _execute_scheduled_birthday_call(
    job_id: str,
    recipient_phone: str,
    recipient_name: str,
    sender_name: str,
    custom_message: Optional[str],
    event_title: Optional[str] = None,
    call_type: str = "voice_text_to_speech",
    attempt: int = 0,
    repeat: str = "None",
    reminder_id: Optional[int] = None,
    scheduled_dt_iso: Optional[str] = None,
) -> Dict[str, Any]:
    result = await asyncio.to_thread(
        trigger_birthday_call,
        recipient_phone=recipient_phone,
        recipient_name=recipient_name,
        sender_name=sender_name,
        custom_message=custom_message,
        event_title=event_title,
        call_type=call_type,
        reminder_id=reminder_id,
    )
    if result.get("status") == "initiated":
        update_scheduled_call_status(
            job_id=job_id,
            status="completed",
            result_message=result.get("message"),
            call_sid=result.get("call_sid"),
        )
    else:
        if attempt < 2:
            retry_dt = datetime.now(IST_TZ) + timedelta(minutes=5)
            retry_job_id = f"{job_id}-retry-{attempt + 1}"
            create_scheduled_call(
                {
                    "reminder_id": reminder_id,
                    "job_id": retry_job_id,
                    "recipient_name": recipient_name,
                    "recipient_phone": recipient_phone,
                    "sender_name": sender_name,
                    "custom_message": custom_message,
                    "scheduled_at": retry_dt.astimezone(ZoneInfo("UTC")).isoformat(),
                    "status": "pending",
                }
            )
            scheduler.add_job(
                _execute_scheduled_birthday_call,
                "date",
                run_date=retry_dt,
                id=retry_job_id,
                replace_existing=True,
                args=[
                    retry_job_id,
                    recipient_phone,
                    recipient_name,
                    sender_name,
                    custom_message,
                    event_title,
                    call_type,
                    attempt + 1,
                    "None",
                    reminder_id,
                    retry_dt.isoformat(),
                ],
            )
            update_scheduled_call_status(
                job_id=job_id,
                status="failed",
                result_message=f"{result.get('message')} (Retry {attempt + 1}/2 scheduled in 5m)",
                call_sid=result.get("call_sid"),
            )
        else:
            update_scheduled_call_status(
                job_id=job_id,
                status="failed",
                result_message=f"{result.get('message')} (Max retries reached)",
                call_sid=result.get("call_sid"),
            )

    # Schedule next occurrence if repeating
    if reminder_id and repeat and repeat.lower() != "none" and scheduled_dt_iso:
        try:
            base_dt = datetime.fromisoformat(scheduled_dt_iso).astimezone(IST_TZ)
            next_dt = compute_next_occurrence(base_dt, repeat)
            if next_dt:
                next_job_id = f"bday-call-{reminder_id}-{uuid.uuid4().hex[:8]}"
                create_scheduled_call(
                    {
                        "reminder_id": reminder_id,
                        "job_id": next_job_id,
                        "recipient_name": recipient_name,
                        "recipient_phone": recipient_phone,
                        "sender_name": sender_name,
                        "custom_message": custom_message,
                        "scheduled_at": next_dt.astimezone(ZoneInfo("UTC")).isoformat(),
                        "status": "pending",
                    }
                )
                scheduler.add_job(
                    _execute_scheduled_birthday_call,
                    "date",
                    run_date=next_dt,
                    id=next_job_id,
                    replace_existing=True,
                    args=[
                        next_job_id,
                        recipient_phone,
                        recipient_name,
                        sender_name,
                        custom_message,
                        event_title,
                        call_type,
                        0,
                        repeat,
                        reminder_id,
                        next_dt.isoformat(),
                    ],
                )
        except Exception as exc:
            logger.warning(f"Failed to schedule next repeat occurrence: {exc}")

    return result


class TestBirthdayCallRequest(BaseModel):
    recipient_name: str = "Friend"
    recipient_phone: str
    sender_name: str = "a friend"
    custom_message: Optional[str] = None
    event_title: Optional[str] = None
    call_consent: bool = False


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    scheduler.start()

    # Restore pending birthday calls from SQLite on startup
    now_ist = datetime.now(IST_TZ)
    for row in get_scheduled_calls(status="pending"):
        try:
            sched_dt = datetime.fromisoformat(row["scheduled_at"])
            if sched_dt.tzinfo is None:
                sched_dt = sched_dt.replace(tzinfo=IST_TZ)
            else:
                sched_dt = sched_dt.astimezone(IST_TZ)

            if sched_dt <= now_ist:
                if sched_dt >= now_ist - timedelta(minutes=2):
                    asyncio.create_task(
                        _execute_scheduled_birthday_call(
                            row["job_id"],
                            row["recipient_phone"],
                            row["recipient_name"],
                            row["sender_name"],
                            row["custom_message"],
                        )
                    )
                else:
                    update_scheduled_call_status(
                        job_id=row["job_id"],
                        status="missed",
                        result_message="Missed by more than 2 minutes while server was offline.",
                    )
            else:
                scheduler.add_job(
                    _execute_scheduled_birthday_call,
                    "date",
                    run_date=sched_dt,
                    id=row["job_id"],
                    replace_existing=True,
                    args=[
                        row["job_id"],
                        row["recipient_phone"],
                        row["recipient_name"],
                        row["sender_name"],
                        row["custom_message"],
                    ],
                )
        except Exception as exc:
            logger.warning(f"Failed to restore scheduled call {row.get('job_id')}: {exc}")
    sarvam_key = (settings.SARVAM_API_KEY or "").strip().strip('"').strip("'")
    if sarvam_key:
        logger.info(f"Sarvam Key Loaded: {sarvam_key[:4]}... (len={len(sarvam_key)})")
    else:
        logger.warning("Sarvam Key Loaded: <empty>")

    creds_path = (settings.GOOGLE_APPLICATION_CREDENTIALS or "").strip()
    project = (settings.GOOGLE_CLOUD_PROJECT or "").strip()
    location = (settings.GOOGLE_CLOUD_LOCATION or "us-central1").strip()
    if creds_path and os.path.isfile(creds_path):
        logger.info("GOOGLE_APPLICATION_CREDENTIALS file found.")
    else:
        logger.warning("GOOGLE_APPLICATION_CREDENTIALS file not found or not set.")

    if project:
        try:
            from google import genai
            vc = genai.Client(vertexai=True, project=project, location=location)
            vc.models.generate_content(
                model=(settings.GEMINI_MODEL or "gemini-3-flash-preview"),
                contents="ok",
            )
            logger.info(f"Vertex AI auth succeeded (project={project}, location={location}).")
        except Exception as exc:
            logger.error(f"Vertex AI auth failed: {exc}")
    else:
        logger.warning("GOOGLE_CLOUD_PROJECT is not set; Vertex AI disabled.")
    logger.info(f"Active Gemini Model: {settings.GEMINI_MODEL}")
    logger.info(f"Active Gemini Model: {settings.GEMINI_MODEL}")
    logger.info(
        json.dumps({
            "event": "startup",
            "stt_provider": "deepgram_live",
            "gemini_model": settings.GEMINI_MODEL,
        })
    )
    yield
    scheduler.shutdown(wait=False)
    logger.info(json.dumps({"event": "shutdown"}))

app = FastAPI(
    title="Voice-to-Text POC",
    description="Real-time multilingual voice-to-reminder processing with Deepgram Live, Sarvam AI, and Gemini 3 Flash.",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    return Response(status_code=204)

@app.get("/health")
async def health_check() -> Dict[str, Any]:
    return {
        "status": "healthy",
        "timestamp": datetime.now().isoformat(),
        "active_stt_provider": settings.STT_PROVIDER,
        "active_parser_provider": settings.PARSER_PROVIDER,
        "gemini_model": settings.GEMINI_MODEL,
        "trial_mode": settings.TRIAL_MODE,
    }


class GenerateWishRequest(BaseModel):
    title: str
    category: str = "General"
    date: str = ""
    time: str = ""
    repeat: str = "None"
    language: str = "English with a warm Indian tone"
    reminder_id: Optional[int] = None


async def _generate_ai_wish_text(
    title: str,
    category: str,
    date_str: str,
    time_str: str,
    language: str,
) -> str:
    fallback = build_default_wish_text(title, category, date_str, time_str)
    project = (settings.GOOGLE_CLOUD_PROJECT or "").strip()
    location = (settings.GOOGLE_CLOUD_LOCATION or "us-central1").strip()
    if not project:
        return fallback

    prompt = (
        f"Write a warm, personal spoken wish of 1-2 short sentences (max 200 characters) "
        f"for this reminder: title={title}, category={category}, date={date_str}. "
        f"Use the person's name from the title. Plain text only: no emojis, no markdown, "
        f"no quotes, no stage directions. Write it in {language}."
    )
    try:
        from google import genai
        client = genai.Client(vertexai=True, project=project, location=location)
        model_name = (settings.GEMINI_MODEL or "").strip().strip('"').strip("'") or "gemini-3-flash-preview"
        resp = await asyncio.to_thread(
            client.models.generate_content,
            model=model_name,
            contents=prompt,
        )
        text = (resp.text or "").strip().strip('"').strip("'")
        return text[:200] if text else fallback
    except Exception as exc:
        logger.warning(f"AI wish generation failed, using fallback: {exc}")
        return fallback


@app.post("/api/generate-wish")
async def generate_wish_endpoint(payload: GenerateWishRequest) -> Dict[str, Any]:
    wish = await _generate_ai_wish_text(
        payload.title,
        payload.category,
        payload.date,
        payload.time,
        payload.language,
    )
    if payload.reminder_id:
        update_reminder_generated_wish(payload.reminder_id, wish)
    return {"wish": wish, "reminder_id": payload.reminder_id}


@app.get("/api/config")
async def get_public_config() -> Dict[str, Any]:
    pipecat_available = bool(
        (settings.DEEPGRAM_API_KEY or "").strip()
        and (settings.GEMINI_API_KEY or "").strip()
    )
    email_configured = bool(
        settings.SMTP_HOST and settings.SMTP_USER and settings.SMTP_PASS and settings.NOTIFY_EMAIL
    )
    telegram_configured = bool(settings.TELEGRAM_BOT_TOKEN and settings.TELEGRAM_CHAT_ID)
    first_verified = (settings.TWILIO_VERIFIED_NUMBERS or "").split(",")[0].strip()
    default_phone = (settings.TRIAL_VERIFIED_NUMBER or first_verified or "+917708656064").strip()
    public_base_url_configured = (settings.PUBLIC_BASE_URL or "").strip().startswith("https://")
    return {
        "trial_mode": settings.TRIAL_MODE,
        "pipecat_available": pipecat_available,
        "email_configured": email_configured,
        "telegram_configured": telegram_configured,
        "public_base_url_configured": public_base_url_configured,
        "default_phone": default_phone,
        "default_sender_name": settings.DEFAULT_SENDER_NAME or "Sree",
        "minutes_used": get_total_minutes_used(),
        "calls_today": get_calls_today_count(),
        "max_calls_per_day": settings.MAX_DAILY_CALLS,
        "max_daily_calls": settings.MAX_DAILY_CALLS,
    }


@app.api_route("/twiml/wish/{reminder_id}", methods=["GET", "POST"])
async def twiml_wish_endpoint(reminder_id: int, request: Request) -> Response:
    safe_headers = {k: v for k, v in request.headers.items() if k.lower() not in ("authorization", "cookie")}
    logger.info(f"Incoming /twiml/wish/{reminder_id}: method={request.method} url={request.url} headers={safe_headers}")

    auth_token = (settings.TWILIO_AUTH_TOKEN or "").strip().strip('"').strip("'")
    if auth_token:
        signature = request.headers.get("X-Twilio-Signature", "")
        validator = RequestValidator(auth_token)
        form_data = dict(await request.form()) if request.method == "POST" else {}
        req_url = str(request.url)
        valid = validator.validate(req_url, form_data, signature)
        if not valid:
            # ngrok often terminates TLS and forwards http:// internally; check PUBLIC_BASE_URL too
            pub = (settings.PUBLIC_BASE_URL or "").strip().rstrip("/")
            alt_url = f"{pub}/twiml/wish/{reminder_id}" if pub else req_url
            if req_url.find("?") != -1:
                alt_url += "?" + req_url.split("?", 1)[1]
            valid_alt = validator.validate(alt_url, form_data, signature)
            if valid_alt:
                logger.info(f"X-Twilio-Signature validated using PUBLIC_BASE_URL ({alt_url})")
            else:
                logger.warning(
                    f"X-Twilio-Signature validation FAILED for /twiml/wish/{reminder_id}. "
                    f"Tested req_url='{req_url}' and alt_url='{alt_url}'. "
                    f"Possible causes: wrong TWILIO_AUTH_TOKEN or ngrok host/scheme mismatch."
                )
                raise HTTPException(status_code=403, detail="Invalid Twilio signature")
        else:
            logger.info(f"X-Twilio-Signature validated for /twiml/wish/{reminder_id}")

    reminder = get_reminder_by_id(reminder_id)
    if not reminder:
        raise HTTPException(status_code=404, detail="Reminder not found")

    raw_wish = (
        (reminder.get("custom_message") or "").strip()
        or (reminder.get("generated_wish") or "").strip()
        or build_default_wish_text(
            reminder.get("title", ""),
            reminder.get("category", "General"),
            reminder.get("date", ""),
            reminder.get("time", ""),
        )
    )
    if re.search(r"[\u0B80-\u0BFF]", raw_wish):
        logger.info(f"Tamil characters detected in wish for reminder {reminder_id}; Twilio <Say> falls back to Polly.Aditi (en-IN).")

    safe_wish = sanitize_twiml_text(raw_wish)
    twiml_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<Response><Pause length="1"/><Say voice="Polly.Aditi">{safe_wish}</Say></Response>'
    )
    logger.info(f"Returning TwiML for /twiml/wish/{reminder_id}: {twiml_xml}")
    return Response(content=twiml_xml, media_type="application/xml")


@app.get("/reminders/due")
async def list_due_reminders() -> List[Dict[str, Any]]:
    now_ist = datetime.now(IST_TZ)
    return get_due_reminders(now_ist.strftime("%Y-%m-%d"), now_ist.strftime("%H:%M"))


@app.post("/api/reminders/{reminder_id}/call-now")
@app.post("/api/reminders/{reminder_id}/test-call")
async def test_reminder_call_now(reminder_id: int):
    try:
        reminder = get_reminder_by_id(reminder_id)
        if not reminder:
            raise HTTPException(status_code=404, detail="Reminder not found.")
        raw_phone = (
            reminder.get("phone_number")
            or settings.USER_PHONE_NUMBER
            or settings.TRIAL_VERIFIED_NUMBER
            or "+917708656064"
        ).strip()
        try:
            e164_phone = validate_e164(raw_phone, default_region="IN")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

        sender_name = (reminder.get("sender_name") or settings.DEFAULT_SENDER_NAME or "Sree").strip()
        job_id = f"bday-test-{reminder_id}-{uuid.uuid4().hex[:8]}"
        create_scheduled_call(
            {
                "reminder_id": reminder_id,
                "job_id": job_id,
                "recipient_name": reminder.get("title") or "Friend",
                "recipient_phone": e164_phone,
                "sender_name": sender_name,
                "custom_message": reminder.get("custom_message") or reminder.get("generated_wish"),
                "scheduled_at": datetime.now(ZoneInfo("UTC")).isoformat(),
                "status": "pending",
            }
        )
        result = await _execute_scheduled_birthday_call(
            job_id=job_id,
            recipient_phone=e164_phone,
            recipient_name=reminder.get("title") or "Friend",
            sender_name=sender_name,
            custom_message=reminder.get("custom_message") or reminder.get("generated_wish"),
            event_title=reminder.get("title"),
            call_type=reminder.get("call_type") or "voice_text_to_speech",
            attempt=2,
            reminder_id=reminder_id,
        )
        return result
    except HTTPException:
        raise
    except Exception as exc:
        logger.error(f"Error in /api/reminders/{reminder_id}/call-now:\n{traceback.format_exc()}")
        return JSONResponse(status_code=500, content={"detail": str(exc)})


@app.post("/api/reminders/{reminder_id}/wish-played")
async def set_wish_played(reminder_id: int) -> Dict[str, Any]:
    if not mark_wish_played(reminder_id):
        raise HTTPException(status_code=404, detail="Reminder not found")
    return {"status": "ok", "id": reminder_id, "wish_played": 1}

@app.post("/api/parse")
async def parse_transcript_rest(payload: Dict[str, Any]) -> Dict[str, Any]:
    transcript = (payload.get("transcript") or "").strip()
    lang = payload.get("lang", "en")
    if not transcript:
        return {"type": "ignored", "transcript": ""}
    try:
        parser = GeminiSemanticParser()
        intent = await parser.parse(transcript, lang, get_reminders())
        date_str = ""
        time_str = "09:00"
        if intent.due_datetime_ist:
            try:
                dt = datetime.fromisoformat(intent.due_datetime_ist)
                date_str = dt.strftime("%Y-%m-%d")
                time_str = dt.strftime("%H:%M")
            except ValueError:
                pass
        return {
            "type": "final",
            "transcript": transcript,
            "action": intent.action,
            "title": intent.title,
            "category": intent.category,
            "date": date_str,
            "time": time_str,
            "repeat": rrule_to_repeat_label(intent.recurrence_rrule),
            "is_birthday_call": intent.is_birthday_call,
            "recipient_name": intent.recipient_name,
            "recipient_phone": intent.recipient_phone,
            "sender_name": intent.sender_name,
            "custom_message": intent.custom_message,
            "wish_text": intent.wish_text,
            "intent": intent.model_dump(),
        }
    except Exception as exc:
        logger.exception(f"REST /api/parse error: {exc}")
        return {"type": "error", "message": "Unable to parse transcript."}

@app.get("/api/reminders")
async def list_reminders() -> List[Dict[str, Any]]:
    return get_reminders()

@app.post("/api/reminders")
async def save_reminder(reminder: ReminderSchema) -> Dict[str, Any]:
    e164_phone = None
    scheduled_dt = None

    if not reminder.date.strip():
        reminder.date = datetime.now(IST_TZ).strftime("%Y-%m-%d")
    if not reminder.time.strip():
        reminder.time = "09:00"
    if not reminder.title.strip():
        if reminder.is_birthday_call:
            r_name = (reminder.recipient_name or "Friend").strip() or "Friend"
            reminder.title = f"Birthday Call for {r_name}"
        else:
            reminder.title = "Untitled Reminder"

    if reminder.is_birthday_call:
        if settings.TRIAL_MODE:
            raise HTTPException(
                status_code=400,
                detail="AI call requires a paid Twilio account",
            )
        if not reminder.call_consent:
            raise HTTPException(
                status_code=400,
                detail="Consent is required: please confirm you have permission to call this number.",
            )

    raw_phone = (reminder.phone_number or reminder.recipient_phone or "").strip()
    if not raw_phone:
        first_verified = (settings.TWILIO_VERIFIED_NUMBERS or "").split(",")[0].strip()
        raw_phone = (
            settings.USER_PHONE_NUMBER
            or settings.TRIAL_VERIFIED_NUMBER
            or first_verified
            or "+917708656064"
        ).strip()
    if raw_phone:
        try:
            e164_phone = validate_e164(raw_phone, default_region="IN")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

        if settings.TRIAL_MODE and not is_verified_trial_number(e164_phone):
            raise HTTPException(
                status_code=400,
                detail=(
                    "Trial accounts can only call verified numbers. Verify it in Twilio Console "
                    "(Verified Caller IDs), then add it to TWILIO_VERIFIED_NUMBERS."
                ),
            )

        reminder.phone_number = e164_phone
        try:
            scheduled_dt = datetime.fromisoformat(f"{reminder.date}T{reminder.time}:00").replace(
                tzinfo=IST_TZ
            )
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid date or time for scheduled call.")
    elif reminder.is_birthday_call:
        raise HTTPException(status_code=400, detail="Phone number is required for an AI birthday call.")

    saved = create_reminder(reminder.model_dump())
    logger.info(f"Reminder created with ID: {saved.get('id')}")

    if not (reminder.custom_message or "").strip() and saved.get("id"):
        async def _bg_gen_wish(rid: int, r_title: str, r_cat: str, r_date: str, r_time: str):
            text = await _generate_ai_wish_text(r_title, r_cat, r_date, r_time, "English with a warm Indian tone")
            update_reminder_generated_wish(rid, text)
        asyncio.create_task(_bg_gen_wish(saved["id"], saved["title"], saved["category"], saved["date"], saved["time"]))

    if e164_phone and scheduled_dt:
        job_id = f"bday-call-{saved['id']}-{uuid.uuid4().hex[:8]}"
        recipient_name = (reminder.recipient_name or reminder.title or "Friend").strip()
        sender_name = (reminder.sender_name or "a friend").strip()

        create_scheduled_call(
            {
                "reminder_id": saved["id"],
                "job_id": job_id,
                "recipient_name": recipient_name,
                "recipient_phone": e164_phone,
                "sender_name": sender_name,
                "custom_message": reminder.custom_message,
                "scheduled_at": scheduled_dt.isoformat(),
                "status": "pending",
            }
        )

        scheduler.add_job(
            _execute_scheduled_birthday_call,
            "date",
            run_date=scheduled_dt,
            id=job_id,
            replace_existing=True,
            args=[
                job_id,
                e164_phone,
                recipient_name,
                sender_name,
                reminder.custom_message,
                reminder.title,
            ],
        )
        saved["call_status"] = {
            "status": "scheduled",
            "job_id": job_id,
            "scheduled_at": scheduled_dt.isoformat(),
            "to": e164_phone,
            "message": f"Call scheduled for {recipient_name} ({e164_phone}) at {scheduled_dt.strftime('%Y-%m-%d %H:%M IST')}.",
        }

    return saved


@app.get("/api/birthday-calls")
async def list_birthday_calls() -> Dict[str, Any]:
    calls = get_scheduled_calls()
    active_jobs = [
        {"id": job.id, "next_run_time": job.next_run_time.isoformat() if job.next_run_time else None}
        for job in scheduler.get_jobs()
    ]
    return {"calls": calls, "scheduler_jobs": active_jobs}


@app.post("/api/birthday-calls/test")
async def test_birthday_call(payload: TestBirthdayCallRequest) -> Dict[str, Any]:
    if not payload.call_consent:
        raise HTTPException(
            status_code=400,
            detail="Consent is required: please confirm you have permission to call this number.",
        )
    try:
        e164_phone = validate_e164(payload.recipient_phone, default_region="IN")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    job_id = f"bday-test-{uuid.uuid4().hex[:8]}"
    create_scheduled_call(
        {
            "reminder_id": None,
            "job_id": job_id,
            "recipient_name": payload.recipient_name.strip() or "Friend",
            "recipient_phone": e164_phone,
            "sender_name": payload.sender_name.strip() or "a friend",
            "custom_message": payload.custom_message,
            "scheduled_at": datetime.now(IST_TZ).isoformat(),
            "status": "pending",
        }
    )

    result = await _execute_scheduled_birthday_call(
        job_id,
        e164_phone,
        payload.recipient_name.strip() or "Friend",
        payload.sender_name.strip() or "a friend",
        payload.custom_message,
        payload.event_title,
    )
    if result.get("status") == "failed":
        raise HTTPException(status_code=400, detail=result.get("message", "Call failed"))
    return result


class AIWishStartRequest(BaseModel):
    reminder_id: int
    sdp: Optional[str] = None
    type: Optional[str] = None
    pc_id: Optional[str] = None


@app.post("/ai-wish/start")
async def start_ai_wish_session(payload: AIWishStartRequest) -> Dict[str, Any]:
    reminder = get_reminder_by_id(payload.reminder_id)
    if not reminder:
        raise HTTPException(status_code=404, detail="Reminder not found.")

    try:
        validate_pipecat_keys()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    if payload.sdp and payload.type:
        webrtc_conn = SmallWebRTCConnection()
        await webrtc_conn.initialize(sdp=payload.sdp, type=payload.type)

        async def _run_bot():
            try:
                await run_ai_wish_bot(webrtc_conn, reminder)
            except Exception as exc:
                logger.exception(f"Pipecat AI wish bot error for reminder {payload.reminder_id}: {exc}")

        asyncio.create_task(_run_bot())
        answer = webrtc_conn.get_answer()
        return {
            "status": "connected",
            "reminder_id": payload.reminder_id,
            "sdp": answer["sdp"],
            "type": answer["type"],
            "pc_id": answer.get("pc_id"),
        }

    return {"status": "ready", "reminder": reminder}


@app.post("/api/twilio/status-callback")
async def twilio_status_callback(
    CallSid: str = Form(...),
    CallStatus: str = Form(...),
    CallDuration: Optional[str] = Form(default=None),
    To: Optional[str] = Form(default=None),
) -> Dict[str, Any]:
    msg = f"Twilio status: {CallStatus}"
    if CallDuration:
        msg += f" (duration: {CallDuration}s)"
    updated = update_scheduled_call_by_sid(
        call_sid=CallSid,
        status=CallStatus.lower(),
        result_message=msg,
    )
    logger.info(f"Twilio status callback: sid={CallSid} status={CallStatus} to={To} updated={updated}")
    return {"status": "ok", "call_sid": CallSid, "call_status": CallStatus.lower()}

@app.delete("/api/reminders/{reminder_id}")
async def remove_reminder(reminder_id: int) -> Dict[str, Any]:
    success = delete_reminder(reminder_id)
    if not success:
        raise HTTPException(status_code=404, detail="Reminder not found")
    logger.info(f"Reminder deleted with ID: {reminder_id}")
    return {"status": "deleted", "id": reminder_id}

@app.websocket("/ws/voice")
async def voice_stream_endpoint(websocket: WebSocket, lang: str = Query(default="en")):
    await websocket.accept()
    selected_lang = lang if lang in LANGUAGE_ROUTING else "en"
    route = LANGUAGE_ROUTING[selected_lang]
    logger.info(f"WebSocket voice client connected (lang={selected_lang}, provider={route['provider']})")

    semantic_parser = GeminiSemanticParser()
    session_state = {"in_clarification": False}

    # Route Tamil & Hindi (or EN when EN_STT_PROVIDER=sarvam) to Sarvam AI STT
    use_sarvam_for_en = selected_lang == "en" and settings.EN_STT_PROVIDER == "sarvam"
    if route["provider"] == "sarvam" or use_sarvam_for_en:
        sarvam_lang = "en-IN" if use_sarvam_for_en else route["language"]
        if not settings.SARVAM_API_KEY:
            await websocket.send_json({
                "type": "error",
                "message": "SARVAM_API_KEY is not configured on the server.",
            })
            await websocket.close()
            return

        audio_buffer = bytearray()
        try:
            while True:
                message = await websocket.receive()
                if "bytes" in message and message["bytes"]:
                    audio_buffer.extend(message["bytes"])
                    await websocket.send_json({
                        "type": "interim",
                        "text": "Listening...",
                        "is_final": False,
                    })
                elif "text" in message and message["text"]:
                    try:
                        payload = json.loads(message["text"])
                    except Exception:
                        payload = {"type": message["text"]}
                    if payload.get("type") in ["stop", "finish", "flush"]:
                        if audio_buffer:
                            try:
                                transcript = await transcribe_with_sarvam(
                                    bytes(audio_buffer), sarvam_lang
                                )
                                if transcript:
                                    await websocket.send_json({
                                        "type": "interim",
                                        "text": transcript,
                                        "is_final": True,
                                    })
                                    await process_final_utterance(
                                        websocket,
                                        transcript,
                                        "sarvam",
                                        selected_lang,
                                        semantic_parser,
                                        session_state,
                                    )
                                else:
                                    await websocket.send_json({
                                        "type": "ignored",
                                        "transcript": "",
                                    })
                            except Exception as exc:
                                logger.exception(f"Sarvam STT / Gemini error: {exc}")
                                await websocket.send_json({
                                    "type": "error",
                                    "message": "Sorry, I couldn't process that audio. Please try again.",
                                })
                        break
        except WebSocketDisconnect:
            logger.info("WebSocket voice client disconnected (Sarvam route)")
        except Exception as exc:
            logger.error(f"WebSocket error (Sarvam route): {exc}")
        return

    # Route English to Deepgram REST API (same clean MediaRecorder buffer as Sarvam)
    if route["provider"] == "deepgram":
        deepgram_key = (settings.DEEPGRAM_API_KEY or "").strip().strip('"').strip("'")
        if not deepgram_key:
            await websocket.send_json({
                "type": "error",
                "message": "DEEPGRAM_API_KEY is not configured on the server.",
            })
            await websocket.close()
            return

        audio_buffer = bytearray()
        try:
            while True:
                message = await websocket.receive()
                if "bytes" in message and message["bytes"]:
                    audio_buffer.extend(message["bytes"])
                    await websocket.send_json({
                        "type": "interim",
                        "text": "Listening...",
                        "is_final": False,
                    })
                elif "text" in message and message["text"]:
                    try:
                        payload = json.loads(message["text"])
                    except Exception:
                        payload = {"type": message["text"]}
                    if payload.get("type") in ["stop", "finish", "flush"]:
                        if audio_buffer:
                            try:
                                async with httpx.AsyncClient(timeout=30.0) as client:
                                    resp = await client.post(
                                        "https://api.deepgram.com/v1/listen",
                                        params={
                                            "model": "nova-2",
                                            "language": "en-IN",
                                            "smart_format": "true",
                                            "punctuate": "true",
                                        },
                                        headers={
                                            "Authorization": f"Token {deepgram_key}",
                                            "Content-Type": "audio/webm",
                                        },
                                        content=bytes(audio_buffer),
                                    )
                                    if resp.status_code >= 400:
                                        raise RuntimeError(f"Deepgram API HTTP {resp.status_code}: {resp.text}")
                                    res_json = resp.json()
                                    channels = res_json.get("results", {}).get("channels", [])
                                    alts = channels[0].get("alternatives", []) if channels else []
                                    transcript = alts[0].get("transcript", "").strip() if alts else ""

                                if transcript:
                                    await websocket.send_json({
                                        "type": "interim",
                                        "text": transcript,
                                        "is_final": True,
                                    })
                                    await process_final_utterance(
                                        websocket,
                                        transcript,
                                        "deepgram",
                                        selected_lang,
                                        semantic_parser,
                                        session_state,
                                    )
                                else:
                                    await websocket.send_json({
                                        "type": "ignored",
                                        "transcript": "",
                                    })
                            except Exception as exc:
                                logger.exception(f"Deepgram STT / Gemini error: {exc}")
                                await websocket.send_json({
                                    "type": "error",
                                    "message": "Sorry, I couldn't process that audio. Please try again.",
                                })
                        break
        except WebSocketDisconnect:
            logger.info("WebSocket voice client disconnected (Deepgram route)")
        except Exception as exc:
            logger.error(f"WebSocket error (Deepgram route): {exc}")
        return

    async def receive_from_deepgram():
        try:
            async for raw_msg in dg_connection.ws:
                data = json.loads(raw_msg)
                if data.get("type") != "Results":
                    continue

                channel = data.get("channel", {})
                alternatives = channel.get("alternatives", [])
                if not alternatives:
                    continue

                transcript = alternatives[0].get("transcript", "").strip()
                is_final = bool(data.get("is_final", False))
                speech_final = bool(data.get("speech_final", False))

                if transcript:
                    if not is_final:
                        preview = " ".join(utterance_buffer + [transcript]).strip()
                        await websocket.send_json({
                            "type": "interim",
                            "text": preview,
                            "is_final": False,
                        })
                    else:
                        utterance_buffer.append(transcript)
                        full_utterance = " ".join(utterance_buffer).strip()
                        await websocket.send_json({
                            "type": "interim",
                            "text": full_utterance,
                            "is_final": True,
                        })

                        if speech_final or is_final:
                            try:
                                await process_final_utterance(
                                    websocket,
                                    full_utterance,
                                    "deepgram",
                                    selected_lang,
                                    semantic_parser,
                                    session_state,
                                )
                                utterance_buffer.clear()
                            except Exception as parse_err:
                                logger.error(f"Gemini semantic parsing error: {parse_err}")
                                await websocket.send_json({
                                    "type": "error",
                                    "message": "Failed to parse reminder intent.",
                                })
        except websockets.exceptions.ConnectionClosed:
            pass
        except Exception as exc:
            logger.error(f"Deepgram receive loop error: {exc}")

    dg_task = asyncio.create_task(receive_from_deepgram())

    try:
        while True:
            message = await websocket.receive()
            if "bytes" in message and message["bytes"]:
                await dg_connection.send_audio(message["bytes"])
            elif "text" in message and message["text"]:
                try:
                    payload = json.loads(message["text"])
                except Exception:
                    payload = {"type": message["text"]}
                if payload.get("type") in ["stop", "finish", "flush"]:
                    await dg_connection.finish()
                    break
    except WebSocketDisconnect:
        logger.info("WebSocket voice client disconnected")
    except Exception as exc:
        logger.error(f"WebSocket error: {exc}")
    finally:
        await dg_connection.finish()
        dg_task.cancel()
        try:
            await dg_task
        except asyncio.CancelledError:
            pass

app.mount("/static", StaticFiles(directory="static"), name="static")

@app.get("/")
async def serve_index():
    return FileResponse("static/index.html")

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host=settings.HOST, port=settings.PORT, reload=False)
