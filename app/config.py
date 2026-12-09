import os
from typing import Literal
from dotenv import load_dotenv
from pydantic_settings import BaseSettings, SettingsConfigDict

load_dotenv(override=True)

class Settings(BaseSettings):
    STT_PROVIDER: Literal["groq", "sarvam", "local_whisper", "deepgram"] = "groq"
    EN_STT_PROVIDER: Literal["deepgram", "sarvam"] = "deepgram"
    PARSER_PROVIDER: Literal["groq", "gemini", "local_rules"] = "groq"
    ENABLE_FAILOVER: bool = True

    GROQ_API_KEY: str = ""
    SARVAM_API_KEY: str = ""
    GEMINI_API_KEY: str = ""
    GEMINI_MODEL: str = "gemini-3.5-flash-lite"
    DEEPGRAM_API_KEY: str = ""
    LOCAL_WHISPER_SIZE: str = "base"

    TWILIO_ACCOUNT_SID: str = ""
    TWILIO_AUTH_TOKEN: str = ""
    TWILIO_FROM_NUMBER: str = ""

    DATABASE_PATH: str = "reminders.db"
    HOST: str = "0.0.0.0"
    PORT: int = 8000

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore"
    )

settings = Settings()

