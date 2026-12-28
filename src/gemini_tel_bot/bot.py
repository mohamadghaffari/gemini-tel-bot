import logging
import time
from typing import Any

from telebot import types as telebot_types
from telebot.async_telebot import AsyncTeleBot

from .config import BOT_API_KEY

logger = logging.getLogger(__name__)


class ThreadAwareAsyncTeleBot(AsyncTeleBot):
    """AsyncTeleBot subclass that automatically preserves message_thread_id in reply_to()."""

    async def reply_to(
        self, message: telebot_types.Message, text: str, **kwargs: Any
    ) -> telebot_types.Message:
        thread_id = getattr(message, "message_thread_id", None)
        if isinstance(thread_id, int) and thread_id > 0:
            kwargs.setdefault("message_thread_id", thread_id)
        return await super().reply_to(message, text, **kwargs)


def get_bot_instance() -> AsyncTeleBot | None:
    """Initializes and returns the Telegram Bot instance."""
    logger.info("Initializing Telegram bot instance...")
    start_time = time.time()

    if not BOT_API_KEY:
        logger.critical("BOT_API_KEY is not set. Cannot initialize Telegram bot.")
        return None

    try:
        bot_object = ThreadAwareAsyncTeleBot(BOT_API_KEY)
        init_time = time.time() - start_time
        logger.info(f"Telegram bot instance created in {init_time:.4f} seconds.")

        return bot_object
    except Exception as e:
        logger.critical(f"Failed to create TeleBot instance: {e}", exc_info=True)
        return None
