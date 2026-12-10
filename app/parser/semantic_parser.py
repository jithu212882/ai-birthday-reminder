import json
import logging
from datetime import datetime
from typing import Any, Dict, List, Literal, Optional
from zoneinfo import ZoneInfo
from dateutil.parser import isoparse
from dateutil.rrule import rrulestr
from google import genai
from google.genai import types
from pydantic import BaseModel, Field
from app.config import settings

logger = logging.getLogger("app.parser.semantic")
IST_TZ = ZoneInfo("Asia/Kolkata")

class ReminderIntent(BaseModel):
    action: Literal["create", "update", "delete", "query", "ignore"] = Field(
        description="The intended operation: create, update, delete, query, or ignore (if conversational chatter or noise with zero reminder intent)."
    )
    target_reminder_id: Optional[int] = Field(
        default=None,
        description="Exact ID matched from active reminders in reminders.db when action is update or delete, else null."
    )
    title: str = Field(
        default="",
        description="Clean, concise English title preserving Indian proper nouns and kinship terms naturally."
    )
    occasion_type: Literal["birthday", "anniversary", "festival", "celebration_prep", "other"] = Field(
        default="other",
        description="Type of occasion: birthday, anniversary, festival, celebration_prep, or other."
    )
    honoree_name: Optional[str] = Field(
        default=None,
        description="Extracted person/couple name or kinship title, or null."
    )
    due_datetime_ist: Optional[str] = Field(
        default=None,
        description="Resolved ISO 8601 timestamp in Asia/Kolkata (+05:30), or null if date is missing/ambiguous."
    )
    recurrence_rrule: Optional[str] = Field(
        default=None,
        description="Valid iCalendar RRULE string ('FREQ=YEARLY' for birthdays, anniversaries, and annual festivals unless one-time celebration_prep), else null."
    )
    category: Literal["Work", "Personal", "Health", "Finance", "General"] = Field(
        default="General",
        description="Category mapped strictly to: Work, Personal, Health, Finance, or General."
    )
    needs_clarification: bool = Field(
        default=False,
        description="True if calendar date is missing/ambiguous, or if update/delete target is ambiguous/missing."
    )
    clarification_question: Optional[str] = Field(
        default=None,
        description="Short, natural follow-up question in the user's selected language (en, ta, or hi) when needs_clarification is true, else null."
    )
    is_birthday_call: bool = Field(
        default=False,
        description="True ONLY if the user explicitly asks to place/schedule an AI birthday wish phone call to someone."
    )
    recipient_name: Optional[str] = Field(
        default=None,
        description="Name of the birthday call recipient if is_birthday_call is true, else null."
    )
    recipient_phone: Optional[str] = Field(
        default=None,
        description="Phone number of the birthday call recipient as spoken/typed, else null."
    )
    sender_name: Optional[str] = Field(
        default=None,
        description="Name of the sender/caller on whose behalf the birthday call is placed, if stated, else null."
    )
    custom_message: Optional[str] = Field(
        default=None,
        description="Custom birthday wish message if stated by the user, else null."
    )
    wish_text: Optional[str] = Field(
        default=None,
        description="Optional spoken wish text extracted from the user's utterance (e.g. 'wish her happy birthday da chellam'), else null."
    )

def validate_rrule(rrule_str: Optional[str]) -> Optional[str]:
    if not rrule_str:
        return None
    cleaned = rrule_str.strip()
    if cleaned.upper().startswith("RRULE:"):
        cleaned = cleaned[6:].strip()
    try:
        rrulestr(cleaned)
        return cleaned
    except Exception as exc:
        logger.warning(f"Invalid RRULE discarded '{rrule_str}': {exc}")
        return None

def validate_ist_datetime(dt_str: Optional[str]) -> Optional[str]:
    if not dt_str:
        return None
    try:
        parsed = isoparse(dt_str.strip())
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=IST_TZ)
        else:
            parsed = parsed.astimezone(IST_TZ)
        return parsed.isoformat()
    except Exception as exc:
        logger.warning(f"Invalid due_datetime_ist discarded '{dt_str}': {exc}")
        return None

def rrule_to_repeat_label(rrule_str: Optional[str]) -> str:
    if not rrule_str:
        return "None"
    upper = rrule_str.upper()
    if "FREQ=YEARLY" in upper:
        return "Yearly"
    if "FREQ=MONTHLY" in upper:
        return "Monthly"
    if "FREQ=WEEKLY" in upper:
        return "Weekly"
    if "FREQ=DAILY" in upper:
        return "Daily"
    return "Custom"

class GeminiSemanticParser:
    def __init__(self, api_key: Optional[str] = None, model_name: Optional[str] = None):
        self.model_name = model_name or settings.GEMINI_MODEL or "gemini-3-flash-preview"
        project = (settings.GOOGLE_CLOUD_PROJECT or "").strip()
        location = (settings.GOOGLE_CLOUD_LOCATION or "us-central1").strip()
        self.client = genai.Client(vertexai=True, project=project, location=location) if project else None

    def _build_system_instruction(self, lang: str, active_reminders: List[Dict[str, Any]]) -> str:
        now_ist = datetime.now(IST_TZ)
        lang_names = {"en": "English", "ta": "Tamil", "hi": "Hindi"}
        selected_lang = lang_names.get(lang, "English")

        reminders_context = "None"
        if active_reminders:
            lines = []
            for r in active_reminders[:25]:
                lines.append(
                    f"- ID {r['id']}: \"{r['title']}\" | {r['date']} {r['time']} | Category: {r['category']} | Repeat: {r.get('repeat', 'None')}"
                )
            reminders_context = "\n".join(lines)

        return f"""You are a Zero-Hallucination Multilingual Voice Extraction Engine for a reminder assistant.
Current IST Date & Time: {now_ist.strftime('%Y-%m-%d %H:%M:%S (%A)')} (Asia/Kolkata, +05:30).
User's Selected Language: {selected_lang} ({lang}).

Existing Active Reminders in Database:
{reminders_context}

1. STRICT GROUNDING & ANTI-HALLUCINATION RULES:
- Extract ONLY entities, names, dates, and actions explicitly stated or unambiguously implied by the transcript and active reminders context.
- Treat ANY declarative utterance containing a clear date/time + person/event/task—even WITHOUT an explicit command verb like "remind" or "set" (e.g., "January 14 Krishnavoda birthday.", "Tomorrow 5pm dentist", "Friday meeting with Arun")—as `action="create"`.
- Extract possessive/kinship Tamil/Tanglish names cleanly (e.g., "Krishnavoda birthday" -> `title="Krishna's Birthday"`, `honoree_name="Krishna"`, `occasion_type="birthday"`, `category="Personal"`, `recurrence_rrule="FREQ=YEARLY"`).
- Reserve `action="ignore"` STRICTLY for pure filler, noise, or greetings with NO event, task, or date (e.g., "hello", "testing", "one two three"). NEVER fabricate a task.
- Do NOT invent people's names, phone numbers, locations, or dates that were not spoken.
- For `update` or `delete`, match `target_reminder_id` strictly from the active reminders list above. If multiple match or none match, set `needs_clarification=true`.

2. TIME & RELATIVE DATE LEXICON (EN / Tamil / Tanglish / Hindi / Hinglish):
- Days: `today / innaiku / inru / aaj`, `tomorrow / naalaiku / nalai / kal`, `day after tomorrow / naalanniku / marunaal / parson`, `next week / adutha vaaram / agle hafte`, `this weekend / intha weekend / is weekend`, `month end / maasa kadaisi / mahine ke end mein`.
- Tamil Ordinal Dates & Months: `intha maasam / indha madham` (current month), `adutha maasam / adutha madham` (next month, properly rolling over the year from December to January), `varra / varum` (upcoming), and ordinal dates like `1st / 1 ahm thethi / 25 ahm thyedhi` (25th of the specified month).
- Indian Day-Part Defaults (when exact hour is omitted):
  * Morning (`morning / kaalaila / kaalai / subah / savere`) -> `09:00:00+05:30`
  * Afternoon (`afternoon / madhiyam / dopahar`) -> `13:00:00+05:30`
  * Evening (`evening / saayangaalam / maala / shaam`) -> `18:00:00+05:30`
  * Night (`night / raathiri / iravu / raat`) -> `21:00:00+05:30`
- Midnight Wish Rule: `12 AM / midnight / night 12 / raathiri 12 manikku / raat 12 baje` -> `00:00:00+05:30` on the start of the target celebration date.
- If a valid date IS provided without a clock time, default to `09:00:00+05:30` and set `needs_clarification=false` (unless the reminder topic/title itself is missing).
- If the calendar date is missing or ambiguous, set `due_datetime_ist=null`, `needs_clarification=true`, and ask a short follow-up in {selected_lang}.
- If the user specifies a valid date/time (e.g., "adutha maasam 25 ahm thyedhi reminder set pannu") WITHOUT stating what the reminder is about, set `needs_clarification=true` and ask a brief follow-up question in {selected_lang} (e.g., "Antha naal enna reminder set pannanum?") instead of saving a generic "Reminder" title.
- Recurrence Cues: `every year / varusham varusham / har saal` -> `FREQ=YEARLY`; `every month / maasam maasam / har mahine` -> `FREQ=MONTHLY`; `every week / vaaram vaaram / har hafte` -> `FREQ=WEEKLY`; `every day / daily / dhinamum / roz` -> `FREQ=DAILY`.

3. CELEBRATION, MILESTONE, FESTIVAL & PREP LEXICON:
- Birthdays (`occasion_type="birthday"`, `FREQ=YEARLY`): `birthday`, `bday`, `b-day`, `piranthanaal` (பிறந்தநாள்), `pirantha naal`, `janamdin` (जन्मदिन), `salgirah`, `turning 18/25/30/50`, `first birthday`, `1st bday`.
- Anniversaries (`occasion_type="anniversary"`, `FREQ=YEARLY`): `anniversary`, `wedding anniversary`, `marriage anniversary`, `kalyana naal` (கல்யாண நாள்), `thirumana naal`, `shaadi ki salgirah` (शादी की सालगिरह), `engagement anniversary`, `work anniversary`.
- Cultural & Family Milestones (`occasion_type="other"` or `"festival"`): `valai kaappu` (வளைகாப்பு), `seemantham`, `godh bharai`, `grahapravesam` (கிரகப்பிரவேசம்), `griha pravesh`, `manjal neerattu vizha`, `naamkaran`, `mundan` / `mottai`, `engagement` / `nichayathartham`, `retirement`, `graduation`, `farewell`, `reunion`, `get-together`.
- Indian Festivals (`occasion_type="festival"`, `FREQ=YEARLY`): `Pongal`, `Mattu Pongal`, `Kaanum Pongal`, `Deepavali`, `Diwali`, `Tamil New Year`, `Puthandu`, `Varusha Pirappu`, `Onam`, `Vishu`, `Eid`, `Ramzan`, `Bakrid`, `Christmas`, `Navratri`, `Dussehra`, `Ayudha Pooja`, `Saraswati Pooja`, `Holi`, `Raksha Bandhan`, `Rakhi`, `Ganesh Chaturthi`, `Vinayagar Chaturthi`, `Karthigai Deepam`, `Maha Shivaratri`, `Janmashtami`, `Krishna Jayanthi`.
- Celebration Prep (`occasion_type="celebration_prep"`, one-time `recurrence_rrule=null`): `cake order / cake vaanganum / cake lena hai`, `gift vaanganum / gift buy / gift lena hai`, `bouquet / flowers / poo vaanganum`, `dinner reservation / table book`, `dress / saree / outfit pickup / tailor`, `invitation card / patthirikai`, `sweets / mithai`, `decoration / balloons`, `surprise party`, `wish pannanum / call panni wish pannanum / message anuppanum`.

4. INDIAN KINSHIP & HONORIFICS (preserve naturally in `title` and `honoree_name`):
- Tamil/South Indian: `Amma`, `Appa`, `Anna`, `Akka`, `Thambi`, `Thangachi`, `Anni`, `Athimber`, `Mama`, `Mami`, `Chithi`, `Chithappa`, `Periyamma`, `Periyappa`, `Thatha`, `Paati`, `Aaya`, `Machan`, `Machi`.
- Hindi/North Indian: `Mummy`, `Papa`, `Bhai`, `Bhaiya`, `Didi`, `Bhabhi`, `Jiju`, `Chacha`, `Chachi`, `Tau`, `Tai`, `Mama`, `Mami`, `Bua`, `Fufa`, `Dada`, `Dadi`, `Nana`, `Nani`.
- Respectful Titles: `Sir`, `Madam`, `Boss`, `Doctor`.

5. GENERAL DAILY REMINDER LEXICON:
- Finance (`category="Finance"`): `EMI`, `GPay`, `PhonePe`, `Paytm`, `UPI`, `rent`, `vaadagai`, `kiraya`, `EB bill`, `current bill`, `electricity bill`, `water bill`, `credit card`, `insurance`, `renewal`, `tax`, `fees`, `transfer`, `salary`.
- Health (`category="Health"`): `doctor`, `dentist`, `appointment`, `tablet`, `medicine`, `marundhu` (மருந்து), `dawai` (दवाई), `checkup`, `scan`, `blood test`, `lab test`, `vaccination`.
- Work (`category="Work"`): `meeting`, `standup`, `sync`, `client call`, `demo`, `deadline`, `deploy`, `deployment`, `submit`, `submission`, `interview`, `presentation`.

6. PHONETIC STT TYPO NORMALIZATION & FILLER STRIPPING:
- Normalize: `"b day" / "be day"` -> `Birthday`, `"anniversery"` -> `Anniversary`, `"pirantha nal"` -> `Birthday`, `"kalyana nal"` -> `Wedding Anniversary`, `"bouque"` -> `Bouquet`, `"ji pe"` -> `GPay`, `"vaanga" / "vaanganum"` -> `Buy`, `"anuppanum"` -> `Send`.
- Tanglish Create Command Slips: Treat `"accept பண்ணேன்" / "accept pannu" / "set பண்ணேன்" / "remind set"` (common Sarvam AI Tanglish misrecognitions of "remind set pannu") as valid `action="create"` reminder commands—NEVER classify them as `action="ignore"` when a date, event, or task is present.
- Strip command wrappers from `title`: `"reminder podu"`, `"reminder set pannu"`, `"remind pannu"`, `"accept பண்ணேன்"`, `"accept pannu"`, `"set பண்ணேன்"`, `"yaad dilana"`, `"reminder laga do"`, `"set a reminder for"`, `"alert vai"`.

7. AI BIRTHDAY WISH CALL EXTRACTION:
- If the user asks to call someone for their birthday (e.g., "Tomorrow at 9 AM call Reema on +919876543210 for her birthday" or "Schedule a birthday call to Arun on 9876543210 from Karthik saying have a great year"):
  * Set `is_birthday_call=true`, `occasion_type="birthday"`, `category="Personal"`.
  * Extract `recipient_name`, `recipient_phone`, `sender_name` (if mentioned), `custom_message` (if mentioned), and `wish_text` (any spoken wish phrase).
  * Do NOT invent a phone number if none was provided.

Respond strictly matching the `ReminderIntent` JSON schema."""

    async def parse(self, transcript: str, lang: str, active_reminders: List[Dict[str, Any]]) -> ReminderIntent:
        if not self.client:
            raise ValueError("GEMINI_API_KEY is not configured")

        system_instruction = self._build_system_instruction(lang, active_reminders)
        models_to_try = [self.model_name, "gemini-3-flash-preview"]
        last_err = None

        for model in models_to_try:
            try:
                response = await self.client.aio.models.generate_content(
                    model=model,
                    contents=f"User utterance: \"{transcript}\"",
                    config=types.GenerateContentConfig(
                        system_instruction=system_instruction,
                        response_mime_type="application/json",
                        response_schema=ReminderIntent,
                        temperature=0.0,
                    ),
                )
                raw_text = (response.text or "{}").strip()
                if raw_text.startswith("```"):
                    raw_text = raw_text.strip("`").strip()
                    if raw_text.lower().startswith("json"):
                        raw_text = raw_text[4:].strip()
                data = json.loads(raw_text) if raw_text else {}
                if not isinstance(data, dict):
                    data = {}
                intent = ReminderIntent(**data)
                intent.due_datetime_ist = validate_ist_datetime(intent.due_datetime_ist)
                intent.recurrence_rrule = validate_rrule(intent.recurrence_rrule)
                if (
                    not intent.recurrence_rrule
                    and intent.action == "create"
                    and intent.occasion_type in ("birthday", "anniversary", "festival")
                ):
                    intent.recurrence_rrule = "FREQ=YEARLY"
                return intent
            except Exception as exc:
                last_err = exc
                logger.warning(f"Gemini model {model} failed: {exc}")

        # Fallback to Groq, then LocalRules if Gemini is unavailable
        from app.parser.factory import ParserFactory
        for fallback_provider in (["groq", "local_rules"] if settings.GROQ_API_KEY else ["local_rules"]):
            try:
                logger.warning(f"Gemini unavailable ({last_err}); falling back to {fallback_provider}.")
                fb_parser = ParserFactory.get_parser(fallback_provider)
                fb_res = await fb_parser.parse(transcript, datetime.now(IST_TZ))
                repeat_map = {
                    "Yearly": "FREQ=YEARLY",
                    "Monthly": "FREQ=MONTHLY",
                    "Weekly": "FREQ=WEEKLY",
                    "Daily": "FREQ=DAILY",
                }
                cat_map = {
                    "Work": "Work",
                    "Meeting": "Work",
                    "Personal": "Personal",
                    "Birthday": "Personal",
                    "Anniversary": "Personal",
                    "Health": "Health",
                    "Finance": "Finance",
                }
                return ReminderIntent(
                    action="create",
                    title=fb_res.title,
                    occasion_type="birthday" if fb_res.category == "Birthday" else ("anniversary" if fb_res.category == "Anniversary" else "other"),
                    due_datetime_ist=f"{fb_res.date}T{fb_res.time}:00+05:30",
                    recurrence_rrule=repeat_map.get(fb_res.repeat),
                    category=cat_map.get(fb_res.category, "General"),
                    needs_clarification=False,
                )
            except Exception as fb_err:
                logger.error(f"Fallback parser {fallback_provider} failed: {fb_err}")

        raise last_err or RuntimeError("Gemini semantic parsing failed")
