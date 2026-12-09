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
        # Safely migrate existing reminders.db if recurrence_rrule column is missing
        try:
            conn.execute("ALTER TABLE reminders ADD COLUMN recurrence_rrule TEXT")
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

def get_reminders() -> List[Dict[str, Any]]:
    with get_connection() as conn:
        cursor = conn.execute("SELECT * FROM reminders ORDER BY date ASC, time ASC, id DESC")
        rows = cursor.fetchall()
        return [dict(row) for row in rows]

def get_reminder_by_id(reminder_id: int) -> Optional[Dict[str, Any]]:
    with get_connection() as conn:
        cursor = conn.execute("SELECT * FROM reminders WHERE id = ?", (reminder_id,))
        row = cursor.fetchone()
        return dict(row) if row else None

def create_reminder(reminder_data: Dict[str, Any]) -> Dict[str, Any]:
    with get_connection() as conn:
        created_at = datetime.now().isoformat()
        cursor = conn.execute(
            """
            INSERT INTO reminders (title, category, date, time, repeat, advance_alert, recurrence_rrule, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                reminder_data.get("title", "Untitled Reminder"),
                reminder_data.get("category", "General"),
                reminder_data.get("date", datetime.now().strftime("%Y-%m-%d")),
                reminder_data.get("time", "09:00"),
                reminder_data.get("repeat", "None"),
                reminder_data.get("advance_alert", "Morning of event"),
                reminder_data.get("recurrence_rrule"),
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
