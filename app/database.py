import re
import sqlite3
from datetime import datetime
from typing import Any, Dict, List, Optional
from app.config import settings

def get_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(settings.DATABASE_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def init_db() -> None:
    with get_connection() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS reminders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                category TEXT NOT NULL,
                date TEXT NOT NULL,
                time TEXT NOT NULL,
                repeat TEXT NOT NULL DEFAULT 'None',
                advance_alert TEXT NOT NULL DEFAULT 'Morning of event',
                recurrence_rrule TEXT,
                created_at TEXT NOT NULL
            )
        """)
        # Safely migrate existing reminders.db if recurrence_rrule or phone_number column is missing
        try:
            conn.execute("ALTER TABLE reminders ADD COLUMN recurrence_rrule TEXT")
        except sqlite3.OperationalError:
            pass
        try:
            conn.execute("ALTER TABLE reminders ADD COLUMN phone_number TEXT")
        except sqlite3.OperationalError:
            pass
        try:
            conn.execute("ALTER TABLE reminders ADD COLUMN custom_message TEXT")
        except sqlite3.OperationalError:
            pass
        try:
            conn.execute("ALTER TABLE reminders ADD COLUMN wish_played INTEGER NOT NULL DEFAULT 0")
        except sqlite3.OperationalError:
            pass
        try:
            conn.execute("ALTER TABLE reminders ADD COLUMN generated_wish TEXT")
        except sqlite3.OperationalError:
            pass
        try:
            conn.execute("ALTER TABLE reminders ADD COLUMN sender_name TEXT")
        except sqlite3.OperationalError:
            pass

        conn.execute("""
            CREATE TABLE IF NOT EXISTS scheduled_calls (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                reminder_id INTEGER,
                job_id TEXT NOT NULL,
                recipient_name TEXT NOT NULL,
                recipient_phone TEXT NOT NULL,
                sender_name TEXT NOT NULL DEFAULT 'a friend',
                custom_message TEXT,
                scheduled_at TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                result_message TEXT,
                call_sid TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)
        conn.commit()

def is_celebration_category(category: str, title: str = "") -> bool:
    lower_all = f"{(category or '').lower()} {(title or '').lower()}"
    return any(k in lower_all for k in ("birthday", "bday", "anniversary", "festival", "occasion", "congratulations", "wish"))


def ensure_sender_attribution(text: str, category: str = "", title: str = "", sender_name: Optional[str] = None) -> str:
    cleaned = (text or "").strip()
    sender = (sender_name or settings.DEFAULT_SENDER_NAME or "Sree").strip() or "Sree"
    if cleaned and is_celebration_category(category, title) and sender.lower() not in cleaned.lower():
        if not cleaned.endswith((".", "!", "?")):
            cleaned += "."
        cleaned = f"{cleaned} Best wishes from {sender}."
    return cleaned


def get_reminders() -> List[Dict[str, Any]]:
    with get_connection() as conn:
        cursor = conn.execute("SELECT * FROM reminders ORDER BY date ASC, time ASC, id DESC")
        reminders = [dict(row) for row in cursor.fetchall()]

        calls_cursor = conn.execute(
            "SELECT reminder_id, call_sid, status, result_message FROM scheduled_calls WHERE reminder_id IS NOT NULL ORDER BY id DESC"
        )
        call_by_reminder: Dict[int, Dict[str, Any]] = {}
        for c in calls_cursor.fetchall():
            rid = c["reminder_id"]
            if rid not in call_by_reminder:
                call_by_reminder[rid] = dict(c)

        for r in reminders:
            call_info = call_by_reminder.get(r["id"])
            if call_info:
                r["call_sid"] = call_info["call_sid"]
                r["call_status"] = "scheduled" if call_info["status"] == "pending" else call_info["status"]
                r["error_message"] = call_info["result_message"] if call_info["status"] == "failed" else None
            else:
                r["call_sid"] = None
                r["call_status"] = None
                r["error_message"] = None

        return reminders

def get_reminder_by_id(reminder_id: int) -> Optional[Dict[str, Any]]:
    with get_connection() as conn:
        cursor = conn.execute("SELECT * FROM reminders WHERE id = ?", (reminder_id,))
        row = cursor.fetchone()
        return dict(row) if row else None

def build_default_wish_text(
    title: str,
    category: str,
    date_str: str = "",
    time_str: str = "",
    custom_template: Optional[str] = None,
    sender_name: Optional[str] = None,
) -> str:
    clean_title = (title or "Untitled Reminder").strip()
    clean_cat = (category or "").strip().lower()
    lower_all = f"{clean_cat} {clean_title.lower()}"
    sender = (sender_name or settings.DEFAULT_SENDER_NAME or "Sree").strip() or "Sree"

    name = re.sub(r"['’,]s\s+(birthday|bday|anniversary|graduation|promotion)", "", clean_title, flags=re.IGNORECASE).strip()
    name = re.sub(r"\b(birthday|bday|anniversary|congratulations|wish)\b", "", name, flags=re.IGNORECASE).strip() or clean_title

    template = (custom_template or "").strip()
    if not template:
        if any(k in lower_all for k in ("birthday", "bday")):
            template = "Hi {name}, happy birthday! Best wishes from {sender_name}. Wishing you a wonderful year ahead!"
        elif "anniversary" in lower_all:
            template = "Hi {name}, happy anniversary from {sender_name}! Wishing you both many more years of happiness together!"
        elif any(k in lower_all for k in ("festival", "occasion", "pongal", "diwali", "onam", "christmas", "new year", "eid")):
            template = "Warm wishes on {title} from {sender_name}! Wishing you joy, peace, and prosperity!"
        elif any(k in lower_all for k in ("congratulations", "wish", "graduation", "promotion")):
            template = "Hearty congratulations {name} from {sender_name}! Wishing you all the very best!"
        elif any(k in lower_all for k in ("todo", "to-do", "work", "task", "deploy", "submit", "finish")):
            template = "Hi {sender_name}, today we have a work to do: {title}."
        elif any(k in lower_all for k in ("meeting", "appointment", "sync", "interview", "doctor")):
            template = "Hi {sender_name}, reminder for your upcoming schedule: {title}."
        elif any(k in lower_all for k in ("bill", "payment", "recharge", "rent", "emi")):
            template = "Hi {sender_name}, friendly reminder to complete your payment for {title}."
        elif any(k in lower_all for k in ("medicine", "health", "tablet", "pill", "workout", "gym")):
            template = "Hi {sender_name}, it is time for {title}. Take care!"
        else:
            template = "Hi, this is your reminder for {title}."

    return (
        template.replace("{name}", name)
        .replace("{title}", clean_title)
        .replace("{date}", date_str)
        .replace("{time}", time_str)
        .replace("{sender_name}", sender)
    )


def create_reminder(reminder_data: Dict[str, Any]) -> Dict[str, Any]:
    with get_connection() as conn:
        created_at = datetime.now().isoformat()
        title = reminder_data.get("title", "Untitled Reminder")
        category = reminder_data.get("category", "General")
        date_val = reminder_data.get("date", datetime.now().strftime("%Y-%m-%d"))
        time_val = reminder_data.get("time", "09:00")
        sender_val = (reminder_data.get("sender_name") or settings.DEFAULT_SENDER_NAME or "Sree").strip() or "Sree"
        custom_msg = build_default_wish_text(
            title=title,
            category=category,
            date_str=date_val,
            time_str=time_val,
            custom_template=reminder_data.get("custom_message"),
            sender_name=sender_val,
        )

        cursor = conn.execute(
            """
            INSERT INTO reminders (title, category, date, time, repeat, advance_alert, recurrence_rrule, phone_number, custom_message, sender_name, wish_played, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
            """,
            (
                title,
                category,
                reminder_data.get("date", datetime.now().strftime("%Y-%m-%d")),
                reminder_data.get("time", "09:00"),
                reminder_data.get("repeat", "None"),
                reminder_data.get("advance_alert", "Morning of event"),
                reminder_data.get("recurrence_rrule"),
                reminder_data.get("phone_number"),
                custom_msg,
                sender_val,
                created_at,
            ),
        )
        conn.commit()
        reminder_id = cursor.lastrowid
        cursor = conn.execute("SELECT * FROM reminders WHERE id = ?", (reminder_id,))
        row = cursor.fetchone()
        return dict(row) if row else {"id": reminder_id, **reminder_data, "created_at": created_at}

def update_reminder(reminder_id: int, update_data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    existing = get_reminder_by_id(reminder_id)
    if not existing:
        return None

    allowed_fields = ["title", "category", "date", "time", "repeat", "advance_alert", "recurrence_rrule"]
    updates = []
    values = []
    for field in allowed_fields:
        if field in update_data and update_data[field] is not None:
            updates.append(f"{field} = ?")
            values.append(update_data[field])

    if not updates:
        return existing

    values.append(reminder_id)
    with get_connection() as conn:
        conn.execute(f"UPDATE reminders SET {', '.join(updates)} WHERE id = ?", values)
        conn.commit()
    return get_reminder_by_id(reminder_id)

def delete_reminder(reminder_id: int) -> bool:
    with get_connection() as conn:
        cursor = conn.execute("DELETE FROM reminders WHERE id = ?", (reminder_id,))
        conn.commit()
        return cursor.rowcount > 0


def get_due_reminders(now_date: str, now_time: str) -> List[Dict[str, Any]]:
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT * FROM reminders
            WHERE wish_played = 0
              AND (date < ? OR (date = ? AND time <= ?))
            ORDER BY date ASC, time ASC
            """,
            (now_date, now_date, now_time),
        ).fetchall()
        return [dict(row) for row in rows]


def update_reminder_generated_wish(reminder_id: int, generated_wish: str) -> bool:
    with get_connection() as conn:
        cursor = conn.execute(
            "UPDATE reminders SET generated_wish = ? WHERE id = ?",
            (generated_wish, reminder_id),
        )
        conn.commit()
        return cursor.rowcount > 0


def mark_wish_played(reminder_id: int) -> bool:
    with get_connection() as conn:
        cursor = conn.execute(
            "UPDATE reminders SET wish_played = 1 WHERE id = ?",
            (reminder_id,),
        )
        conn.commit()
        return cursor.rowcount > 0


def get_calls_today_count() -> int:
    today_prefix = datetime.now().strftime("%Y-%m-%d")
    with get_connection() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM scheduled_calls WHERE created_at LIKE ? AND status IN ('completed', 'initiated', 'pending')",
            (f"{today_prefix}%",),
        ).fetchone()
        return int(row["cnt"]) if row else 0


def get_total_minutes_used() -> float:
    with get_connection() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM scheduled_calls WHERE status IN ('completed', 'initiated')"
        ).fetchone()
        return float(row["cnt"]) if row else 0.0


def create_scheduled_call(call_data: Dict[str, Any]) -> Dict[str, Any]:
    now_iso = datetime.now().isoformat()
    with get_connection() as conn:
        cursor = conn.execute(
            """
            INSERT INTO scheduled_calls (
                reminder_id, job_id, recipient_name, recipient_phone,
                sender_name, custom_message, scheduled_at, status,
                result_message, call_sid, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                call_data.get("reminder_id"),
                call_data["job_id"],
                call_data["recipient_name"],
                call_data["recipient_phone"],
                call_data.get("sender_name") or "a friend",
                call_data.get("custom_message"),
                call_data["scheduled_at"],
                call_data.get("status", "pending"),
                call_data.get("result_message"),
                call_data.get("call_sid"),
                now_iso,
                now_iso,
            ),
        )
        conn.commit()
        call_id = cursor.lastrowid
        row = conn.execute("SELECT * FROM scheduled_calls WHERE id = ?", (call_id,)).fetchone()
        return dict(row) if row else {"id": call_id, **call_data}


def get_scheduled_calls(status: Optional[str] = None) -> List[Dict[str, Any]]:
    with get_connection() as conn:
        if status:
            rows = conn.execute(
                "SELECT * FROM scheduled_calls WHERE status = ? ORDER BY scheduled_at ASC, id DESC",
                (status,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM scheduled_calls ORDER BY scheduled_at DESC, id DESC"
            ).fetchall()
        return [dict(row) for row in rows]


def update_scheduled_call_status(
    job_id: str,
    status: str,
    result_message: Optional[str] = None,
    call_sid: Optional[str] = None,
) -> None:
    now_iso = datetime.now().isoformat()
    with get_connection() as conn:
        conn.execute(
            """
            UPDATE scheduled_calls
            SET status = ?, result_message = ?, call_sid = ?, updated_at = ?
            WHERE job_id = ?
            """,
            (status, result_message, call_sid, now_iso, job_id),
        )
        conn.commit()


def update_scheduled_call_by_sid(
    call_sid: str,
    status: str,
    result_message: Optional[str] = None,
) -> bool:
    now_iso = datetime.now().isoformat()
    with get_connection() as conn:
        cursor = conn.execute(
            """
            UPDATE scheduled_calls
            SET status = ?, result_message = COALESCE(?, result_message), updated_at = ?
            WHERE call_sid = ?
            """,
            (status, result_message, now_iso, call_sid),
        )
        conn.commit()
        return cursor.rowcount > 0
