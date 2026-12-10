from abc import ABC, abstractmethod
from datetime import datetime
from typing import Literal, Optional
from pydantic import BaseModel, Field

CategoryType = Literal["Birthday", "Anniversary", "To-Do", "Meeting", "Custom"]
RepeatType = Literal["None", "Yearly", "Monthly", "Weekly"]


class ReminderSchema(BaseModel):
    title: str = Field(default="", description="Concise, clean title of the reminder")
    category: str = Field(default="To-Do", description="Reminder category")
    date: str = Field(default="", description="Date in YYYY-MM-DD format")
    time: str = Field(default="09:00", description="Time in HH:MM (24-hour) format")
    repeat: str = Field(default="None", description="Recurrence frequency")
    advance_alert: str = Field(
        default="Morning of event", description="Advance reminder alert timing"
    )
    phone_number: Optional[str] = Field(default=None, description="Phone number for reminder call")
    call_type: str = Field(default="voice_text_to_speech", description="Twilio trial template call type")
    notify_email: bool = Field(default=False, description="Also send email notification")
    notify_telegram: bool = Field(default=False, description="Also send Telegram notification")
    is_birthday_call: bool = Field(default=False, description="Whether to schedule an AI birthday call")
    recipient_name: Optional[str] = Field(default=None, description="Birthday call recipient name")
    recipient_phone: Optional[str] = Field(default=None, description="Birthday call recipient phone")
    sender_name: Optional[str] = Field(default=None, description="Birthday call sender name")
    custom_message: Optional[str] = Field(default=None, description="Custom birthday wish message")
    call_consent: bool = Field(default=False, description="User confirmed permission to call this number")


class BaseReminderParser(ABC):
    provider_name: str

    @abstractmethod
    async def parse(
        self, transcript: str, current_datetime: datetime
    ) -> ReminderSchema:
        """Parse reminder details from transcript text."""
        pass
