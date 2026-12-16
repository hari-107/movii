"""Entry point: `uv run python -m moviebot`."""

from __future__ import annotations

from telegram import Update

from moviebot.bot import build_app, setup_logging
from moviebot.config import load_config


def main() -> None:
    setup_logging()
    config = load_config()
    app = build_app(config)
    # bootstrap_retries=-1: keep retrying network errors at startup instead of exiting.
    # An invalid token still fails immediately.
    app.run_polling(
        allowed_updates=Update.ALL_TYPES,
        drop_pending_updates=True,
        bootstrap_retries=-1,
    )


if __name__ == "__main__":
    main()
