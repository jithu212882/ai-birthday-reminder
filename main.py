import asyncio
import json
import logging
import re
import uuid
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, Dict, List, Optional
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import httpx
import websockets
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import FastAPI, HTTPException, Query, Response, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app.config import settings
from app.database import (
    create_reminder,
    create_scheduled_call,
    delete_reminder,
    get_reminders,
    get_scheduled_calls,
    init_db,
    update_reminder,
    update_scheduled_call_status,
)
from birthday_caller import trigger_birthday_call, validate_e164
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


async def _execute_scheduled_birthday_call(
    job_id: str,
    recipient_phone: str,
    recipient_name: str,
    sender_name: str,
    custom_message: Optional[str],
) -> Dict[str, Any]:
    result = await asyncio.to_thread(
        trigger_birthday_call,
        recipient_phone=recipient_phone,
        recipient_name=recipient_name,
        sender_name=sender_name,
        custom_message=custom_message,
    )
    new_status = "completed" if result.get("status") == "initiated" else "failed"
    update_scheduled_call_status(
        job_id=job_id,
        status=new_status,
        result_message=result.get("message"),
        call_sid=result.get("call_sid"),
    )
    return result


class TestBirthdayCallRequest(BaseModel):
    recipient_name: str
    recipient_phone: str
    sender_name: str = "a friend"
    custom_message: Optional[str] = None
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

            if (sched_dt - now_ist).total_seconds() <= 60:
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

    gemini_key = (settings.GEMINI_API_KEY or "").strip().strip('"').strip("'")
    if gemini_key:
        logger.info(f"Gemini Key Loaded: {gemini_key[:6]}... (len={len(gemini_key)})")
        if not gemini_key.startswith("AIza"):
            logger.warning("GEMINI_API_KEY does not start with 'AIza' — expected a Google AI Studio API key.")
    else:
        logger.warning("Gemini Key Loaded: <empty>")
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
    }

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

    if reminder.is_birthday_call:
        if not reminder.call_consent:
            raise HTTPException(
                status_code=400,
                detail="Consent is required: please confirm you have permission to call this number.",
            )
        try:
            e164_phone = validate_e164(reminder.recipient_phone or "", default_region="IN")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

        try:
            scheduled_dt = datetime.fromisoformat(f"{reminder.date}T{reminder.time}:00").replace(
                tzinfo=IST_TZ
            )
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid date or time for scheduled call.")

    saved = create_reminder(reminder.model_dump())
    logger.info(f"Reminder created with ID: {saved.get('id')}")

    if reminder.is_birthday_call and e164_phone and scheduled_dt:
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

        now_ist = datetime.now(IST_TZ)
        if (scheduled_dt - now_ist).total_seconds() <= 60:
            call_result = await _execute_scheduled_birthday_call(
                job_id,
                e164_phone,
                recipient_name,
                sender_name,
                reminder.custom_message,
            )
            saved["call_status"] = call_result
        else:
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
                ],
            )
            saved["call_status"] = {
                "status": "scheduled",
                "job_id": job_id,
                "scheduled_at": scheduled_dt.isoformat(),
                "to": e164_phone,
                "message": f"AI birthday call scheduled for {recipient_name} ({e164_phone}) at {scheduled_dt.strftime('%Y-%m-%d %H:%M IST')}.",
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
    )
    if result.get("status") == "failed":
        raise HTTPException(status_code=400, detail=result.get("message", "Call failed"))
    return result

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
