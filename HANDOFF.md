# Voice-to-Text POC (`voice-to-reminder`) — Dev Team Handoff

## 1. Architecture Overview
- **Backend**: FastAPI (`main.py`) with a **Pre-Parser Noise & Gibberish Gate** (`filter_noise_transcript`) and a **Hybrid Real-Time STT Router** (`/ws/voice?lang={en|ta|hi}`), keeping `DEEPGRAM_API_KEY`, `SARVAM_API_KEY`, and `GEMINI_API_KEY` strictly on the server.
- **Semantic Parser**: `app/parser/semantic_parser.py` using `google-genai` (`gemini-3-flash-preview`, `temperature=0.0`) with strict `ReminderIntent` structured output, live `Asia/Kolkata` (`+05:30`) date/time injection, active reminder context from `reminders.db`, and deterministic `python-dateutil` (`isoparse` + `rrulestr`) verification.
- **Database**: SQLite (`reminders.db`) via `app/database.py` supporting `create`, `update`, `delete`, and `get_reminders`.
- **Frontend**: Minimalist light-mode UI (`static/index.html`, `static/style.css`, `static/app.js`) with `EN | தமிழ் | हिंदी` selector and `MediaRecorder` (`250ms` timeslices).

---

## 2. Hybrid STT Routing Configuration
Configured in `main.py` (`LANGUAGE_ROUTING`) for `/ws/voice?lang={en|ta|hi}`:

| `lang` | STT Provider | Language Code | Model | Notes |
| :--- | :--- | :--- | :--- | :--- |
| `en` | **Deepgram Live WebSocket** | `en-IN` | `nova-3` | `smart_format=true`, `interim_results=true`, `endpointing=400`, `keyterm` boosting for Indian kinship & celebration terms |
| `ta` | **Sarvam AI STT** | `ta-IN` | `saaras:v4` | `mode=codemix` for Tamil & Tanglish |
| `hi` | **Sarvam AI STT** | `hi-IN` | `saaras:v4` | `mode=codemix` for Hindi & Hinglish |

---

## 3. WebSocket Message Contract (`/ws/voice?lang={en|ta|hi}`)

### Client -> Server
- **Binary frames**: Raw `MediaRecorder` audio chunks (`250ms` timeslices).
- **Text JSON**: `{"type": "flush"}` (or `"stop"` / `"finish"`) to close the Deepgram stream cleanly.

### Server -> Client
1. **`interim`** (streamed immediately as user speaks):
```json
{
  "type": "interim",
  "text": "Remind me to call",
  "is_final": false
}
```
2. **`final`** (emitted after utterance finalization and Gemini semantic parsing):
```json
{
  "type": "final",
  "transcript": "Remind me to call John tomorrow at 6 PM",
  "intent": {
    "action": "create",
    "target_reminder_id": null,
    "title": "Call John",
    "due_datetime_ist": "2026-12-09T18:00:00+05:30",
    "recurrence_rrule": null,
    "category": "Personal",
    "needs_clarification": false,
    "clarification_question": null
  },
  "executed": true,
  "record": { "id": 1, "title": "Call John", "date": "2026-12-09", "time": "18:00", "category": "Personal" },
  "reminders": [ ... ]
}
```
3. **`ignored`** (emitted when noise gate or Gemini `action="ignore"` filters out non-reminder speech):
```json
{
  "type": "ignored",
  "transcript": "uh hmm"
}
```
4. **`error`**:
```json
{
  "type": "error",
  "message": "Human-readable error description"
}
```

---

## 4. `ReminderIntent` JSON Schema
Defined in `app/parser/semantic_parser.py`:
- `action`: `"create" | "update" | "delete" | "query"`
- `target_reminder_id`: `int | null`
- `title`: `string` (concise English title preserving Indian names and kinship terms)
- `occasion_type`: `"birthday" | "anniversary" | "festival" | "celebration_prep" | "other"`
- `honoree_name`: `string | null` (extracted person/couple name or relationship)
- `due_datetime_ist`: `string | null` (ISO 8601 in `Asia/Kolkata`, e.g. `2026-12-09T09:00:00+05:30`)
- `recurrence_rrule`: `string | null` (iCalendar `RRULE` validated via `python-dateutil`; `FREQ=YEARLY` for birthdays, anniversaries, and annual festivals)
- `category`: `"Work" | "Personal" | "Health" | "Finance" | "General"`
- `needs_clarification`: `boolean` (`true` only if calendar date is missing)
- `clarification_question`: `string | null` (follow-up question in the user's selected language)

---

## 5. Environment Variables
Set in `.env`:
- `DEEPGRAM_API_KEY`: Deepgram Live WebSocket API key (used for `en`).
- `SARVAM_API_KEY`: Sarvam AI STT API key (used for `ta` and `hi`).
- `GEMINI_API_KEY`: Google Gemini API key.
- `GEMINI_MODEL`: Defaults to `gemini-3-flash-preview`.
- `DATABASE_PATH`: Path to SQLite DB (default `reminders.db`).
- `HOST` / `PORT`: Server bind address (default `0.0.0.0:8000`).
