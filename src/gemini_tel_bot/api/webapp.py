import base64
import hashlib
import hmac
import json
import logging
import os
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

from fastapi import APIRouter, Depends, Header, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from ..config import (
    BOT_API_KEY,
    DEFAULT_KEY_MESSAGE_LIMIT,
    DEFAULT_MODEL_NAME,
    GOOGLE_API_KEY,
    IMAGE_GENERATION_MODEL,
    MUSIC_GENERATION_MODEL,
    VOICE_MODEL,
)
from ..crypto import mask_api_key
from ..db import get_user_settings_from_db, save_user_settings_to_db
from ..gemini_utils import (
    MODEL_DISPLAY_METADATA,
    fetch_available_models_for_user,
    invalidate_cached_client,
    model_supports_thinking,
    normalize_or_fallback_model_name,
    validate_gemini_api_key,
)
from ..multi_tool_agent.tools import (
    generate_image_impl,
    generate_music_impl,
    generate_speech_impl,
)
from ..preferences import (
    AVAILABLE_ASPECT_RATIOS,
    AVAILABLE_TTS_VOICES,
    PERSONA_PRESETS,
    VALID_THINKING_LEVELS,
    get_chat_preferences,
    update_chat_preferences,
)
from ..processing import clear_adk_session

logger = logging.getLogger(__name__)

router = APIRouter(tags=["webapp"])

_WEBAPP_HTML_PATH = Path(__file__).parent / "webapp_ui.html"
_INIT_DATA_MAX_AGE_SECONDS = 86400  # 24 hours


class TelegramWebAppUser(BaseModel):
    chat_id: int
    first_name: str = ""
    username: str = ""


class UpdateSettingsRequest(BaseModel):
    selected_model: str | None = None
    thinking_level: str | None = None
    tts_voice: str | None = None
    image_aspect_ratio: str | None = None
    custom_system_prompt: str | None = Field(default=None, max_length=1500)
    rich_messages_enabled: bool | None = None
    send_images_as_file: bool | None = None
    gemini_api_key: str | None = None  # Set to "__CLEAR__" to remove custom key


class VoicePreviewRequest(BaseModel):
    voice_name: str = "Kore"


class StudioImageRequest(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=1000)
    aspect_ratio: str = "1:1"
    send_to_chat: bool = True
    send_as_file: bool = False
    reference_image_base64: str | None = None
    reference_image_mime_type: str | None = None


class StudioMusicRequest(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=1000)
    send_to_chat: bool = True


def _validate_telegram_init_data(init_data: str) -> TelegramWebAppUser:
    """Validates Telegram Mini App initData using HMAC-SHA256 with BOT_API_KEY."""
    if not BOT_API_KEY:
        raise HTTPException(status_code=503, detail="Bot token is not configured.")
    if not init_data:
        raise HTTPException(
            status_code=401,
            detail="Missing Telegram Mini App authentication (open this page inside Telegram).",
        )

    parsed_pairs = parse_qsl(init_data, keep_blank_values=True)
    data_map = dict(parsed_pairs)
    received_hash = data_map.pop("hash", None)
    if not received_hash:
        raise HTTPException(status_code=401, detail="Missing initData signature hash.")

    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(data_map.items()))
    secret_key = hmac.new(
        b"WebAppData", BOT_API_KEY.encode("utf-8"), hashlib.sha256
    ).digest()
    computed_hash = hmac.new(
        secret_key, data_check_string.encode("utf-8"), hashlib.sha256
    ).hexdigest()

    if not hmac.compare_digest(computed_hash, received_hash):
        raise HTTPException(status_code=401, detail="Invalid Telegram signature.")

    auth_date_raw = data_map.get("auth_date")
    if auth_date_raw:
        try:
            auth_ts = int(auth_date_raw)
            if abs(time.time() - auth_ts) > _INIT_DATA_MAX_AGE_SECONDS:
                raise HTTPException(
                    status_code=401,
                    detail="Telegram session expired. Please reopen the Mini App.",
                )
        except ValueError:
            raise HTTPException(status_code=401, detail="Malformed auth_date.")

    user_json = data_map.get("user")
    if not user_json:
        raise HTTPException(
            status_code=401, detail="Missing user payload in Telegram initData."
        )

    try:
        user_obj = json.loads(user_json)
        chat_id = int(user_obj["id"])
    except Exception as e:
        raise HTTPException(status_code=401, detail=f"Invalid user payload: {e}")

    return TelegramWebAppUser(
        chat_id=chat_id,
        first_name=str(user_obj.get("first_name", "")),
        username=str(user_obj.get("username", "")),
    )


async def get_authenticated_user(
    x_telegram_init_data: str = Header(default="", alias="X-Telegram-Init-Data"),
) -> TelegramWebAppUser:
    return _validate_telegram_init_data(x_telegram_init_data)


def _get_live_bot_instance() -> Any:
    from . import webhook as webhook_module

    return getattr(webhook_module, "_global_bot_instance", None)


@router.get("/app", response_class=HTMLResponse, include_in_schema=False)
async def serve_mini_app() -> HTMLResponse:
    """Serves the Gemini Telegram Bot Studio & Settings Mini App HTML UI."""
    if not _WEBAPP_HTML_PATH.exists():
        raise HTTPException(status_code=404, detail="Mini App UI file not found.")
    return HTMLResponse(content=_WEBAPP_HTML_PATH.read_text(encoding="utf-8"))


@router.get("/api/webapp/bootstrap")
async def webapp_bootstrap(
    user: TelegramWebAppUser = Depends(get_authenticated_user),
) -> dict[str, Any]:
    """Returns the authenticated user's settings, preferences, and available Gemini models."""
    chat_id = user.chat_id
    user_settings = await get_user_settings_from_db(chat_id)
    if user_settings is None:
        user_settings = {
            "gemini_api_key": None,
            "selected_model": DEFAULT_MODEL_NAME,
            "message_count": 0,
        }

    prefs = get_chat_preferences(chat_id)
    models_raw = await fetch_available_models_for_user(user_settings) or []
    models_clean = []
    for m in models_raw:
        model_id = m["name"].replace("models/", "")
        meta = MODEL_DISPLAY_METADATA.get(model_id, {})
        models_clean.append(
            {
                "id": model_id,
                "name": m["name"],
                "emoji": meta.get("emoji", "🤖"),
                "tier": meta.get("tier", "Gemini / Gemma"),
                "description": m.get("description", ""),
                "supports_thinking": model_supports_thinking(model_id),
                "input_token_limit": m.get("input_token_limit"),
                "output_token_limit": m.get("output_token_limit"),
            }
        )

    custom_key = user_settings.get("gemini_api_key")
    masked_key = mask_api_key(custom_key)

    normalized_selected = normalize_or_fallback_model_name(
        user_settings.get("selected_model", DEFAULT_MODEL_NAME)
    ).replace("models/", "")

    return {
        "user": user.model_dump(),
        "selected_model": normalized_selected,
        "message_count": user_settings.get("message_count", 0),
        "default_key_message_limit": DEFAULT_KEY_MESSAGE_LIMIT,
        "has_custom_api_key": bool(custom_key),
        "api_key_masked": masked_key,
        "preferences": prefs,
        "models": models_clean,
        "media_models": {
            "image": IMAGE_GENERATION_MODEL,
            "music": MUSIC_GENERATION_MODEL,
            "voice": VOICE_MODEL,
        },
        "options": {
            "thinking_levels": list(VALID_THINKING_LEVELS),
            "tts_voices": list(AVAILABLE_TTS_VOICES),
            "aspect_ratios": list(AVAILABLE_ASPECT_RATIOS),
            "persona_presets": PERSONA_PRESETS,
        },
    }


@router.post("/api/webapp/settings")
async def webapp_update_settings(
    payload: UpdateSettingsRequest,
    user: TelegramWebAppUser = Depends(get_authenticated_user),
) -> dict[str, Any]:
    """Saves updated model, thinking, voice, persona, rich-mode, and optional API key settings."""
    chat_id = user.chat_id
    current_db = await get_user_settings_from_db(chat_id)
    if current_db is None:
        raise HTTPException(status_code=503, detail="Database unavailable.")

    new_model = current_db.get("selected_model", DEFAULT_MODEL_NAME)
    old_api_key = current_db.get("gemini_api_key")
    new_api_key = old_api_key
    new_msg_count = current_db.get("message_count", 0)
    db_changed = False
    key_changed = False

    if payload.selected_model is not None and payload.selected_model.strip():
        candidate = payload.selected_model.strip()
        if candidate != new_model:
            new_model = candidate
            db_changed = True

    if payload.gemini_api_key is not None:
        if payload.gemini_api_key == "__CLEAR__":
            new_api_key = None
            new_msg_count = 0
            db_changed = True
            key_changed = True
        elif payload.gemini_api_key.strip():
            candidate_key = payload.gemini_api_key.strip()
            is_valid, validation_error = await validate_gemini_api_key(candidate_key)
            if not is_valid:
                raise HTTPException(status_code=400, detail=validation_error)
            new_api_key = candidate_key
            new_msg_count = 0
            db_changed = True
            key_changed = True

    if db_changed:
        saved = await save_user_settings_to_db(
            chat_id,
            api_key=new_api_key,
            model_name=new_model,
            message_count=new_msg_count,
        )
        if not saved:
            raise HTTPException(
                status_code=500, detail="Failed to save settings to DB."
            )
        if key_changed:
            invalidate_cached_client(old_api_key)
        clear_adk_session(chat_id)

    updated_prefs = update_chat_preferences(
        chat_id,
        thinking_level=payload.thinking_level,
        tts_voice=payload.tts_voice,
        image_aspect_ratio=payload.image_aspect_ratio,
        custom_system_prompt=payload.custom_system_prompt,
        rich_messages_enabled=payload.rich_messages_enabled,
        send_images_as_file=payload.send_images_as_file,
    )

    masked_key = mask_api_key(new_api_key)

    return {
        "ok": True,
        "selected_model": new_model.replace("models/", ""),
        "has_custom_api_key": bool(new_api_key),
        "api_key_masked": masked_key,
        "preferences": updated_prefs,
    }


@router.post("/api/webapp/preview-voice")
async def webapp_preview_voice(
    payload: VoicePreviewRequest,
    user: TelegramWebAppUser = Depends(get_authenticated_user),
) -> dict[str, Any]:
    """Returns a cached or freshly generated Gemini 3.8 TTS audio preview for the chosen speaker voice."""
    voice_name = payload.voice_name.strip()
    if voice_name not in AVAILABLE_TTS_VOICES:
        raise HTTPException(
            status_code=400, detail=f"Unsupported voice '{voice_name}'."
        )

    cache_path = os.path.join(
        tempfile.gettempdir(), f"gemini_tel_bot_voice_preview_{voice_name}.wav"
    )
    if os.path.exists(cache_path) and os.path.getsize(cache_path) > 100:
        with open(cache_path, "rb") as f:
            cached_bytes = f.read()
        b64 = base64.b64encode(cached_bytes).decode("ascii")
        return {
            "ok": True,
            "voice_name": voice_name,
            "mime_type": "audio/wav",
            "audio_data_url": f"data:audio/wav;base64,{b64}",
            "cached": True,
        }

    chat_id = user.chat_id
    user_settings = await get_user_settings_from_db(chat_id)
    api_key = (
        user_settings.get("gemini_api_key") if user_settings else None
    ) or GOOGLE_API_KEY
    if not api_key:
        raise HTTPException(
            status_code=400,
            detail="No Gemini API key configured. Set one in Persona & Key.",
        )

    sample_text = f"Hi! I am {voice_name}. This is how my voice sounds on your Gemini Telegram bot."
    res = await generate_speech_impl(
        text_to_speak=sample_text,
        api_key_for_tool=api_key,
        voice_name=voice_name,
    )
    if res.get("status") != "success" or not res.get("file_path"):
        raise HTTPException(
            status_code=500, detail=res.get("message", "Voice preview failed.")
        )

    temp_file = str(res["file_path"])
    mime_type = str(res.get("mime_type", "audio/wav"))
    try:
        with open(temp_file, "rb") as f:
            audio_bytes = f.read()
        try:
            with open(cache_path, "wb") as cf:
                cf.write(audio_bytes)
        except Exception as cache_err:
            logger.debug(f"Could not cache voice preview for {voice_name}: {cache_err}")
        b64 = base64.b64encode(audio_bytes).decode("ascii")
        return {
            "ok": True,
            "voice_name": voice_name,
            "mime_type": mime_type,
            "audio_data_url": f"data:{mime_type};base64,{b64}",
            "cached": False,
        }
    finally:
        if os.path.exists(temp_file):
            try:
                os.remove(temp_file)
            except Exception:
                pass


@router.post("/api/webapp/generate-image")
async def webapp_generate_image(
    payload: StudioImageRequest,
    user: TelegramWebAppUser = Depends(get_authenticated_user),
) -> dict[str, Any]:
    """Generates or edits an image using Nano Banana 3 from the Mini App Studio."""
    chat_id = user.chat_id
    user_settings = await get_user_settings_from_db(chat_id)
    api_key = (
        user_settings.get("gemini_api_key") if user_settings else None
    ) or GOOGLE_API_KEY
    if not api_key:
        raise HTTPException(
            status_code=400,
            detail="No Gemini API key configured. Set one in Persona & Key.",
        )

    reference_tuple: tuple[bytes, str] | None = None
    if payload.reference_image_base64:
        b64_raw = payload.reference_image_base64.strip()
        ref_mime = (payload.reference_image_mime_type or "image/jpeg").strip().lower()
        if b64_raw.startswith("data:") and "," in b64_raw:
            header, b64_raw = b64_raw.split(",", 1)
            if ";" in header and header.startswith("data:"):
                ref_mime = header[5:].split(";", 1)[0].lower() or ref_mime
        if not ref_mime.startswith("image/"):
            raise HTTPException(
                status_code=400, detail="Reference file must be an image."
            )
        try:
            ref_bytes = base64.b64decode(b64_raw, validate=True)
        except Exception:
            raise HTTPException(
                status_code=400, detail="Invalid base64 reference image."
            )
        if len(ref_bytes) > 10 * 1024 * 1024:
            raise HTTPException(
                status_code=400, detail="Reference image exceeds 10 MB limit."
            )
        reference_tuple = (ref_bytes, ref_mime)

    ratio = (
        payload.aspect_ratio
        if payload.aspect_ratio in AVAILABLE_ASPECT_RATIOS
        else "1:1"
    )
    res = await generate_image_impl(
        prompt=payload.prompt,
        api_key_for_tool=api_key,
        chat_id=chat_id,
        use_uploaded_photo=bool(reference_tuple),
        aspect_ratio=ratio,
        reference_image=reference_tuple,
    )
    if res.get("status") != "success" or not res.get("file_path"):
        raise HTTPException(
            status_code=500, detail=res.get("message", "Image generation failed.")
        )

    file_path = str(res["file_path"])
    mime_type = str(res.get("mime_type", "image/jpeg"))
    ext = ".png" if "png" in mime_type else ".jpg"
    filename = f"gemini_studio_{int(time.time())}{ext}"
    try:
        with open(file_path, "rb") as f:
            raw_bytes = f.read()

        sent_to_chat = False
        if payload.send_to_chat:
            bot = _get_live_bot_instance()
            if bot is not None:
                mode_label = "Edited" if reference_tuple else "Studio"
                caption_text = f"🎨 {mode_label} ({ratio}): {payload.prompt[:200]}"
                try:
                    if payload.send_as_file:
                        await bot.send_document(
                            chat_id,
                            (filename, raw_bytes),
                            caption=caption_text,
                        )
                    else:
                        await bot.send_photo(
                            chat_id,
                            raw_bytes,
                            caption=caption_text,
                        )
                    sent_to_chat = True
                except Exception as send_err:
                    logger.warning(
                        f"Studio image send failed for {chat_id} (as_file={payload.send_as_file}): {send_err}"
                    )

        b64 = base64.b64encode(raw_bytes).decode("ascii")
        return {
            "ok": True,
            "mime_type": mime_type,
            "filename": filename,
            "image_data_url": f"data:{mime_type};base64,{b64}",
            "sent_to_chat": sent_to_chat,
            "sent_as_file": bool(sent_to_chat and payload.send_as_file),
        }
    finally:
        if os.path.exists(file_path):
            try:
                os.remove(file_path)
            except Exception:
                pass


@router.post("/api/webapp/generate-music")
async def webapp_generate_music(
    payload: StudioMusicRequest,
    user: TelegramWebAppUser = Depends(get_authenticated_user),
) -> dict[str, Any]:
    """Generates a music track using Lyria 4 from the Mini App Studio."""
    chat_id = user.chat_id
    user_settings = await get_user_settings_from_db(chat_id)
    api_key = (
        user_settings.get("gemini_api_key") if user_settings else None
    ) or GOOGLE_API_KEY
    if not api_key:
        raise HTTPException(
            status_code=400,
            detail="No Gemini API key configured. Set one in Persona & Key.",
        )

    res = await generate_music_impl(prompt=payload.prompt, api_key_for_tool=api_key)
    if res.get("status") != "success" or not res.get("file_path"):
        raise HTTPException(
            status_code=500, detail=res.get("message", "Music generation failed.")
        )

    file_path = str(res["file_path"])
    mime_type = str(res.get("mime_type", "audio/mpeg"))
    title = str(res.get("title", "Gemini Lyria Track"))
    description = str(res.get("description", ""))
    try:
        with open(file_path, "rb") as f:
            raw_bytes = f.read()

        sent_to_chat = False
        if payload.send_to_chat:
            bot = _get_live_bot_instance()
            if bot is not None:
                try:
                    await bot.send_audio(
                        chat_id,
                        raw_bytes,
                        title=title,
                        performer="Gemini Lyria 4",
                        caption=f"🎵 {title}",
                    )
                    sent_to_chat = True
                except Exception as send_err:
                    logger.warning(
                        f"Studio send_audio failed for {chat_id}: {send_err}"
                    )

        b64 = base64.b64encode(raw_bytes).decode("ascii")
        return {
            "ok": True,
            "title": title,
            "description": description,
            "mime_type": mime_type,
            "audio_data_url": f"data:{mime_type};base64,{b64}",
            "sent_to_chat": sent_to_chat,
        }
    finally:
        if os.path.exists(file_path):
            try:
                os.remove(file_path)
            except Exception:
                pass
