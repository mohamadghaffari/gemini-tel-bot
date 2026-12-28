import json
import logging
import os
from typing import Any, TypedDict

from .config import ENABLE_RICH_MESSAGES

logger = logging.getLogger(__name__)

VALID_THINKING_LEVELS: tuple[str, ...] = ("auto", "minimal", "low", "medium", "high")
AVAILABLE_TTS_VOICES: tuple[str, ...] = (
    "Kore",
    "Puck",
    "Charon",
    "Fenrir",
    "Aoede",
    "Zephyr",
)
AVAILABLE_ASPECT_RATIOS: tuple[str, ...] = ("1:1", "16:9", "9:16", "4:3", "3:4")

PERSONA_PRESETS: dict[str, dict[str, str]] = {
    "default": {
        "label": "Default Assistant",
        "prompt": "",
    },
    "coder": {
        "label": "Senior Software Engineer",
        "prompt": (
            "Respond like a pragmatic senior software engineer. Prefer clean, idiomatic, "
            "production-ready code with concise explanations and edge-case notes."
        ),
    },
    "concise": {
        "label": "Ultra Concise",
        "prompt": (
            "Be maximally concise and direct. Use short bullet points, avoid filler, "
            "and answer in as few words as possible without losing accuracy."
        ),
    },
    "tutor": {
        "label": "Patient Tutor",
        "prompt": (
            "Explain concepts step-by-step using intuitive analogies, concrete examples, "
            "and clear formatting suitable for learning."
        ),
    },
    "creative": {
        "label": "Creative Writer",
        "prompt": (
            "Write with vivid imagery, strong narrative flow, and engaging style while "
            "respecting the user's requested tone and length."
        ),
    },
    "translator": {
        "label": "Multilingual Translator",
        "prompt": (
            "Act as an expert translator and language coach. Provide natural, idiomatic "
            "translations with brief nuance notes when helpful."
        ),
    },
}


class ChatPreferences(TypedDict):
    thinking_level: str
    tts_voice: str
    image_aspect_ratio: str
    custom_system_prompt: str
    rich_messages_enabled: bool
    send_images_as_file: bool


_PREFS_FILE = os.getenv(
    "PREFERENCES_FILE",
    os.path.join(os.path.expanduser("~"), ".gemini_tel_bot_prefs.json"),
)

_prefs_cache: dict[int, ChatPreferences] = {}
_prefs_loaded: bool = False


def _default_prefs() -> ChatPreferences:
    return {
        "thinking_level": "auto",
        "tts_voice": "Kore",
        "image_aspect_ratio": "1:1",
        "custom_system_prompt": "",
        "rich_messages_enabled": ENABLE_RICH_MESSAGES,
        "send_images_as_file": False,
    }


def _load_prefs_from_disk() -> None:
    global _prefs_loaded
    if _prefs_loaded:
        return
    _prefs_loaded = True
    if not os.path.exists(_PREFS_FILE):
        return
    try:
        with open(_PREFS_FILE, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if isinstance(raw, dict):
            for k, v in raw.items():
                if not isinstance(v, dict):
                    continue
                try:
                    cid = int(k)
                except ValueError:
                    continue
                base = _default_prefs()
                if v.get("thinking_level") in VALID_THINKING_LEVELS:
                    base["thinking_level"] = str(v["thinking_level"])
                if v.get("tts_voice") in AVAILABLE_TTS_VOICES:
                    base["tts_voice"] = str(v["tts_voice"])
                if v.get("image_aspect_ratio") in AVAILABLE_ASPECT_RATIOS:
                    base["image_aspect_ratio"] = str(v["image_aspect_ratio"])
                if isinstance(v.get("custom_system_prompt"), str):
                    base["custom_system_prompt"] = v["custom_system_prompt"][:1500]
                if isinstance(v.get("rich_messages_enabled"), bool):
                    base["rich_messages_enabled"] = v["rich_messages_enabled"]
                if isinstance(v.get("send_images_as_file"), bool):
                    base["send_images_as_file"] = v["send_images_as_file"]
                _prefs_cache[cid] = base
        logger.info(
            f"Loaded preferences for {len(_prefs_cache)} chats from {_PREFS_FILE}."
        )
    except Exception as e:
        logger.warning(f"Could not load preferences from {_PREFS_FILE}: {e}")


def _save_prefs_to_disk() -> None:
    try:
        tmp_path = f"{_PREFS_FILE}.tmp"
        serialized: dict[str, Any] = {str(k): v for k, v in _prefs_cache.items()}
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(serialized, f, indent=2)
        os.replace(tmp_path, _PREFS_FILE)
    except Exception as e:
        logger.warning(f"Could not save preferences to {_PREFS_FILE}: {e}")


def get_chat_preferences(chat_id: int) -> ChatPreferences:
    """Returns a copy of the preferences for chat_id."""
    _load_prefs_from_disk()
    if chat_id not in _prefs_cache:
        _prefs_cache[chat_id] = _default_prefs()
    return dict(_prefs_cache[chat_id])  # type: ignore[return-value]


def update_chat_preferences(
    chat_id: int,
    *,
    thinking_level: str | None = None,
    tts_voice: str | None = None,
    image_aspect_ratio: str | None = None,
    custom_system_prompt: str | None = None,
    rich_messages_enabled: bool | None = None,
    send_images_as_file: bool | None = None,
) -> ChatPreferences:
    """Updates one or more preferences for chat_id and persists to disk."""
    _load_prefs_from_disk()
    prefs = _prefs_cache.setdefault(chat_id, _default_prefs())

    if thinking_level is not None:
        normalized = thinking_level.strip().lower()
        if normalized in VALID_THINKING_LEVELS:
            prefs["thinking_level"] = normalized
    if tts_voice is not None and tts_voice in AVAILABLE_TTS_VOICES:
        prefs["tts_voice"] = tts_voice
    if image_aspect_ratio is not None and image_aspect_ratio in AVAILABLE_ASPECT_RATIOS:
        prefs["image_aspect_ratio"] = image_aspect_ratio
    if custom_system_prompt is not None:
        prefs["custom_system_prompt"] = custom_system_prompt.strip()[:1500]
    if rich_messages_enabled is not None:
        prefs["rich_messages_enabled"] = bool(rich_messages_enabled)
    if send_images_as_file is not None:
        prefs["send_images_as_file"] = bool(send_images_as_file)

    _save_prefs_to_disk()
    return dict(prefs)  # type: ignore[return-value]
