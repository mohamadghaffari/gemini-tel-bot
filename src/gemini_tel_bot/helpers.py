import html
import logging
import re
from typing import Any

import telegramify_markdown
from google import genai
from telebot import types as telebot_types
from telebot.async_telebot import AsyncTeleBot
from telegramify_markdown.config import get_runtime_config
from telegramify_markdown.content import ContentType, File, Photo, Text
from telegramify_markdown.entity import MessageEntity as TgMdEntity
from telegramify_markdown.entity import utf16_len

from .config import (
    DEFAULT_KEY_MESSAGE_LIMIT,
    DEFAULT_MODEL_NAME,
    ENABLE_REACTIONS,
    GOOGLE_API_KEY,
    WEBAPP_BASE_URL,
)
from .custom_types import UserSettings
from .db import get_supabase_client, get_user_settings_from_db, save_user_settings_to_db
from .gemini_utils import get_user_client

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger(__name__)

get_runtime_config().markdown_symbol.heading_level_1 = "📌"
get_runtime_config().markdown_symbol.link = "🔗"

_DRAFT_TEXT_LIMIT = 4096
_RICH_TEXT_LIMIT = 28000
_MERMAID_BLOCK_RE = re.compile(r"```mermaid\s*\n(.*?)```", re.DOTALL | re.IGNORECASE)
_RTL_CHAR_RE = re.compile(r"[\u0590-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF]")


def is_rtl_text(text: str) -> bool:
    """Detects whether the text is predominantly right-to-left (Persian, Arabic, Hebrew)."""
    if not text:
        return False
    rtl_matches = _RTL_CHAR_RE.findall(text)
    if len(rtl_matches) < 3:
        return False
    latin_count = sum(1 for ch in text if "A" <= ch <= "Z" or "a" <= ch <= "z")
    return len(rtl_matches) >= latin_count


def get_message_thread_id(message: telebot_types.Message | None) -> int | None:
    """Extracts a positive Telegram message_thread_id (for Threaded Mode / Forum Topics), or None."""
    if message is None:
        return None
    tid = getattr(message, "message_thread_id", None)
    if isinstance(tid, int) and tid > 0:
        return tid
    return None


async def set_message_reaction_safe(
    bot_instance: AsyncTeleBot,
    chat_id: int,
    message_id: int,
    emoji: str | None = "👀",
) -> None:
    """Best-effort Telegram emoji reaction on a message (pass emoji=None to clear)."""
    if not ENABLE_REACTIONS:
        return
    try:
        reaction_list: list[telebot_types.ReactionType] = (
            [telebot_types.ReactionTypeEmoji(emoji)] if emoji else []
        )
        await bot_instance.set_message_reaction(
            chat_id=chat_id,
            message_id=message_id,
            reaction=reaction_list,
        )
    except Exception as e:
        logger.debug(
            f"set_message_reaction ({emoji}) skipped/unsupported for chat {chat_id}: {e}"
        )


async def send_chat_action_safe(
    bot_instance: AsyncTeleBot,
    chat_id: int,
    action: str = "typing",
    message_thread_id: int | None = None,
) -> None:
    """Best-effort Telegram chat action indicator (typing, upload_photo, record_voice, etc.)."""
    try:
        await bot_instance.send_chat_action(
            chat_id=chat_id, action=action, message_thread_id=message_thread_id
        )
    except Exception as e:
        logger.debug(f"send_chat_action ({action}) skipped for chat {chat_id}: {e}")


async def register_bot_commands(bot_instance: AsyncTeleBot) -> None:
    """Registers the bot's native Telegram `/` command menu and optional Studio Mini App button."""
    commands = [
        telebot_types.BotCommand("new", "Start a new conversation thread"),
        telebot_types.BotCommand("studio", "Open Gemini Studio & Settings Mini App"),
        telebot_types.BotCommand("rename", "Rename the current conversation thread"),
        telebot_types.BotCommand(
            "delete_chat", "Delete the current conversation thread"
        ),
        telebot_types.BotCommand("select_model", "Choose Gemini 4 / 3 / Gemma model"),
        telebot_types.BotCommand("thinking", "Adjust AI reasoning / thinking depth"),
        telebot_types.BotCommand("list_models", "List all available Gemini models"),
        telebot_types.BotCommand("current_settings", "View active model & settings"),
        telebot_types.BotCommand("reset", "Clear history in this conversation"),
        telebot_types.BotCommand("set_api_key", "Set your personal Gemini API key"),
        telebot_types.BotCommand("clear_api_key", "Revert to bot default API key"),
        telebot_types.BotCommand("help", "Show help & supported features"),
    ]
    try:
        await bot_instance.set_my_commands(commands)
        logger.info(f"Registered {len(commands)} Telegram bot commands.")
    except Exception as e:
        logger.warning(f"Failed to register Telegram bot commands: {e}")

    if WEBAPP_BASE_URL:
        try:
            await bot_instance.set_chat_menu_button(
                menu_button=telebot_types.MenuButtonWebApp(
                    text="Studio",
                    web_app=telebot_types.WebAppInfo(url=f"{WEBAPP_BASE_URL}/app"),
                )
            )
            logger.info(
                f"Configured Telegram MenuButtonWebApp pointing to {WEBAPP_BASE_URL}/app"
            )
        except Exception as e:
            logger.warning(f"Failed to set MenuButtonWebApp: {e}")


def to_telebot_entities(
    entities: list[TgMdEntity] | None,
) -> list[telebot_types.MessageEntity] | None:
    """Converts telegramify-markdown MessageEntity objects into pyTelegramBotAPI MessageEntity objects."""
    if not entities:
        return None
    return [telebot_types.MessageEntity(**e.to_dict()) for e in entities]


def _tail_by_utf16(text: str, limit: int) -> str:
    """Return the tail of text within limit UTF-16 code units without splitting surrogate pairs."""
    total = 0
    for i in range(len(text) - 1, -1, -1):
        total += 2 if ord(text[i]) > 0xFFFF else 1
        if total > limit:
            return text[i + 1 :]
    return text


async def stream_draft_update(
    bot_instance: AsyncTeleBot,
    chat_id: int,
    draft_id: int,
    markdown_text: str,
    message_thread_id: int | None = None,
) -> bool:
    """
    Streams an ephemeral draft message update to Telegram using sendMessageDraft.
    Pass empty markdown_text="" to display Telegram's native 'Thinking…' placeholder.
    Returns True if successful, False if draft streaming is unsupported or failed.
    """
    try:
        if not markdown_text:
            await bot_instance.send_message_draft(
                chat_id=chat_id,
                draft_id=draft_id,
                text="",
                message_thread_id=message_thread_id,
            )
            return True

        plain_text, md_entities = telegramify_markdown.convert(
            markdown_text, latex_escape=True
        )
        if not plain_text:
            plain_text = markdown_text
            md_entities = []

        if utf16_len(plain_text) > _DRAFT_TEXT_LIMIT:
            plain_text = _tail_by_utf16(plain_text, _DRAFT_TEXT_LIMIT)
            telebot_entities = None
        else:
            telebot_entities = to_telebot_entities(md_entities)

        await bot_instance.send_message_draft(
            chat_id=chat_id,
            draft_id=draft_id,
            text=plain_text,
            entities=telebot_entities,
            message_thread_id=message_thread_id,
        )
        return True
    except Exception as e:
        logger.debug(
            f"send_message_draft failed or unsupported for chat {chat_id}: {e}"
        )
        return False


async def stream_rich_draft_update(
    bot_instance: AsyncTeleBot,
    chat_id: int,
    draft_id: int,
    markdown_text: str = "",
    thinking_text: str = "",
    message_thread_id: int | None = None,
) -> bool:
    """
    Streams an ephemeral Telegram Rich Message draft via sendRichMessageDraft (Bot API 10.1+).
    Uses <tg-thinking> while reasoning/running tools, then streams rich Markdown (tables, math, headings).
    Automatically falls back to standard send_message_draft if Rich Drafts fail.
    """
    try:
        if not markdown_text.strip():
            safe_thinking = html.escape(thinking_text.strip() or "Thinking...")
            if len(safe_thinking) > 500:
                safe_thinking = "..." + safe_thinking[-497:]
            rich_msg = telebot_types.InputRichMessage(
                html=f"<tg-thinking>{safe_thinking}</tg-thinking>",
                is_rtl=is_rtl_text(thinking_text),
            )
        else:
            trimmed = (
                markdown_text[-_RICH_TEXT_LIMIT:]
                if len(markdown_text) > _RICH_TEXT_LIMIT
                else markdown_text
            )
            rich_msg = telebot_types.InputRichMessage(
                markdown=trimmed,
                is_rtl=is_rtl_text(trimmed),
            )

        await bot_instance.send_rich_message_draft(
            chat_id=chat_id,
            draft_id=draft_id,
            rich_message=rich_msg,
            message_thread_id=message_thread_id,
        )
        return True
    except Exception as e:
        logger.debug(
            f"send_rich_message_draft failed for chat {chat_id}, falling back to send_message_draft: {e}"
        )
        fallback_text = markdown_text or thinking_text
        return await stream_draft_update(
            bot_instance,
            chat_id,
            draft_id,
            fallback_text,
            message_thread_id=message_thread_id,
        )


def _split_rich_markdown_chunks(text: str, limit: int = _RICH_TEXT_LIMIT) -> list[str]:
    """Splits long Markdown text cleanly at paragraph boundaries within the Rich Message limit."""
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    remaining = text
    while len(remaining) > limit:
        split_at = remaining.rfind("\n\n", 0, limit)
        if split_at < limit // 2:
            split_at = remaining.rfind("\n", 0, limit)
        if split_at <= 0:
            split_at = limit
        chunks.append(remaining[:split_at].rstrip())
        remaining = remaining[split_at:].lstrip()
    if remaining:
        chunks.append(remaining)
    return chunks


async def send_rich_or_standard_message(
    message: telebot_types.Message,
    text: str,
    bot_instance: AsyncTeleBot,
    *,
    use_rich: bool = True,
    model_name: str | None = None,
    tools_used: list[str] | None = None,
    thinking_summary: str | None = None,
) -> None:
    """
    Sends a formatted AI response using Telegram Rich Messages (sendRichMessage) when enabled,
    supporting native tables, LaTeX math, headings, collapsible <details> reasoning, RTL auto-detection,
    and 32K char limits. Renders Mermaid diagrams as photos and gracefully falls back to
    split_and_send_message if sendRichMessage is unsupported or fails.
    """
    if not use_rich:
        await split_and_send_message(message, text, bot_instance)
        return

    thread_id = get_message_thread_id(message)
    chat_id = message.chat.id

    mermaid_blocks = _MERMAID_BLOCK_RE.findall(text)
    body_text = text
    if mermaid_blocks:
        body_text = _MERMAID_BLOCK_RE.sub(
            "\n*(See rendered Mermaid diagram below)*\n", text
        ).strip()

    rich_parts: list[str] = []
    if thinking_summary and thinking_summary.strip():
        clean_thought = thinking_summary.strip()
        if len(clean_thought) > 4000:
            clean_thought = clean_thought[:3997] + "..."
        rich_parts.append(
            f"<details>\n<summary>💭 Reasoning</summary>\n\n{clean_thought}\n\n</details>"
        )

    if body_text:
        rich_parts.append(body_text)

    footer_items: list[str] = []
    if model_name:
        clean_model = model_name.replace("models/", "")
        footer_items.append(f"⚡ {clean_model}")
    if tools_used:
        tool_labels = {
            "web_search": "🔍 Web Search",
            "get_weather": "🌦️ Weather",
            "generate_image": "🎨 Nano Banana",
            "generate_music": "🎵 Lyria 4",
            "generate_speech": "🗣️ Gemini TTS",
            "url_context": "🔗 URL Context",
        }
        seen: list[str] = []
        for t in tools_used:
            label = tool_labels.get(t)
            if label and label not in seen:
                seen.append(label)
        footer_items.extend(seen)

    if footer_items:
        rich_parts.append(f"---\n*{' · '.join(footer_items)}*")

    full_rich_md = "\n\n".join(rich_parts) if rich_parts else text
    chunks = _split_rich_markdown_chunks(full_rich_md)

    try:
        for idx, chunk in enumerate(chunks):
            reply_params = (
                telebot_types.ReplyParameters(message.message_id) if idx == 0 else None
            )
            rich_msg = telebot_types.InputRichMessage(
                markdown=chunk,
                is_rtl=is_rtl_text(chunk),
            )
            await bot_instance.send_rich_message(
                chat_id=chat_id,
                rich_message=rich_msg,
                message_thread_id=thread_id,
                reply_parameters=reply_params,
            )

        for mermaid_code in mermaid_blocks:
            await split_and_send_message(
                message, f"```mermaid\n{mermaid_code.strip()}\n```", bot_instance
            )
        return
    except Exception as rich_err:
        logger.warning(
            f"send_rich_message failed for chat {chat_id} ({rich_err}); falling back to standard split_and_send_message."
        )
        await split_and_send_message(message, text, bot_instance)


async def _try_fix_and_resend_mermaid(
    original_mermaid_code: str,
    bot_instance: AsyncTeleBot,
    original_message: telebot_types.Message,
) -> bool:
    """
    Attempts to fix common Mermaid syntax issues and re-render.
    Returns True if successfully fixed and sent, False otherwise.
    """
    logger.info(f"Attempting to fix Mermaid syntax for chat {original_message.chat.id}")
    fixed_mermaid_code = original_mermaid_code

    def quote_label(match: re.Match[str]) -> str:
        node_id = match.group(1)
        label_content = match.group(2)
        if label_content.startswith('"') and label_content.endswith('"'):
            return f"{node_id}[{label_content}]"  # Already quoted
        escaped_label_content = label_content.replace('"', '\\"')
        return f'{node_id}["{escaped_label_content}"]'

    try:
        fixed_mermaid_code = re.sub(
            r"(\w+)\s*\[\s*([^\]\n]+?)\s*\]", quote_label, fixed_mermaid_code
        )
        logger.info(
            f"Mermaid code after attempting to quote labels for chat {original_message.chat.id}:\n{fixed_mermaid_code}"
        )
    except Exception as e_fix_re:
        logger.error(
            f"Error during Mermaid regex fix for chat {original_message.chat.id}: {e_fix_re}"
        )
        return False

    if fixed_mermaid_code == original_mermaid_code:
        logger.info(
            f"Mermaid fix did not change the code for chat {original_message.chat.id}. No re-render attempt with this fix."
        )
        return False

    try:
        logger.info(
            f"Re-rendering fixed Mermaid code for chat {original_message.chat.id}..."
        )
        fixed_boxes = await telegramify_markdown.telegramify(
            content=f"```mermaid\n{fixed_mermaid_code}\n```",
            latex_escape=True,
            render_mermaid=True,
            max_message_length=4090,
        )

        for item in fixed_boxes:
            if isinstance(item, Photo):
                logger.info(
                    f"Successfully re-rendered fixed Mermaid as PHOTO for chat {original_message.chat.id}. Sending."
                )
                await bot_instance.send_photo(
                    original_message.chat.id,
                    (item.file_name, item.file_data),
                    caption="Rendered diagram (auto-fixed attempt):",
                    message_thread_id=get_message_thread_id(original_message),
                )
                return True
            elif isinstance(item, File) and item.file_name == "invalid_mermaid.txt":
                logger.warning(
                    f"Re-rendering fixed Mermaid still resulted in invalid_mermaid.txt for chat {original_message.chat.id}."
                )
                return False

        logger.info(
            f"Re-rendering fixed Mermaid did not produce a sendable PHOTO for chat {original_message.chat.id}."
        )
        return False

    except Exception as e_rerender:
        logger.error(
            f"Exception during re-rendering of fixed Mermaid for chat {original_message.chat.id}: {e_rerender}"
        )
        return False


async def split_and_send_message(
    message: telebot_types.Message,
    text: str,
    bot_instance: AsyncTeleBot,
    **kwargs: Any,
) -> None:
    thread_id = get_message_thread_id(message)
    try:
        boxes = await telegramify_markdown.telegramify(
            content=text,
            latex_escape=True,
            render_mermaid=True,
            max_message_length=4090,
        )

        for item in boxes:
            try:
                if isinstance(item, Text) or item.content_type == ContentType.TEXT:
                    assert isinstance(item, Text)
                    await bot_instance.reply_to(
                        message,
                        item.text,
                        entities=to_telebot_entities(item.entities),
                        message_thread_id=thread_id,
                    )
                elif isinstance(item, Photo) or item.content_type == ContentType.PHOTO:
                    assert isinstance(item, Photo)
                    file_name_to_send = item.file_name
                    logger.debug(
                        f"Attempting to send PHOTO with filename: {file_name_to_send}"
                    )
                    await bot_instance.send_photo(
                        message.chat.id,
                        (file_name_to_send, item.file_data),
                        caption=item.caption_text or None,
                        caption_entities=to_telebot_entities(item.caption_entities),
                        message_thread_id=thread_id,
                    )
                elif isinstance(item, File) or item.content_type == ContentType.FILE:
                    assert isinstance(item, File)
                    file_name_to_send = item.file_name
                    logger.debug(
                        f"Attempting to send FILE with filename: {file_name_to_send}"
                    )
                    if file_name_to_send == "invalid_mermaid.txt" and item.file_data:
                        logger.warning(
                            f"Mermaid diagram rendering failed for chat {message.chat.id}. Original code in item.file_data."
                        )
                        original_mermaid_code_bytes = item.file_data
                        try:
                            original_mermaid_code_str = (
                                original_mermaid_code_bytes.decode("utf-8")
                            )
                            fix_successful = await _try_fix_and_resend_mermaid(
                                original_mermaid_code_str,
                                bot_instance,
                                message,
                            )
                            if fix_successful:
                                logger.info(
                                    f"Successfully fixed and resent Mermaid diagram for chat {message.chat.id}."
                                )
                                continue
                        except UnicodeDecodeError as ude:
                            logger.error(
                                f"Could not decode original mermaid code for fix attempt: {ude}"
                            )

                        await bot_instance.reply_to(
                            message,
                            "⚠️ I tried to generate a Mermaid diagram, but it couldn't be rendered automatically (even after an auto-fix attempt). Here's the raw code:",
                        )
                        try:
                            raw_mermaid_to_send_str = (
                                original_mermaid_code_bytes.decode("utf-8")
                            )
                            escaped_mermaid_code = raw_mermaid_to_send_str.replace(
                                "`", "\\`"
                            )
                            await bot_instance.reply_to(
                                message,
                                f"```mermaid\n{escaped_mermaid_code}\n```",
                                parse_mode="MarkdownV2",
                            )
                        except Exception as e_decode_send_raw:
                            logger.error(
                                f"Failed to decode or send raw original mermaid code: {e_decode_send_raw}"
                            )
                            await bot_instance.send_document(
                                message.chat.id,
                                (
                                    file_name_to_send,
                                    original_mermaid_code_bytes,
                                ),
                                caption="Raw Mermaid code (failed to send as text).",
                                message_thread_id=thread_id,
                            )
                    else:
                        await bot_instance.send_document(
                            message.chat.id,
                            (file_name_to_send, item.file_data),
                            caption=item.caption_text or None,
                            caption_entities=to_telebot_entities(item.caption_entities),
                            message_thread_id=thread_id,
                        )
            except Exception as send_error:
                logger.error(f"Error sending item {item.content_type}: {send_error}")
                await bot_instance.send_message(
                    message.chat.id,
                    f"⚠️ Error processing part of the message: {send_error}",
                    message_thread_id=thread_id,
                )

    except Exception as telegramify_error:
        logger.error(f"Error during telegramify processing: {telegramify_error}")
        try:
            await bot_instance.reply_to(message, text[:4090])
        except Exception as fallback_err:
            logger.error(f"Fallback reply_to also failed: {fallback_err}")


async def check_db_and_settings(
    chat_id: int, message: telebot_types.Message, bot_instance: AsyncTeleBot
) -> UserSettings | None:
    """Helper to check DB availability and fetch settings, sends error replies if needed."""
    if not await get_supabase_client():
        await bot_instance.reply_to(
            message,
            "Database service is not available. Bot may not function correctly.",
        )
        logger.error(f"DB unavailable for {chat_id}.")
        return None

    user_settings = await get_user_settings_from_db(chat_id)
    if user_settings is None:
        await bot_instance.reply_to(
            message, "Error fetching your settings from the database."
        )
        logger.error(f"Failed to fetch settings for {chat_id}.")
        return None

    return user_settings


async def check_ai_client(
    chat_id: int,
    message: telebot_types.Message,
    user_settings: UserSettings,
    bot_instance: AsyncTeleBot,
) -> genai.Client | None:
    """Helper to get AI client based on settings, sends error reply if needed."""
    api_key_to_use = user_settings.get("gemini_api_key") or GOOGLE_API_KEY

    if not api_key_to_use:
        error_msg = "AI service not available. The bot's default API key (GOOGLE_API_KEY) is missing, and you haven't set your own.\n\nPlease use `/set_api_key` to provide your key."
        await bot_instance.reply_to(message, error_msg, parse_mode="Markdown")
        logger.error(f"No API key available for {chat_id}.")
        return None

    client_for_user = get_user_client(api_key_to_use)
    if client_for_user is None:
        error_msg = f"Failed to initialize AI client with the provided API key (starts with {api_key_to_use[:4]}). Please check your key using `/current_settings` or try setting it again with `/set_api_key`."
        await bot_instance.reply_to(message, error_msg, parse_mode="Markdown")
        return None

    return client_for_user


async def check_message_limit_and_increment(
    chat_id: int,
    message: telebot_types.Message,
    user_settings: UserSettings,
    bot_instance: AsyncTeleBot,
) -> bool:
    """
    Helper to check message limit for default key users and increment count.
    Returns True if allowed to proceed, False otherwise (sends message).
    """
    if user_settings.get("gemini_api_key") is None:
        current_count = user_settings.get("message_count", 0)

        if DEFAULT_KEY_MESSAGE_LIMIT <= 0:
            return True

        if current_count >= DEFAULT_KEY_MESSAGE_LIMIT:
            limit_message = f"You have reached the {DEFAULT_KEY_MESSAGE_LIMIT}-message limit for users without a custom API key.\n\nPlease set your own API key using `/set_api_key` to continue chatting without limits."
            await bot_instance.reply_to(message, limit_message, parse_mode="Markdown")
            logger.info(f"User {chat_id} hit default key message limit.")
            return False

        else:
            latest_settings = await get_user_settings_from_db(chat_id)
            if latest_settings:
                count_to_save = latest_settings.get("message_count", 0) + 1
                logger.info(
                    f"Attempting to increment message count for {chat_id} to {count_to_save}."
                )

                if await save_user_settings_to_db(
                    chat_id,
                    api_key=latest_settings.get("gemini_api_key"),
                    model_name=latest_settings.get(
                        "selected_model", DEFAULT_MODEL_NAME
                    ),
                    message_count=count_to_save,
                ):
                    logger.info(f"Message count incremented and saved for {chat_id}.")

                    messages_remaining = DEFAULT_KEY_MESSAGE_LIMIT - count_to_save
                    if DEFAULT_KEY_MESSAGE_LIMIT > 0:
                        if messages_remaining == 1:
                            warning_message = "You have 1 message remaining with the default API key.\n\nPlease use `/set_api_key` to provide your own Gemini API key to send more messages after this one."
                            try:
                                await bot_instance.send_message(
                                    chat_id,
                                    warning_message,
                                    parse_mode="Markdown",
                                    message_thread_id=get_message_thread_id(message),
                                )
                                logger.info(
                                    f"Sent limit warning: 1 message remaining for {chat_id}."
                                )
                            except Exception as send_warn_e:
                                logger.error(
                                    f"Failed to send limit warning message to {chat_id}: {send_warn_e}"
                                )
                        elif messages_remaining == 0 and DEFAULT_KEY_MESSAGE_LIMIT > 0:
                            final_warning_message = f"This is your {DEFAULT_KEY_MESSAGE_LIMIT}th and final message using the default API key.\n\nTo send more messages, please use `/set_api_key` to provide your own Gemini API key."
                            try:
                                await bot_instance.send_message(
                                    chat_id,
                                    final_warning_message,
                                    parse_mode="Markdown",
                                    message_thread_id=get_message_thread_id(message),
                                )
                                logger.info(
                                    f"Sent final limit warning message to {chat_id}."
                                )
                            except Exception as send_warn_e:
                                logger.error(
                                    f"Failed to send final limit warning message to {chat_id}: {send_warn_e}"
                                )

                    return True

                else:
                    logger.error(f"Failed to save updated message count for {chat_id}.")
                    await bot_instance.reply_to(
                        message, "Error saving message count. Please try again."
                    )
                    return False
            else:
                logger.error(
                    f"Failed to refetch settings to update message count for {chat_id}."
                )
                await bot_instance.reply_to(message, "Error updating message count.")
                return False

    return True


def sanitize_filename(text: str, max_length: int = 40) -> str:
    """Cleans and truncates text to be used as a part of a filename."""
    if not text:
        return "speech_audio"
    text = re.sub(r"[^\w\s-]", "", text).strip()
    text = re.sub(r"[-\s]+", "_", text)
    if len(text) > max_length:
        text = text[:max_length]
        if "_" in text:
            last_underscore_pos = text.rfind("_")
            if last_underscore_pos > 0:
                text = text[:last_underscore_pos]
    if not text:
        return "speech_audio"
    return text
