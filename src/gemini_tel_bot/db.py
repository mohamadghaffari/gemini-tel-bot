import asyncio
import hashlib
import json
import logging
from time import time
from typing import Any, cast

from google.genai import types as genai_types
from supabase import AsyncClient, create_async_client
from supabase.lib.client_options import AsyncClientOptions

from .config import (
    DEFAULT_MODEL_NAME,
    MAX_HISTORY_LENGTH_TURNS,
    SUPABASE_KEY,
    SUPABASE_URL,
)
from .crypto import decrypt_api_key, encrypt_api_key, is_encrypted_api_key
from .custom_types import (
    HistoryTurn,
    SerializedPart,
    UserSettings,
    UserSettingsTableRowUpsert,
)
from .gemini_utils import normalize_or_fallback_model_name

logger = logging.getLogger(__name__)
_cached_supabase_client: AsyncClient | None = None


def get_history_storage_key(chat_id: int, thread_id: int | None = None) -> int:
    """
    Computes the BIGINT storage key for chat_history in Supabase.
    - For the default/General chat (thread_id is None or 0), returns chat_id directly
      for 100% backwards compatibility with existing rows.
    - For Telegram Threaded Mode topics (thread_id > 0), derives a deterministic
      negative 63-bit BIGINT unique to (chat_id, thread_id), requiring no DB schema migration.
    """
    if not thread_id:
        return chat_id
    digest = hashlib.blake2b(
        f"thread:{chat_id}:{thread_id}".encode("utf-8"), digest_size=8
    ).digest()
    positive_63 = int.from_bytes(digest, "big") & 0x7FFFFFFFFFFFFFFF
    if positive_63 == 0:
        positive_63 = 1
    return -positive_63


async def get_supabase_client() -> AsyncClient | None:
    """Initializes and returns the ASYNCHRONOUS Supabase client instance (cached).
    Assumes database tables are already created.
    """
    global _cached_supabase_client
    if _cached_supabase_client is None:
        logger.info("Initializing ASYNC Supabase client...")
        if not SUPABASE_URL or not SUPABASE_KEY:
            logger.critical(
                "SUPABASE_URL or SUPABASE_KEY environment variables not set."
            )
            return None
        try:
            start_time = time()
            _cached_supabase_client = await create_async_client(
                SUPABASE_URL,
                SUPABASE_KEY,
                options=AsyncClientOptions(postgrest_client_timeout=10),
            )
            init_time = time() - start_time
            logger.info(
                f"ASYNC Supabase client initialized successfully in {init_time:.4f} seconds."
            )

        except Exception as e:
            logger.critical(
                f"Failed to initialize ASYNC Supabase client: {e}", exc_info=True
            )
            _cached_supabase_client = None
    return _cached_supabase_client


async def get_user_settings_from_db(chat_id: int) -> UserSettings | None:
    """Fetches user settings from the database using Supabase (async)."""
    logger.info(f"Fetching settings for {chat_id} from Supabase (async)...")
    supabase_client = await get_supabase_client()
    if not supabase_client:
        logger.error("get_user_settings_from_db failed: Supabase client not available.")
        return None

    start_time = time()
    try:
        response = await (
            supabase_client.table("user_settings")
            .select("gemini_api_key, selected_model, message_count")
            .eq("chat_id", chat_id)
            .execute()
        )
        end_time = time() - start_time
        logger.info(
            f"Fetched settings for {chat_id} in {end_time:.4f} seconds (async)."
        )

        if response.data and len(response.data) > 0:
            settings_data = response.data[0]
            if not isinstance(settings_data, dict):
                return {
                    "gemini_api_key": None,
                    "selected_model": DEFAULT_MODEL_NAME,
                    "message_count": 0,
                }
            raw_selected_model = settings_data.get("selected_model", DEFAULT_MODEL_NAME)
            normalized_model = normalize_or_fallback_model_name(
                str(raw_selected_model) if raw_selected_model else DEFAULT_MODEL_NAME
            )
            raw_api_key = settings_data.get("gemini_api_key")
            raw_api_key_str = str(raw_api_key) if raw_api_key is not None else None
            decrypted_key, needs_reencryption = decrypt_api_key(raw_api_key_str)
            raw_msg_count = settings_data.get("message_count", 0)
            msg_count = (
                int(raw_msg_count)
                if isinstance(raw_msg_count, (int, float, str))
                else 0
            )
            if needs_reencryption and decrypted_key:
                try:
                    encrypted_val = encrypt_api_key(decrypted_key)
                    await (
                        supabase_client.table("user_settings")
                        .update({"gemini_api_key": encrypted_val})
                        .eq("chat_id", chat_id)
                        .execute()
                    )
                    logger.info(
                        f"Transparently upgraded legacy API key to encrypted storage for chat {chat_id}."
                    )
                except Exception as reenc_err:
                    logger.warning(
                        f"Could not transparently re-encrypt API key for chat {chat_id}: {reenc_err}"
                    )

            settings: UserSettings = {
                "gemini_api_key": decrypted_key,
                "selected_model": normalized_model,
                "message_count": msg_count,
            }
            logger.debug(
                f"Fetched settings for {chat_id}: model={normalized_model}, "
                f"has_custom_key={bool(decrypted_key)}, message_count={msg_count}"
            )
            return settings
        else:
            logger.info(
                f"No settings found for {chat_id} in Supabase, returning defaults (async)."
            )
            return {
                "gemini_api_key": None,
                "selected_model": DEFAULT_MODEL_NAME,
                "message_count": 0,
            }
    except Exception as e:
        logger.error(
            f"Error fetching settings for {chat_id} from Supabase (async): {e}",
            exc_info=True,
        )
        return None


async def save_user_settings_to_db(
    chat_id: int, api_key: str | None, model_name: str, message_count: int | None = None
) -> bool:
    """Saves or updates user settings in the database using Supabase (async)."""
    logger.info(f"Saving settings for {chat_id} to Supabase (async)...")
    supabase_client = await get_supabase_client()
    if not supabase_client:
        logger.error("Cannot save settings, Supabase client not available.")
        return False

    start_time = time()
    try:
        encrypted_api_key = encrypt_api_key(api_key) if api_key else None
        final_data_to_save: UserSettingsTableRowUpsert = {
            "chat_id": chat_id,
            "gemini_api_key": encrypted_api_key,
            "selected_model": model_name,
            "message_count": message_count,  # Add message_count here
        }

        response = await (
            supabase_client.table("user_settings")
            .upsert(cast(dict[str, Any], final_data_to_save))
            .execute()
        )
        end_time = time() - start_time
        logger.info(
            f"Saved settings for {chat_id} to Supabase in {end_time:.4f} seconds (async)."
        )

        if response.data:
            logger.debug(
                f"Supabase upsert succeeded for {chat_id} (model={model_name}, "
                f"has_custom_key={bool(encrypted_api_key)})."
            )
            return True
        elif hasattr(response, "error") and response.error:
            logger.error(
                f"Supabase upsert error for {chat_id} (async): {response.error}"
            )
            return False
        else:
            logger.warning(
                f"Supabase upsert operation returned no data for {chat_id} but no error (async)."
            )
            return True
    except Exception as e:
        logger.error(
            f"Error saving settings for {chat_id} to Supabase (async): {e}",
            exc_info=True,
        )
        return False


async def migrate_plaintext_api_keys_in_db() -> int:
    """
    One-time migration helper that encrypts any legacy plaintext API keys
    in the Supabase `user_settings` table. Returns the number of upgraded rows.
    """
    supabase_client = await get_supabase_client()
    if not supabase_client:
        logger.error("Cannot migrate plaintext keys: Supabase client not available.")
        return 0

    response = await (
        supabase_client.table("user_settings")
        .select("chat_id, gemini_api_key")
        .not_.is_("gemini_api_key", "null")
        .execute()
    )
    upgraded = 0
    for row in response.data or []:
        if not isinstance(row, dict):
            continue
        chat_id = row.get("chat_id")
        raw_val = row.get("gemini_api_key")
        if not isinstance(chat_id, int) or not isinstance(raw_val, str) or not raw_val:
            continue
        if is_encrypted_api_key(raw_val):
            plaintext, needs_reenc = decrypt_api_key(raw_val)
            if not needs_reenc or not plaintext:
                continue
            new_ciphertext = encrypt_api_key(plaintext)
        else:
            new_ciphertext = encrypt_api_key(raw_val)

        await (
            supabase_client.table("user_settings")
            .update({"gemini_api_key": new_ciphertext})
            .eq("chat_id", chat_id)
            .execute()
        )
        upgraded += 1
    logger.info(f"Encrypted {upgraded} user API key row(s) in Supabase.")
    return upgraded


async def get_history_from_db(
    chat_id: int, thread_id: int | None = None
) -> list[HistoryTurn] | None:
    """Fetches chat history content for a user/thread from Supabase (async)."""
    storage_key = get_history_storage_key(chat_id, thread_id)
    logger.info(
        f"Fetching history for {chat_id} (thread={thread_id}, key={storage_key}) from Supabase (async)..."
    )
    supabase_client = await get_supabase_client()
    if not supabase_client:
        logger.error("get_history_from_db failed: Supabase client not available.")
        return None

    start_time = time()
    try:
        response = await (
            supabase_client.table("chat_history")
            .select("role, parts_json, turn_index")
            .eq("chat_id", storage_key)
            .order("turn_index")
            .execute()
        )
        end_time = time() - start_time
        logger.info(
            f"Fetched history for {chat_id} in {end_time:.4f} seconds ({len(response.data or [])} rows) (async)."
        )

        history: list[HistoryTurn] = []
        if response.data:
            for row_idx, row in enumerate(response.data):
                if not isinstance(row, dict):
                    continue
                role = row.get("role")
                parts_data_raw = row.get("parts_json")
                turn_index_from_db = row.get("turn_index", f"unknown_row_{row_idx}")
                parts_data_intermediate: list[SerializedPart] | None = None

                if isinstance(parts_data_raw, str):
                    try:
                        loaded_json = json.loads(parts_data_raw)
                        if isinstance(loaded_json, list) and all(
                            isinstance(item, dict) for item in loaded_json
                        ):
                            parts_data_intermediate = loaded_json  # type: ignore
                        else:
                            logger.warning(
                                f"Decoded parts_json for chat {chat_id}, turn {turn_index_from_db} is not a list of dicts: {type(loaded_json)}"
                            )
                    except json.JSONDecodeError:
                        logger.error(
                            f"Failed to decode parts_json string for chat {chat_id}, turn {turn_index_from_db}."
                        )
                        continue
                elif isinstance(parts_data_raw, list) and all(
                    isinstance(item, dict) for item in parts_data_raw
                ):
                    parts_data_intermediate = parts_data_raw  # type: ignore
                elif parts_data_raw is None:
                    logger.debug(
                        f"parts_json for chat {chat_id}, turn {turn_index_from_db} is None. Assuming empty parts."
                    )
                    parts_data_intermediate = []
                else:
                    logger.warning(
                        f"parts_json for chat {chat_id}, turn {turn_index_from_db} is of unexpected type or structure: {type(parts_data_raw)}. Skipping."
                    )
                    continue

                if role is not None and parts_data_intermediate is not None:
                    reconstructed_parts: list[genai_types.Part] = []
                    for p_dict_typed in parts_data_intermediate:
                        p_dict: SerializedPart = p_dict_typed
                        part_type = p_dict.get("type")
                        if part_type == "text" and "text" in p_dict:
                            reconstructed_parts.append(
                                genai_types.Part(text=str(p_dict["text"]))
                            )
                        elif part_type == "image":
                            image_text = f"[Image: {p_dict.get('mime_type', 'image')}]"
                            reconstructed_parts.append(
                                genai_types.Part(text=image_text)
                            )
                        elif part_type == "audio":
                            audio_text = f"[Audio: {p_dict.get('mime_type', 'audio')}]"
                            reconstructed_parts.append(
                                genai_types.Part(text=audio_text)
                            )
                        elif part_type == "document":
                            doc_text = (
                                f"[Document: {p_dict.get('mime_type', 'document')}]"
                            )
                            reconstructed_parts.append(genai_types.Part(text=doc_text))
                        elif part_type == "function_call" and "function_call" in p_dict:
                            fc_data = p_dict.get("function_call")
                            if isinstance(fc_data, dict):
                                reconstructed_parts.append(
                                    genai_types.Part(
                                        function_call=genai_types.FunctionCall(
                                            name=str(fc_data.get("name")),
                                            args=fc_data.get("args"),
                                        )
                                    )
                                )
                        elif (
                            part_type == "function_response"
                            and "function_response" in p_dict
                        ):
                            fr_data = p_dict.get("function_response")
                            if isinstance(
                                fr_data, dict
                            ):  # fr_data is SerializedFunctionResponse
                                reconstructed_parts.append(
                                    genai_types.Part(
                                        function_response=genai_types.FunctionResponse(
                                            name=str(fr_data.get("name")),
                                            response=fr_data.get("response"),
                                        )
                                    )
                                )
                    if role in ["user", "model"]:
                        history.append(
                            genai_types.Content(role=role, parts=reconstructed_parts)
                        )
                    else:
                        logger.warning(
                            f"Skipping history row for {chat_id}, turn {turn_index_from_db} with unsupported role '{role}'."
                        )
                elif role is None:
                    logger.warning(
                        f"Skipping turn for {chat_id}, turn_index {turn_index_from_db} due to missing role."
                    )

        if MAX_HISTORY_LENGTH_TURNS > 0 and len(history) > MAX_HISTORY_LENGTH_TURNS:
            logger.info(
                f"History length {len(history)} exceeds MAX_HISTORY_LENGTH_TURNS {MAX_HISTORY_LENGTH_TURNS} for {chat_id}. Truncating (async)."
            )
            history = history[-MAX_HISTORY_LENGTH_TURNS:]
        return history
    except Exception as e:
        logger.error(
            f"Error fetching or reconstructing history for {chat_id} from Supabase (async): {e}",
            exc_info=True,
        )
        return None


async def save_turn_to_db(
    chat_id: int,
    turn_index: int,
    role: str | None,
    parts: list[genai_types.Part] | None,
    thread_id: int | None = None,
) -> bool:
    """Saves a user or model turn to chat_history using Supabase (UPSERTs, async)."""
    storage_key = get_history_storage_key(chat_id, thread_id)
    logger.info(
        f"Saving turn {turn_index} for {chat_id} (thread={thread_id}, {role}) to Supabase (async)..."
    )
    supabase_client = await get_supabase_client()
    if not supabase_client:
        logger.error("Cannot save turn, Supabase client not available.")
        return False

    start_time = time()
    parts_data_to_save: list[SerializedPart] = []

    if parts is not None:
        logger.debug(
            f"save_turn_to_db: chat_id={chat_id}, turn_index={turn_index}, role={role}, received parts: {parts}"
        )
        for i, part_object in enumerate(parts):
            logger.debug(f"Processing part {i}: {part_object}")
            part_dict: SerializedPart | None = None
            if hasattr(part_object, "text") and part_object.text is not None:
                logger.debug(f"Part {i} has text: '{part_object.text}'")
                part_dict = SerializedPart(type="text", text=part_object.text)
            elif (
                hasattr(part_object, "inline_data")
                and part_object.inline_data is not None
            ):
                mime = part_object.inline_data.mime_type or "application/octet-stream"
                logger.debug(f"Part {i} has inline_data: mime_type='{mime}'")
                if mime.startswith("image/"):
                    part_dict = SerializedPart(
                        type="image",
                        mime_type=mime,
                        data_placeholder=f"Inline image ({mime})",
                    )
                elif mime.startswith("audio/"):
                    part_dict = SerializedPart(
                        type="audio",
                        mime_type=mime,
                        data_placeholder=f"Inline audio ({mime})",
                    )
                else:
                    part_dict = SerializedPart(
                        type="document",
                        mime_type=mime,
                        data_placeholder=f"Inline document ({mime})",
                    )
            elif (
                hasattr(part_object, "function_response")
                and part_object.function_response is not None
            ):
                logger.debug(
                    f"Part {i} has function_response: name='{part_object.function_response.name}'"
                )
                part_dict = SerializedPart(
                    type="function_response",
                    function_response={
                        "name": part_object.function_response.name or "",
                        "response": part_object.function_response.response or {},
                    },
                )
            elif (
                hasattr(part_object, "function_call")
                and part_object.function_call is not None
            ):
                logger.debug(
                    f"Part {i} has function_call: name='{part_object.function_call.name}'"
                )
                part_dict = SerializedPart(
                    type="function_call",
                    function_call={
                        "name": part_object.function_call.name or "",
                        "args": part_object.function_call.args or {},
                    },
                )

            if part_dict:
                parts_data_to_save.append(part_dict)
                logger.debug(f"Part {i} serialized to: {part_dict}")
            else:
                logger.warning(
                    f"Turn {turn_index} for chat {chat_id}, part {i} couldn't be serialized to known types. Part content: {part_object}"
                )
    else:
        logger.debug(
            f"save_turn_to_db: chat_id={chat_id}, turn_index={turn_index}, role={role}, input parts list was None. Saving with empty parts_json."
        )

    parts_json_to_store = json.dumps(parts_data_to_save)
    logger.debug(
        f"Storing parts_json for turn {turn_index}, chat {chat_id} ({role}): {parts_json_to_store}"
    )

    try:
        data_to_save = {
            "chat_id": storage_key,
            "turn_index": turn_index,
            "role": role,
            "parts_json": parts_json_to_store,
        }
        response = (
            await supabase_client.table("chat_history").upsert(data_to_save).execute()
        )
        end_time = time() - start_time
        logger.info(
            f"Saved turn {turn_index} for {chat_id} ({role}) to Supabase in {end_time:.4f} seconds (async)."
        )

        if response.data:
            return True
        elif hasattr(response, "error") and response.error:
            logger.error(
                f"Supabase upsert error for turn {turn_index}, chat {chat_id} (async): {response.error}"
            )
            return False
        else:
            logger.warning(
                f"Supabase upsert for turn {turn_index}, chat {chat_id} returned no data but no error (async). Response: {response}"
            )
            return True
    except Exception as e:
        logger.error(
            f"Error saving turn {turn_index} for {chat_id} ({role}) to Supabase (async): {e}",
            exc_info=True,
        )
        return False


async def clear_history_in_db(chat_id: int, thread_id: int | None = None) -> bool:
    """Clears chat history for a user/thread in Supabase (async)."""
    storage_key = get_history_storage_key(chat_id, thread_id)
    logger.info(
        f"Clearing history for {chat_id} (thread={thread_id}, key={storage_key}) in Supabase (async)..."
    )
    supabase_client = await get_supabase_client()
    if not supabase_client:
        logger.error("Cannot clear history, Supabase client not available.")
        return False

    start_time = time()
    try:
        response = await (
            supabase_client.table("chat_history")
            .delete()
            .eq("chat_id", storage_key)
            .execute()
        )
        end_time = time() - start_time
        logger.info(
            f"Cleared history for {chat_id} in Supabase in {end_time:.4f} seconds (async). Response data: {response.data}"
        )
        if hasattr(response, "error") and response.error:
            logger.error(
                f"Supabase delete error for chat {chat_id} (async): {response.error}"
            )
            return False
        return True
    except Exception as e:
        logger.error(
            f"Error clearing history for {chat_id} in Supabase (async): {e}",
            exc_info=True,
        )
        return False
