from __future__ import annotations

import os
from dataclasses import dataclass

from dotenv import load_dotenv


@dataclass(frozen=True)
class Config:
    telegram_token: str
    db_path: str = "data/moviebot.db"
    poll_interval_minutes: float = 10.0
    # How often to re-check theatres that use a "N minutes before each show" rule.
    window_check_minutes: float = 3.0
    admin_chat_id: int | None = None  # gets alerted when a provider keeps failing
    allowed_chat_ids: frozenset[int] = frozenset()  # empty = anyone may use the bot


def load_config() -> Config:
    load_dotenv()
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise SystemExit("TELEGRAM_BOT_TOKEN is not set (put it in .env).")
    admin = os.environ.get("ADMIN_CHAT_ID", "").strip()
    allowed = os.environ.get("ALLOWED_CHAT_IDS", "").strip()
    return Config(
        telegram_token=token,
        db_path=os.environ.get("DB_PATH", "data/moviebot.db"),
        poll_interval_minutes=float(os.environ.get("POLL_INTERVAL_MINUTES", "10")),
        window_check_minutes=float(os.environ.get("WINDOW_CHECK_MINUTES", "3")),
        admin_chat_id=int(admin) if admin else None,
        allowed_chat_ids=frozenset(int(x) for x in allowed.replace(" ", "").split(",") if x),
    )
