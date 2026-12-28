import logging

from telebot import types as telebot_types
from telebot.async_telebot import AsyncTeleBot
from telegramify_markdown import standardize

from .config import (
    DEFAULT_KEY_MESSAGE_LIMIT,
    DEFAULT_MODEL_NAME,
    ENABLE_WEB_SEARCH,
    GOOGLE_API_KEY,
    IMAGE_GENERATION_MODEL,
    MUSIC_GENERATION_MODEL,
    VOICE_MODEL,
    WEBAPP_BASE_URL,
)
from .crypto import mask_api_key
from .db import (
    clear_history_in_db,
    get_supabase_client,
    get_user_settings_from_db,
    save_user_settings_to_db,
)
from .gemini_utils import (
    MODEL_DISPLAY_METADATA,
    fetch_available_models_for_user,
    invalidate_cached_client,
    normalize_or_fallback_model_name,
    validate_gemini_api_key,
)
from .helpers import (
    check_ai_client,
    check_db_and_settings,
    get_message_thread_id,
    split_and_send_message,
)
from .multi_tool_agent.agent import (
    VALID_THINKING_LEVELS,
    get_chat_thinking_level,
    set_chat_thinking_level,
)
from .preferences import get_chat_preferences
from .processing import (
    clear_adk_session,
    process_document_message,
    process_photo_message,
    process_text_message,
    process_user_message,
    process_voice_or_audio_message,
)

user_temp_state: dict = {}

logger = logging.getLogger(__name__)

CALLBACK_SET_MODEL_PREFIX = "set_model:"
CALLBACK_SET_THINKING_PREFIX = "set_thinking:"

_MODEL_BADGES: dict[str, str] = {
    name: meta["emoji"] for name, meta in MODEL_DISPLAY_METADATA.items()
}

_THINKING_LABELS: dict[str, str] = {
    "auto": "🤖 Auto (Model Default)",
    "minimal": "💨 Minimal (Fastest)",
    "low": "⚡ Low",
    "medium": "⚖️ Medium",
    "high": "🧠 High (Deep Reasoning)",
}


def register_handlers(bot_instance: AsyncTeleBot) -> None:
    """
    Registers all Telegram command, message, and callback handlers
    with the provided bot instance.
    """
    logger.info("Registering handlers...")

    async def send_welcome(
        message: telebot_types.Message, bot_for_reply: AsyncTeleBot
    ) -> None:
        """Sends the welcome/help message."""
        chat_id = message.chat.id
        logger.info(f"Handling /start or /help for {chat_id}")

        if not await get_supabase_client():
            await bot_for_reply.reply_to(message, "Warning: Database connection issue.")
            logger.warning(f"DB unavailable during welcome for {chat_id}.")

        welcome_text = (
            "Hello! I'm an Agentic AI bot powered by Google Gemini 4 & Google ADK 🚀\n\n"
            "What you can send me:\n"
            "• 💬 Text messages & URLs (auto-fetched)\n"
            "• 📸 Photos (ask questions or ask me to edit/transform them!)\n"
            "• 🎙️ Voice notes & audio files\n"
            "• 📄 PDFs & code/text documents\n\n"
            "Built-in Agentic Tools:\n"
            "• 🔍 Live Google Web Search\n"
            "• 🎨 Image Generation & Photo Editing (Nano Banana 3)\n"
            "• 🎵 Music Generation (Lyria 4)\n"
            "• 🗣️ Native Text-to-Speech (Gemini 3.8 TTS)\n"
            "• 🌦️ Weather Forecasts & 📊 Mermaid Diagrams\n\n"
            "Available commands:\n"
            "/new [title] - Start a new conversation thread\n"
            "/studio - Open the interactive Gemini Studio & Settings Mini App\n"
            "/rename <title> - Rename the current conversation thread\n"
            "/delete_chat - Delete the current conversation thread\n"
            "/select_model - Choose a Gemini 4 / 3 / Gemma model\n"
            "/thinking - Adjust AI reasoning depth (Auto / Minimal / Low / Medium / High)\n"
            "/list_models - List all available models\n"
            "/current_settings - Show active model, thinking level & API status\n"
            "/reset - Clear history in this conversation\n"
            "/set_api_key - Set your personal Gemini API key\n"
            "/clear_api_key - Revert to the bot's default API key\n"
            "/help - Show this message"
        )
        try:
            await bot_for_reply.reply_to(message, welcome_text)
            logger.info(f"Sent welcome message to {chat_id}.")
        except Exception as e:
            logger.error(
                f"Failed to send welcome message to {chat_id}: {e}", exc_info=True
            )

    async def handle_reset(
        message: telebot_types.Message, bot_for_reply: AsyncTeleBot
    ) -> None:
        """Handles the /reset command to clear chat history for the current thread."""
        chat_id = message.chat.id
        thread_id = get_message_thread_id(message)
        logger.info(f"User {chat_id} called /reset (thread_id={thread_id})")

        # Check DB connection first
        if not await get_supabase_client():
            try:
                await bot_for_reply.reply_to(
                    message, "Database service is not available. Cannot clear history."
                )
            except Exception as e:
                logger.error(
                    f"Failed to send DB unavailable message during /reset to {chat_id}: {e}"
                )
            logger.error(f"/reset failed for {chat_id}: Supabase client not available.")
            return

        # Clear only the current conversation thread's session & history
        clear_adk_session(chat_id, thread_id=thread_id)
        if await clear_history_in_db(chat_id, thread_id=thread_id):
            try:
                scope_label = (
                    "This conversation's history has been cleared."
                    if thread_id
                    else "Chat history cleared."
                )
                await bot_for_reply.reply_to(message, scope_label)
                logger.info(f"User {chat_id} /reset completed (thread_id={thread_id}).")
            except Exception as e:
                logger.error(f"Failed to send /reset confirmation to {chat_id}: {e}")
        else:
            try:
                await bot_for_reply.reply_to(
                    message, "Failed to clear your chat history in the database."
                )
            except Exception as e:
                logger.error(f"Failed to send /reset failure message to {chat_id}: {e}")
            logger.error(f"/reset failed for {chat_id}: DB operation failed.")

    async def handle_new_chat(
        message: telebot_types.Message, bot_for_reply: AsyncTeleBot
    ) -> None:
        """Handles /new [optional title] to create a fresh Telegram conversation thread."""
        chat_id = message.chat.id
        raw_text = (message.text or "").strip()
        parts = raw_text.split(maxsplit=1)
        custom_title = (
            parts[1].strip()[:60] if len(parts) > 1 and parts[1].strip() else ""
        )
        topic_title = custom_title or "💬 New Chat"
        logger.info(f"User {chat_id} called /new (title='{topic_title}')")

        try:
            topic = await bot_for_reply.create_forum_topic(
                chat_id=chat_id, name=topic_title
            )
            new_thread_id = topic.message_thread_id
            greeting = (
                f"✨ Started new conversation: **{topic_title}**\n\n"
                "Send your first message here—I'll keep this thread's memory completely separate from your other chats!"
                if custom_title
                else "✨ Started a new conversation!\n\n"
                "Send your first message here—I'll automatically name this thread and keep its memory separate from your other chats."
            )
            await bot_for_reply.send_message(
                chat_id,
                greeting,
                message_thread_id=new_thread_id,
                parse_mode="Markdown",
            )
            logger.info(
                f"Created new Telegram topic for chat {chat_id}: thread_id={new_thread_id}, title='{topic_title}'"
            )
        except Exception as e:
            logger.warning(f"Failed to create forum topic for chat {chat_id}: {e}")
            await bot_for_reply.reply_to(
                message,
                "Could not create a new thread here. Make sure **Threaded Mode** is enabled for this bot in `@BotFather` "
                "(*Bot Settings → Threaded Mode*), or use `/reset` to start fresh in this chat.",
                parse_mode="Markdown",
            )

    async def handle_rename_chat(
        message: telebot_types.Message, bot_for_reply: AsyncTeleBot
    ) -> None:
        """Handles /rename <new title> to rename the current conversation thread."""
        chat_id = message.chat.id
        thread_id = get_message_thread_id(message)
        if not thread_id:
            await bot_for_reply.reply_to(
                message,
                "Use `/rename <new title>` inside a conversation thread (or start one with `/new`).",
                parse_mode="Markdown",
            )
            return

        raw_text = (message.text or "").strip()
        parts = raw_text.split(maxsplit=1)
        new_title = parts[1].strip()[:60] if len(parts) > 1 else ""
        if not new_title:
            await bot_for_reply.reply_to(
                message,
                "Please provide a title, e.g.: `/rename Berlin Trip Plan`",
                parse_mode="Markdown",
            )
            return

        try:
            await bot_for_reply.edit_forum_topic(
                chat_id=chat_id, message_thread_id=thread_id, name=new_title
            )
            await bot_for_reply.reply_to(
                message,
                f"Renamed this conversation to **{new_title}**.",
                parse_mode="Markdown",
            )
        except Exception as e:
            logger.warning(
                f"Failed to rename topic (chat={chat_id}, thread={thread_id}): {e}"
            )
            await bot_for_reply.reply_to(
                message, "Sorry, I couldn't rename this conversation thread."
            )

    async def handle_delete_chat(
        message: telebot_types.Message, bot_for_reply: AsyncTeleBot
    ) -> None:
        """Handles /delete_chat to wipe history and delete the current conversation thread."""
        chat_id = message.chat.id
        thread_id = get_message_thread_id(message)
        if not thread_id:
            await bot_for_reply.reply_to(
                message,
                "You can't delete the main chat—use `/reset` to clear its history, or run `/delete_chat` inside a topic thread.",
                parse_mode="Markdown",
            )
            return

        clear_adk_session(chat_id, thread_id=thread_id)
        await clear_history_in_db(chat_id, thread_id=thread_id)
        try:
            await bot_for_reply.delete_forum_topic(
                chat_id=chat_id, message_thread_id=thread_id
            )
            logger.info(
                f"Deleted topic and cleared history for chat={chat_id}, thread={thread_id}."
            )
        except Exception as e:
            logger.warning(
                f"Failed to delete forum topic (chat={chat_id}, thread={thread_id}): {e}"
            )
            await bot_for_reply.reply_to(
                message,
                "Cleared this thread's history, but Telegram didn't allow deleting the topic automatically.",
            )

    async def handle_set_api_key_command(
        message: telebot_types.Message, bot_for_reply: AsyncTeleBot
    ) -> None:
        """Handles /set_api_key — directs users to the secure HTTPS Mini App when available."""
        chat_id = message.chat.id
        logger.info(f"User {chat_id} called /set_api_key")

        # Prefer the HTTPS Mini App password field so raw keys never enter Telegram chat history.
        if WEBAPP_BASE_URL:
            user_temp_state.pop(chat_id, None)
            secure_text = (
                "🔒 *Set Your Personal Gemini API Key Securely*\n\n"
                "For your privacy, please enter your key in the HTTPS *Gemini Studio* panel "
                "rather than pasting it into Telegram chat history\\.\n\n"
                "• Sent directly over HTTPS \\(never stored in chat messages\\)\n"
                "• Validated with Google and *encrypted at rest* before saving\n"
                "• Clear or revoke anytime with 1 tap or `/clear_api_key`\n\n"
                "Need a key? Create one in [Google AI Studio](https://aistudio.google.com/app/apikey)\\."
            )
            markup = telebot_types.InlineKeyboardMarkup()
            markup.add(
                telebot_types.InlineKeyboardButton(
                    "🔒 Open Secure API Key Settings",
                    web_app=telebot_types.WebAppInfo(
                        url=f"{WEBAPP_BASE_URL}/app?tab=persona#api-key"
                    ),
                )
            )
            try:
                await bot_for_reply.reply_to(
                    message,
                    secure_text,
                    parse_mode="MarkdownV2",
                    disable_web_page_preview=True,
                    reply_markup=markup,
                )
            except Exception as e:
                logger.error(
                    f"Failed to send secure set_api_key Mini App prompt to {chat_id}: {e}",
                    exc_info=True,
                )
            return

        # Fallback for local polling deployments without a public Mini App HTTPS URL:
        user_temp_state[chat_id] = {"awaiting_api_key": True}

        instructions = (
            "Okay, please send me your Google Gemini API key now. \n"
            "You can get your API key from Google AI Studio:\n"
            "1. Go to [https://aistudio.google.com/app/apikey](https://aistudio.google.com/app/apikey)\n"
            "2. Create a new API key \\(or use an existing one\\)\\. \n"
            "3. Copy the key and paste it into a reply message here\\. \n"
            "*(Your message will be deleted immediately after saving, and your key is encrypted at rest before storage. Setting a new key resets chat history and message count.)* \n"
            "Send `/cancel` to abort."
        )
        try:
            await bot_for_reply.reply_to(
                message,
                standardize(instructions),
                parse_mode="MarkdownV2",
                disable_web_page_preview=True,
            )
            logger.info(f"Sent set_api_key instructions to {chat_id}.")
        except Exception as e:
            logger.error(
                f"Failed to send set_api_key instructions to {chat_id}: {e}",
                exc_info=True,
            )
            user_temp_state.pop(chat_id, None)

    async def handle_cancel_command(
        message: telebot_types.Message, bot_for_reply: AsyncTeleBot
    ) -> None:
        """Handles the /cancel command to abort the API key setting process."""
        chat_id = message.chat.id
        logger.info(f"User {chat_id} called /cancel")

        reply_text = "No active operation to cancel\\."
        # Access imported user_temp_state
        if user_temp_state.pop(chat_id, {}).get("awaiting_api_key"):
            reply_text = "Operation cancelled \\(Set API key\\)\\."
            logger.info(f"API key input cancelled for {chat_id}.")

        try:
            await bot_for_reply.reply_to(message, reply_text, parse_mode="MarkdownV2")
        except Exception as e:
            logger.error(
                f"Failed to send /cancel confirmation to {chat_id}: {e}", exc_info=True
            )

    async def handle_clear_api_key(
        message: telebot_types.Message, bot_for_reply: AsyncTeleBot
    ) -> None:
        """Handles the /clear_api_key command to revert to using the bot's default key."""
        chat_id = message.chat.id
        logger.info(f"User {chat_id} called /clear_api_key")

        user_settings = await check_db_and_settings(chat_id, message, bot_for_reply)
        if user_settings is None:
            return  # Helper already sent message

        if user_settings.get("gemini_api_key") is None:
            try:
                await bot_for_reply.reply_to(
                    message,
                    "You are already using the bot's default API key\\.",
                    parse_mode="MarkdownV2",
                )
                logger.info(f"User {chat_id} already using default key.")
            except Exception as e:
                logger.error(
                    f"Failed to send clear_api_key 'already default' message to {chat_id}: {e}"
                )
            return

        if not GOOGLE_API_KEY:
            try:
                await bot_for_reply.reply_to(
                    message,
                    "The bot does not have a default API key configured\\. You must provide your own via `/set_api_key`\\.",
                    parse_mode="MarkdownV2",
                )
                logger.warning(
                    f"User {chat_id} tried to clear key, but bot has no default."
                )
            except Exception as e:
                logger.error(
                    f"Failed to send clear_api_key 'no default' message to {chat_id}: {e}"
                )
            return

        old_key = user_settings.get("gemini_api_key")
        if await save_user_settings_to_db(
            chat_id,
            api_key=None,
            model_name=user_settings.get("selected_model", DEFAULT_MODEL_NAME),
            message_count=0,
        ):
            invalidate_cached_client(old_key)
            clear_adk_session(chat_id)
            await clear_history_in_db(chat_id)
            reply_text = "Cleared your custom API key\\. Using the bot's default key now\\. Your chat history has been reset\\."
            log_level = logging.INFO
            log_msg = f"User {chat_id} cleared custom API key completed."
        else:
            reply_text = "Failed to clear your custom API key in the database\\."
            log_level = logging.ERROR
            log_msg = (
                f"/clear_api_key failed for {chat_id}: Failed to save default settings."
            )

        try:
            await bot_for_reply.reply_to(message, reply_text, parse_mode="MarkdownV2")
            logger.log(log_level, log_msg)
        except Exception as e:
            logger.error(
                f"Failed to send clear_api_key final message to {chat_id}: {e}"
            )

    async def handle_list_models(
        message: telebot_types.Message, bot_for_reply: AsyncTeleBot
    ) -> None:
        """Handles /list_models command to list available generative models."""
        chat_id = message.chat.id
        thread_id = get_message_thread_id(message)
        logger.info(f"User {chat_id} called /list_models (thread={thread_id})")

        user_settings = await check_db_and_settings(chat_id, message, bot_for_reply)
        if not user_settings:
            return

        ai_client = await check_ai_client(
            chat_id, message, user_settings, bot_for_reply
        )
        if not ai_client:
            # Send note only if AI client check failed (helper handles initial reply)
            await bot_for_reply.send_message(
                chat_id,
                "Note: Could not fetch model list...",
                parse_mode="MarkdownV2",
                message_thread_id=thread_id,
            )
            return

        try:
            await bot_for_reply.send_message(
                chat_id,
                "Fetching available models (this might take a moment)...",
                message_thread_id=thread_id,
            )
        except Exception as e:
            logger.error(f"Failed to send 'Fetching models' message to {chat_id}: {e}")

        models_info_list = await fetch_available_models_for_user(user_settings)

        if models_info_list is None:
            try:
                await bot_for_reply.send_message(
                    chat_id,
                    "Could not fetch available models with your current API key\\. Check `/current_settings` or try `/set_api_key`\\.",
                    parse_mode="MarkdownV2",
                    message_thread_id=thread_id,
                )
            except Exception as e:
                logger.error(
                    f"Failed to send list_models 'fetch failed' message to {chat_id}: {e}"
                )
            return

        if not models_info_list:
            try:
                await bot_for_reply.send_message(
                    chat_id,
                    "No generative models found with your current API key\\.",
                    parse_mode="MarkdownV2",
                    message_thread_id=thread_id,
                )
            except Exception as e:
                logger.error(
                    f"Failed to send list_models 'no models found' message to {chat_id}: {e}"
                )
            return

        static_header = "Available Models \\(may vary based on API key/region\\):\n\n"
        models_list_text = static_header
        for model_info in models_info_list:
            model_name = model_info.get("name", "Unknown Model")
            display_name = model_name.replace("models/", "")
            models_list_text += f"💬 **Model name**: `{display_name}`\n"
            description = model_info.get("description")
            if description:
                models_list_text += f"📝 **Description**: ```{description}```\n"
            input_tokens = model_info.get("input_token_limit")
            if input_tokens is not None:
                models_list_text += f"⬇️ **Input Tokens**: {input_tokens}\n"
            output_tokens = model_info.get("output_token_limit")
            if output_tokens is not None:
                models_list_text += f"⬆️ **Output Tokens**: {output_tokens}\n"

            models_list_text += "\n"

        models_list_text += "Use /select_model to choose one\\."

        await split_and_send_message(
            message, models_list_text, bot_instance=bot_for_reply
        )
        logger.info(
            f"User {chat_id} /list_models completed, sent {len(models_info_list)} models."
        )

    async def handle_select_model_command(
        message: telebot_types.Message, bot_for_reply: AsyncTeleBot
    ) -> None:
        """Handles /select_model command, presenting models as inline buttons."""
        chat_id = message.chat.id
        thread_id = get_message_thread_id(message)
        logger.info(f"User {chat_id} called /select_model (thread={thread_id})")

        user_settings = await check_db_and_settings(chat_id, message, bot_for_reply)
        if not user_settings:
            return
        ai_client = await check_ai_client(
            chat_id, message, user_settings, bot_for_reply
        )
        if not ai_client:
            return

        try:
            await bot_for_reply.send_message(
                chat_id,
                "Fetching available models to display as buttons...",
                message_thread_id=thread_id,
            )
        except Exception as e:
            logger.error(f"Failed to send 'Fetching models' message to {chat_id}: {e}")

        models_info_list = await fetch_available_models_for_user(user_settings)

        if models_info_list is None:
            try:
                await bot_for_reply.reply_to(
                    message,
                    "Could not fetch available models with your current API key\\. Check `/current_settings` or try `/set_api_key`\\.",
                    parse_mode="MarkdownV2",
                )
            except Exception as e:
                logger.error(
                    f"Failed to send select_model 'fetch failed' message to {chat_id}: {e}"
                )
            return

        if not models_info_list:
            try:
                await bot_for_reply.reply_to(
                    message,
                    "No generative models found with your current API key to select from.",
                )
            except Exception as e:
                logger.error(
                    f"Failed to send select_model 'no models' message to {chat_id}: {e}"
                )
            return

        # Create 2-column inline keyboard markup with badges and current-model checkmark
        current_selected_base = (
            normalize_or_fallback_model_name(
                user_settings.get("selected_model", DEFAULT_MODEL_NAME)
            )
            .replace("models/", "")
            .strip()
        )
        markup = telebot_types.InlineKeyboardMarkup(row_width=2)
        buttons: list[telebot_types.InlineKeyboardButton] = []
        legend_lines: list[str] = []
        for model_info in models_info_list:
            model_name = model_info.get("name")
            if not model_name:
                continue

            callback_data = f"{CALLBACK_SET_MODEL_PREFIX}{model_name}"
            base_name = model_name.replace("models/", "")
            meta = MODEL_DISPLAY_METADATA.get(base_name, {})
            badge = meta.get("emoji", _MODEL_BADGES.get(base_name, ""))
            tier = meta.get("tier", "")
            is_active = base_name == current_selected_base
            prefix = "✅ " if is_active else (f"{badge} " if badge else "")
            button_text = f"{prefix}{base_name}"
            if len(button_text) > 32:
                button_text = button_text[:29] + "..."

            if len(callback_data.encode("utf-8")) > 64:
                logger.warning(
                    f"Callback data for model {model_name} exceeds 64 bytes. Skipping button."
                )
                continue

            buttons.append(
                telebot_types.InlineKeyboardButton(
                    button_text, callback_data=callback_data
                )
            )
            if tier:
                marker = " ✅" if is_active else ""
                legend_lines.append(f"{badge} `{base_name}` — {tier}{marker}")

        if buttons:
            markup.add(*buttons)
        buttons_added = len(buttons)

        if buttons_added == 0:
            try:
                await bot_for_reply.reply_to(
                    message,
                    "No models available to display as buttons (possibly due to length limits)\\.",
                    parse_mode="MarkdownV2",
                )
                logger.warning(f"No models resulted in valid buttons for {chat_id}.")
            except Exception as e:
                logger.error(
                    f"Failed to send select_model 'no valid buttons' message to {chat_id}: {e}"
                )
        else:
            prompt_text = "Please select a model:"
            if legend_lines:
                prompt_text += "\n\n" + "\n".join(legend_lines)
            try:
                await bot_for_reply.reply_to(
                    message,
                    prompt_text,
                    parse_mode="Markdown",
                    reply_markup=markup,
                )
                logger.info(f"Sent model selection keyboard to {chat_id}.")
            except Exception as e:
                logger.error(
                    f"Failed to send select_model keyboard to {chat_id}: {e}",
                    exc_info=True,
                )

    async def handle_model_selection_callback(
        call: telebot_types.CallbackQuery, bot_for_reply: AsyncTeleBot
    ) -> None:
        """Handles the callback when a user selects a model from the inline keyboard."""
        if call.message is None:
            return
        chat_id = call.message.chat.id
        message_id = call.message.message_id

        if not call.data or not isinstance(call.data, str):
            logger.error(
                f"Callback data is None or not a string for chat_id {chat_id}, message_id {message_id}. Data: {call.data}"
            )
            try:
                await bot_for_reply.answer_callback_query(
                    call.id, "Error: Invalid selection data."
                )
            except Exception:
                pass
            return

        callback_data_str: str = call.data

        model_name_from_callback: str | None = None

        if callback_data_str.startswith(CALLBACK_SET_MODEL_PREFIX):
            try:
                model_name_from_callback = callback_data_str[
                    len(CALLBACK_SET_MODEL_PREFIX) :
                ]
            except IndexError:
                logger.error(
                    f"Unexpected IndexError slicing callback data '{callback_data_str}' for chat {chat_id}"
                )
                try:
                    await bot_for_reply.answer_callback_query(
                        call.id, "Error: Malformed selection data."
                    )
                except Exception:
                    pass
                return
        else:
            logger.error(
                f"Callback data '{callback_data_str}' does not start with prefix '{CALLBACK_SET_MODEL_PREFIX}' for chat {chat_id}."
            )
            try:
                await bot_for_reply.answer_callback_query(
                    call.id, "Error: Unrecognized selection format."
                )
            except Exception:
                pass
            return

        if model_name_from_callback is None:
            logger.error(
                f"Failed to extract model name from callback data for chat {chat_id}"
            )
            return

        logger.info(
            f"User {chat_id} selected model via button: {model_name_from_callback}"
        )

        try:
            await bot_for_reply.answer_callback_query(
                call.id, f"Setting model to {model_name_from_callback}..."
            )
        except Exception as e:
            logger.warning(
                f"Failed to answer callback query {call.id} for {chat_id}: {e}"
            )

        user_settings = await get_user_settings_from_db(chat_id)
        if user_settings is None:
            try:
                await bot_for_reply.edit_message_text(
                    "Error fetching your settings. Cannot set model.",
                    chat_id=chat_id,
                    message_id=message_id,
                    reply_markup=None,
                    parse_mode="MarkdownV2",
                )
            except Exception as e:
                logger.error(
                    f"Failed to edit message for settings fetch error (callback) for {chat_id}: {e}"
                )
            return

        current_model = user_settings.get("selected_model", DEFAULT_MODEL_NAME)
        if current_model == model_name_from_callback:
            response_text = f"Model is already set to `{model_name_from_callback}`\\."
            logger.info(f"User {chat_id} model selection: model already set.")
        else:
            current_api_key = user_settings.get("gemini_api_key")
            if await save_user_settings_to_db(
                chat_id,
                api_key=current_api_key,
                model_name=model_name_from_callback,
                message_count=user_settings.get("message_count", 0),
            ):
                clear_adk_session(chat_id)
                response_text = f"Model switched to `{model_name_from_callback}` successfully\\! Your conversation threads are preserved\\."
                logger.info(
                    f"User {chat_id} set model to {model_name_from_callback} completed via callback."
                )
            else:
                response_text = "Failed to set the model in the database\\."
                logger.error(
                    f"Callback model selection failed for {chat_id}: Failed to save settings."
                )

        try:
            await bot_for_reply.edit_message_text(
                response_text,
                chat_id=chat_id,
                message_id=message_id,
                reply_markup=None,
                parse_mode="MarkdownV2",
            )
        except Exception as e:
            logger.error(
                f"Failed to edit message after model selection for {chat_id}: {e}",
                exc_info=True,
            )

    async def handle_current_settings(
        message: telebot_types.Message, bot_for_reply: AsyncTeleBot
    ) -> None:
        chat_id = message.chat.id
        logger.info(f"User {chat_id} called /current_settings")

        user_settings = await check_db_and_settings(
            chat_id, message, bot_for_reply
        )  # Already awaits check_db_and_settings
        if (
            user_settings is None
        ):  # check_db_and_settings itself calls get_user_settings_from_db
            return

        api_key_status = "Using bot's default API key"
        custom_api_key: str | None = user_settings.get("gemini_api_key")
        if custom_api_key is not None:
            key_masked = mask_api_key(custom_api_key) or "(empty key set)"
            api_key_status = (
                f"Using your custom API key: `{key_masked}` \\(🔒 encrypted at rest\\)"
            )
        elif not GOOGLE_API_KEY:
            api_key_status = "No API key available\\. Bot's default is missing, and you haven't set your own.\nPlease use /set_api_key to provide your key."

        current_model = user_settings.get("selected_model", DEFAULT_MODEL_NAME)
        current_message_count = user_settings.get("message_count", 0)
        prefs = get_chat_preferences(chat_id)
        current_thinking = prefs["thinking_level"]
        rich_status = "Enabled" if prefs["rich_messages_enabled"] else "Classic"
        persona_status = "Custom" if prefs["custom_system_prompt"] else "Default"

        settings_text = (
            "*Your Current Settings*:\n"
            f"API Key: {api_key_status}\n"
            f"Chat Model: `{current_model}`\n"
            f"Thinking Depth: `{current_thinking}` \\(change with /thinking\\)\n"
            f"Rich Messages: `{rich_status}`\n"
            f"Voice TTS: `{VOICE_MODEL}` \\(speaker: `{prefs['tts_voice']}`\\)\n"
            f"Image Model: `{IMAGE_GENERATION_MODEL}` \\(ratio: `{prefs['image_aspect_ratio']}`\\)\n"
            f"Music Model: `{MUSIC_GENERATION_MODEL}`\n"
            f"Persona: `{persona_status}`\n"
            f"Web Search Grounding: `{'Enabled' if ENABLE_WEB_SEARCH else 'Disabled'}`\n"
        )

        if custom_api_key is None and DEFAULT_KEY_MESSAGE_LIMIT > 0:
            settings_text += f"Messages Used \\(Default Key\\): {current_message_count} / {DEFAULT_KEY_MESSAGE_LIMIT}\n"
            if current_message_count >= DEFAULT_KEY_MESSAGE_LIMIT:
                settings_text += "  \\(Limit reached. Use /set_api_key for unlimited messages\\.\\)\n"

        studio_markup: telebot_types.InlineKeyboardMarkup | None = None
        if WEBAPP_BASE_URL:
            studio_markup = telebot_types.InlineKeyboardMarkup()
            studio_markup.add(
                telebot_types.InlineKeyboardButton(
                    "✨ Open Gemini Studio & Settings",
                    web_app=telebot_types.WebAppInfo(url=f"{WEBAPP_BASE_URL}/app"),
                )
            )

        try:
            await bot_for_reply.reply_to(
                message,
                settings_text,
                parse_mode="MarkdownV2",
                reply_markup=studio_markup,
            )
            logger.info(f"User {chat_id} /current_settings completed.")
        except Exception as e:
            logger.error(
                f"Failed to send current settings to {chat_id}: {e}", exc_info=True
            )

    async def handle_studio_command(
        message: telebot_types.Message, bot_for_reply: AsyncTeleBot
    ) -> None:
        """Handles /studio command to launch the interactive Telegram Mini App."""
        chat_id = message.chat.id
        if not WEBAPP_BASE_URL:
            await bot_for_reply.reply_to(
                message,
                "The Gemini Studio Mini App requires HTTPS webhook hosting (`WEBHOOK_URL` or `WEBAPP_URL` configured).",
                parse_mode="Markdown",
            )
            return

        markup = telebot_types.InlineKeyboardMarkup()
        markup.add(
            telebot_types.InlineKeyboardButton(
                "✨ Launch Gemini Studio & Settings",
                web_app=telebot_types.WebAppInfo(url=f"{WEBAPP_BASE_URL}/app"),
            )
        )
        try:
            await bot_for_reply.reply_to(
                message,
                "Open **Gemini Studio** to customize your model, thinking depth, TTS voice, persona, API key, or create images & music with **Nano Banana 3** and **Lyria 4**:",
                parse_mode="Markdown",
                reply_markup=markup,
            )
        except Exception as e:
            logger.error(f"Failed to send /studio launcher to {chat_id}: {e}")

    async def handle_unknown_command(
        message: telebot_types.Message, bot_for_reply: AsyncTeleBot
    ) -> None:
        """Handles commands that are not recognized."""
        chat_id = message.chat.id
        logger.warning(f"User {chat_id} sent unknown command: {message.text}")
        try:
            await bot_for_reply.reply_to(
                message,
                "Unknown command\\. Use `/help` to see available commands\\.",
                parse_mode="MarkdownV2",
            )
        except Exception as e:
            logger.error(f"Failed to send unknown command message to {chat_id}: {e}")

    async def handle_thinking_command(
        message: telebot_types.Message, bot_for_reply: AsyncTeleBot
    ) -> None:
        """Handles /thinking command to configure Gemini 4 / 3 reasoning depth."""
        chat_id = message.chat.id
        current_level = get_chat_thinking_level(chat_id)
        markup = telebot_types.InlineKeyboardMarkup(row_width=2)
        buttons: list[telebot_types.InlineKeyboardButton] = []
        for level in VALID_THINKING_LEVELS:
            label = _THINKING_LABELS.get(level, level.title())
            if level == current_level:
                label = f"✅ {label}"
            buttons.append(
                telebot_types.InlineKeyboardButton(
                    label, callback_data=f"{CALLBACK_SET_THINKING_PREFIX}{level}"
                )
            )
        markup.add(*buttons)
        try:
            await bot_for_reply.reply_to(
                message,
                f"Select AI thinking/reasoning depth (current: {current_level}):",
                reply_markup=markup,
            )
        except Exception as e:
            logger.error(f"Failed to send /thinking keyboard to {chat_id}: {e}")

    async def handle_thinking_selection_callback(
        call: telebot_types.CallbackQuery, bot_for_reply: AsyncTeleBot
    ) -> None:
        """Handles inline callback for selecting thinking depth."""
        if call.message is None or not call.data:
            return
        chat_id = call.message.chat.id
        message_id = call.message.message_id
        requested = call.data[len(CALLBACK_SET_THINKING_PREFIX) :]
        applied = set_chat_thinking_level(chat_id, requested)
        try:
            await bot_for_reply.answer_callback_query(
                call.id, f"Thinking depth set to {applied}"
            )
        except Exception:
            pass
        try:
            await bot_for_reply.edit_message_text(
                f"Thinking depth set to `{applied}`\\.",
                chat_id=chat_id,
                message_id=message_id,
                reply_markup=None,
                parse_mode="MarkdownV2",
            )
        except Exception as e:
            logger.error(f"Failed to edit /thinking message for {chat_id}: {e}")

    async def handle_unsupported_content(
        message: telebot_types.Message, bot_for_reply: AsyncTeleBot
    ) -> None:
        """Handles content types not explicitly supported."""
        chat_id = message.chat.id
        logger.warning(
            f"User {chat_id} sent unsupported content type: {message.content_type}"
        )
        try:
            await bot_for_reply.reply_to(
                message,
                "Sorry, I currently support text, photos, voice notes, audio files, and PDF/text documents.",
            )
        except Exception as e:
            logger.error(
                f"Failed to send unsupported content message to {chat_id}: {e}"
            )

    async def handle_animation_message(
        message: telebot_types.Message, bot_for_reply: AsyncTeleBot
    ) -> None:
        """Handles animation messages to provide the file_id for configuration."""
        chat_id = message.chat.id
        animation = message.animation

        if not animation:
            logger.warning(
                f"Animation message received for chat {chat_id} but no animation object found."
            )
            try:
                await bot_for_reply.reply_to(
                    message,
                    "Something went wrong, I couldn't get the animation details.",
                )
            except Exception as e:
                logger.error(
                    f"Failed to send 'no animation details' error to {chat_id}: {e}"
                )
            return

        file_id = animation.file_id
        user_identifier = "Unknown"
        if message.from_user:
            user_identifier = message.from_user.username or str(message.from_user.id)
        logger.info(
            f"Received animation from {chat_id}. File ID: {file_id}. User: {user_identifier}"
        )

        reply_text = (
            f"Animation (GIF) received\\!\n\n"
            f"Its Telegram File ID is: `{file_id}`\n\n"
            f"To use this as your loading animation, set the `LOADING_ANIMATION_FILE_ID` "
            f"variable in your `.env` file to this value\\.\n\n"
            f"Example:\n`LOADING_ANIMATION_FILE_ID={file_id}`"
        )

        try:
            await bot_for_reply.reply_to(
                message, standardize(reply_text), parse_mode="MarkdownV2"
            )
            logger.info(f"Sent animation file_id ({file_id}) to chat {chat_id}")
        except Exception as e:
            logger.error(
                f"Failed to send animation file_id reply to {chat_id}: {e}",
                exc_info=True,
            )

    @bot_instance.message_handler(commands=["start", "help"])
    async def welcome_wrapper(message: telebot_types.Message) -> None:
        await send_welcome(message, bot_instance)

    @bot_instance.message_handler(commands=["reset"])
    async def reset_wrapper(message: telebot_types.Message) -> None:
        await handle_reset(message, bot_instance)

    @bot_instance.message_handler(commands=["new"])
    async def new_chat_wrapper(message: telebot_types.Message) -> None:
        await handle_new_chat(message, bot_instance)

    @bot_instance.message_handler(commands=["rename"])
    async def rename_chat_wrapper(message: telebot_types.Message) -> None:
        await handle_rename_chat(message, bot_instance)

    @bot_instance.message_handler(commands=["delete_chat"])
    async def delete_chat_wrapper(message: telebot_types.Message) -> None:
        await handle_delete_chat(message, bot_instance)

    @bot_instance.message_handler(commands=["set_api_key"])
    async def set_api_key_wrapper(message: telebot_types.Message) -> None:
        await handle_set_api_key_command(message, bot_instance)

    @bot_instance.message_handler(commands=["cancel"])
    async def cancel_wrapper(message: telebot_types.Message) -> None:
        await handle_cancel_command(message, bot_instance)

    @bot_instance.message_handler(commands=["clear_api_key"])
    async def clear_api_key_wrapper(message: telebot_types.Message) -> None:
        await handle_clear_api_key(message, bot_instance)

    @bot_instance.message_handler(commands=["list_models"])
    async def list_models_wrapper(message: telebot_types.Message) -> None:
        await handle_list_models(message, bot_instance)

    @bot_instance.message_handler(commands=["select_model"])
    async def select_model_wrapper(message: telebot_types.Message) -> None:
        await handle_select_model_command(message, bot_instance)

    @bot_instance.message_handler(commands=["current_settings"])
    async def current_settings_wrapper(message: telebot_types.Message) -> None:
        await handle_current_settings(message, bot_instance)

    @bot_instance.message_handler(commands=["thinking"])
    async def thinking_wrapper(message: telebot_types.Message) -> None:
        await handle_thinking_command(message, bot_instance)

    @bot_instance.message_handler(commands=["studio", "settings"])
    async def studio_wrapper(message: telebot_types.Message) -> None:
        await handle_studio_command(message, bot_instance)

    @bot_instance.message_handler(
        func=lambda message: message.text and not message.text.startswith("/"),
        content_types=["text"],
    )
    async def text_message_wrapper(message: telebot_types.Message) -> None:
        chat_id = message.chat.id
        if user_temp_state.get(chat_id, {}).get("awaiting_api_key"):
            api_key_input = message.text.strip() if message.text else ""
            user_temp_state.pop(chat_id, None)  # Clear state
            thread_id = get_message_thread_id(message)

            # Immediately delete the user's message so the raw key doesn't stay in Telegram history.
            msg_deleted = False
            try:
                await bot_instance.delete_message(chat_id, message.message_id)
                msg_deleted = True
            except Exception as del_err:
                logger.warning(
                    f"Could not delete API key chat message for {chat_id}: {del_err}"
                )

            if not api_key_input:
                try:
                    await bot_instance.send_message(
                        chat_id,
                        "API key cannot be empty. Please try `/set_api_key` again.",
                        parse_mode="Markdown",
                        message_thread_id=thread_id,
                    )
                except Exception as e:
                    logger.error(
                        f"Failed to send 'empty API key' message to {chat_id}: {e}"
                    )
                return

            is_valid, validation_error = await validate_gemini_api_key(api_key_input)
            if not is_valid:
                try:
                    await bot_instance.send_message(
                        chat_id,
                        f"❌ {validation_error}\nPlease try `/set_api_key` again.",
                        parse_mode="Markdown",
                        message_thread_id=thread_id,
                    )
                except Exception as e:
                    logger.error(
                        f"Failed to send invalid API key message to {chat_id}: {e}"
                    )
                return

            current_settings = await get_user_settings_from_db(chat_id)
            current_model: str = DEFAULT_MODEL_NAME
            old_key: str | None = None
            if current_settings:
                current_model = current_settings["selected_model"]
                old_key = current_settings.get("gemini_api_key")

            if await save_user_settings_to_db(
                chat_id,
                api_key=api_key_input,
                model_name=current_model,
                message_count=0,
            ):
                invalidate_cached_client(old_key)
                clear_adk_session(chat_id)
                await clear_history_in_db(chat_id)
                masked = mask_api_key(api_key_input) or "****"
                del_note = (
                    " Your message was deleted from chat history\\."
                    if msg_deleted
                    else " Tip: please delete the message containing your key from chat history\\."
                )
                reply_text = (
                    f"🔒 API key validated and saved \\(encrypted at rest, `{masked}`\\)\\."
                    f"{del_note} Your chat history and message count have been reset\\."
                )
                logger.info(f"User {chat_id} API key validated and encrypted.")
            else:
                reply_text = (
                    "Failed to save your API key in the database\\. Please try again\\."
                )
                logger.error(f"Failed to save API key for {chat_id}.")
            try:
                await bot_instance.send_message(
                    chat_id,
                    reply_text,
                    parse_mode="MarkdownV2",
                    message_thread_id=thread_id,
                )
            except Exception as e:
                logger.error(
                    f"Failed to send API key set confirmation to {chat_id}: {e}"
                )
        else:
            await process_user_message(message, process_text_message, bot_instance)

    @bot_instance.message_handler(content_types=["animation"])
    async def animation_message_wrapper(message: telebot_types.Message) -> None:
        """Wrapper for handling animation (GIF) messages to get file_id."""
        await handle_animation_message(message, bot_instance)

    @bot_instance.message_handler(content_types=["photo"])
    async def photo_message_wrapper(message: telebot_types.Message) -> None:
        await process_user_message(message, process_photo_message, bot_instance)

    @bot_instance.message_handler(content_types=["voice", "audio"])
    async def voice_audio_message_wrapper(message: telebot_types.Message) -> None:
        await process_user_message(
            message, process_voice_or_audio_message, bot_instance
        )

    @bot_instance.message_handler(content_types=["document"])
    async def document_message_wrapper(message: telebot_types.Message) -> None:
        await process_user_message(message, process_document_message, bot_instance)

    # --- Callback Query Handlers ---
    @bot_instance.callback_query_handler(
        func=lambda call: call.data.startswith(CALLBACK_SET_MODEL_PREFIX)
    )
    async def model_selection_wrapper(call: telebot_types.CallbackQuery) -> None:
        await handle_model_selection_callback(call, bot_instance)

    @bot_instance.callback_query_handler(
        func=lambda call: call.data.startswith(CALLBACK_SET_THINKING_PREFIX)
    )
    async def thinking_selection_wrapper(call: telebot_types.CallbackQuery) -> None:
        await handle_thinking_selection_callback(call, bot_instance)

    @bot_instance.message_handler(
        content_types=[
            "forum_topic_created",
            "forum_topic_edited",
            "forum_topic_closed",
            "forum_topic_reopened",
            "general_forum_topic_hidden",
            "general_forum_topic_unhidden",
        ]
    )
    async def forum_topic_service_wrapper(message: telebot_types.Message) -> None:
        """Silently acknowledge Telegram Threaded Mode / Forum Topic service events."""
        logger.debug(
            f"Forum topic service event ({message.content_type}) in chat {message.chat.id}, thread={get_message_thread_id(message)}"
        )

    # --- Catch-all Handler ---
    @bot_instance.message_handler(
        func=lambda message: message.text and message.text.startswith("/")
    )
    async def unknown_command_wrapper(message: telebot_types.Message) -> None:
        await handle_unknown_command(message, bot_instance)

    UNSUPPORTED_CONTENT_TYPES = [
        "video",
        "contact",
        "location",
        "venue",
        "game",
        "invoice",
        "successful_payment",
        "sticker",
        "video_note",
        "poll",
        "dice",
        "new_chat_members",
        "left_chat_member",
        "new_chat_title",
        "new_chat_photo",
        "delete_chat_photo",
        "group_chat_created",
        "supergroup_chat_created",
        "channel_chat_created",
        "migrate_to_chat_id",
        "migrate_from_chat_id",
        "pinned_message",
        "web_app_data",
    ]

    @bot_instance.message_handler(
        func=lambda m: True, content_types=UNSUPPORTED_CONTENT_TYPES
    )
    async def unsupported_content_wrapper(message: telebot_types.Message) -> None:
        await handle_unsupported_content(message, bot_instance)

    logger.info("All handlers registered.")
