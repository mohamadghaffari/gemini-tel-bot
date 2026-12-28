import logging
from typing import Any

from google.adk.agents import Agent
from google.adk.models.google_llm import Gemini
from google.adk.planners import BuiltInPlanner
from google.adk.tools import google_search
from google.adk.tools.agent_tool import AgentTool
from google.genai import types as genai_types

from ..config import DEFAULT_MODEL_NAME, ENABLE_WEB_SEARCH, GOOGLE_API_KEY
from ..gemini_utils import model_supports_thinking
from ..preferences import (
    VALID_THINKING_LEVELS,
    get_chat_preferences,
    update_chat_preferences,
)
from .prompt import TELEGRAM_BOT_SYSTEM_INSTRUCTION
from .tools import (
    generate_image_impl,
    generate_music_impl,
    generate_speech_impl,
    get_chat_history_impl,
    get_current_time,
    get_weather,
)

logger = logging.getLogger(__name__)

_THINKING_LEVEL_MAP: dict[str, genai_types.ThinkingLevel] = {
    "minimal": genai_types.ThinkingLevel.MINIMAL,
    "low": genai_types.ThinkingLevel.LOW,
    "medium": genai_types.ThinkingLevel.MEDIUM,
    "high": genai_types.ThinkingLevel.HIGH,
}


def get_chat_thinking_level(chat_id: int) -> str:
    """Returns the configured thinking level for a chat ('auto', 'minimal', 'low', 'medium', 'high')."""
    return get_chat_preferences(chat_id)["thinking_level"]


def set_chat_thinking_level(chat_id: int, level: str) -> str:
    """Sets the thinking level for a chat and returns the normalized value."""
    prefs = update_chat_preferences(chat_id, thinking_level=level)
    logger.info(
        f"Set thinking level for chat_id {chat_id} to '{prefs['thinking_level']}'."
    )
    return prefs["thinking_level"]


def _compose_system_instruction(custom_prompt: str) -> str:
    if not custom_prompt.strip():
        return TELEGRAM_BOT_SYSTEM_INSTRUCTION
    return (
        f"{TELEGRAM_BOT_SYSTEM_INSTRUCTION}\n\n"
        f"Additional user persona / style preferences (follow these unless they conflict with safety or tool usage rules):\n"
        f"{custom_prompt.strip()}"
    )


class TelegramBotAgent:

    def __init__(
        self,
        chat_id: int,
        model_name: str = DEFAULT_MODEL_NAME,
        api_key: str | None = None,
        thinking_level: str = "auto",
        thread_id: int | None = None,
        custom_system_prompt: str = "",
    ):
        self.chat_id = chat_id
        self.thread_id = thread_id
        self.custom_system_prompt = custom_system_prompt.strip()
        self.raw_model_name = model_name
        self.current_model_name = model_name.replace("models/", "")
        self.thinking_level = (
            thinking_level if thinking_level in VALID_THINKING_LEVELS else "auto"
        )
        self.effective_google_api_key = (
            api_key if api_key is not None else GOOGLE_API_KEY
        )

        api_key_source_log = "unknown"
        if self.effective_google_api_key:
            if api_key is not None and GOOGLE_API_KEY and api_key != GOOGLE_API_KEY:
                api_key_source_log = "user-provided"
            elif api_key is None and GOOGLE_API_KEY:
                api_key_source_log = "bot-default"
            elif api_key is not None and not GOOGLE_API_KEY:
                api_key_source_log = "user-provided (no bot-default to compare)"
            elif api_key is not None and api_key == GOOGLE_API_KEY:
                api_key_source_log = "user-provided (matches bot-default)"
            else:
                api_key_source_log = "None (user key None, bot default None)"
        else:
            api_key_source_log = "None (resolved to no key)"

        logger.info(
            f"Initializing TelegramBotAgent instance for chat_id: {self.chat_id} with model_name: {self.current_model_name} "
            f"(raw: {self.raw_model_name}, thinking: {self.thinking_level}). "
            f"API key source for ADK Agent's LLM: {api_key_source_log}."
        )

        self.gemini_llm_for_adk = self._build_gemini_llm(
            self.current_model_name, self.effective_google_api_key
        )
        self._tools = self._create_tool_list()
        planner = self._build_planner(self.current_model_name, self.thinking_level)

        self.root_agent = Agent(
            name=f"TelegramBotAgent_Chat{self.chat_id}",
            description="A conversational AI assistant for Telegram chats that can search the web, get time/weather, recall chat history, generate speech, compose music, and create or edit images.",
            model=self.gemini_llm_for_adk,
            tools=self._tools,
            planner=planner,
            instruction=_compose_system_instruction(self.custom_system_prompt),
        )
        logger.info(
            f"Instance ADK Root Agent '{self.root_agent.name}' initialized with Gemini LLM instance "
            f"(model: {self.gemini_llm_for_adk.model if hasattr(self.gemini_llm_for_adk, 'model') else 'N/A'}, "
            f"thinking: {self.thinking_level}) and {len(self.root_agent.tools)} tools."
        )

    def _build_gemini_llm(self, model_name: str, api_key: str | None) -> Gemini:
        if not api_key:
            logger.warning(
                f"No API key explicitly available for TelegramBotAgent instance (chat {self.chat_id}). "
                "Gemini LLM will use its default client initialization."
            )
            return Gemini(model=model_name)
        logger.info(
            f"TelegramBotAgent instance for chat {self.chat_id} will use Gemini LLM ({model_name}) "
            f"configured with API key ending ...{api_key[-4:] if len(api_key) > 3 else 'N/A'}."
        )
        return Gemini(model=model_name, client_kwargs={"api_key": api_key})

    def _build_planner(
        self, model_name: str, thinking_level: str
    ) -> BuiltInPlanner | None:
        if thinking_level == "auto" or not model_supports_thinking(model_name):
            return None
        level_enum = _THINKING_LEVEL_MAP.get(thinking_level)
        if level_enum is None:
            return None
        return BuiltInPlanner(
            thinking_config=genai_types.ThinkingConfig(
                thinking_level=level_enum,
                include_thoughts=True,
            )
        )

    def _create_web_search_agent(self) -> Agent:
        """Creates a dedicated ADK sub-agent equipped with Google Search grounding."""
        search_model_name = (
            self.current_model_name
            if self.current_model_name.lower().startswith("gemini-")
            else DEFAULT_MODEL_NAME.replace("models/", "")
        )
        search_llm = (
            self.gemini_llm_for_adk
            if search_model_name == self.current_model_name
            else self._build_gemini_llm(
                search_model_name, self.effective_google_api_key
            )
        )
        return Agent(
            name="web_search",
            model=search_llm,
            description=(
                "Searches the live web via Google Search for up-to-date facts, news, "
                "current versions, prices, events, and authoritative references."
            ),
            instruction=(
                "Use Google Search to answer the user's request accurately with up-to-date information. "
                "Be concise and include key dates, numbers, or source names/URLs when helpful."
            ),
            tools=[google_search],
        )

    # --- Wrapper Methods for Tools ---
    async def get_chat_history(self) -> str:
        """Retrieves recent chat history for the current conversation thread."""
        return await get_chat_history_impl(
            chat_id=self.chat_id, thread_id=self.thread_id
        )

    async def generate_speech(self, text_to_speak: str) -> dict[str, Any]:
        """Generates speech from text using Google's Text-to-Speech API.

        Args:
            text_to_speak (str): ONLY the exact words to be spoken aloud. Do NOT include stage directions or prefixes like 'Say cheerfully:' or 'Read aloud:'.
        """
        if self.effective_google_api_key is None:
            logger.error(
                f"Cannot generate speech for chat {self.chat_id}: effective_google_api_key is None."
            )
            return {
                "status": "error",
                "message": "API key not available for speech generation.",
            }
        prefs = get_chat_preferences(self.chat_id)
        return await generate_speech_impl(
            text_to_speak=text_to_speak,
            api_key_for_tool=self.effective_google_api_key,
            voice_name=prefs["tts_voice"],
        )

    async def generate_image(
        self, prompt: str, use_uploaded_photo: bool = False
    ) -> dict[str, Any]:
        """Generates a new image or edits/transforms the user's uploaded photo using Google's Gemini Image API.

        Args:
            prompt (str): Detailed description of the image to generate, or the editing/transformation instructions to apply to the user's uploaded photo.
            use_uploaded_photo (bool): Set to True when the user asks to edit, modify, change the background/scene of, or create a new photo based on the photo they uploaded in this chat. Set to False when generating a brand new image from text alone.
        """
        if self.effective_google_api_key is None:
            logger.error(
                f"Cannot generate image for chat {self.chat_id}: effective_google_api_key is None."
            )
            return {
                "status": "error",
                "message": "API key not available for image generation.",
            }
        prefs = get_chat_preferences(self.chat_id)
        return await generate_image_impl(
            prompt=prompt,
            api_key_for_tool=self.effective_google_api_key,
            chat_id=self.chat_id,
            use_uploaded_photo=use_uploaded_photo,
            thread_id=self.thread_id,
            aspect_ratio=prefs["image_aspect_ratio"],
        )

    async def generate_music(self, prompt: str) -> dict[str, Any]:
        """Composes and generates a music track or audio clip from a text prompt using Google's Lyria model.

        Args:
            prompt (str): Description of the music genre, mood, instruments, tempo, or style to compose.
        """
        if self.effective_google_api_key is None:
            logger.error(
                f"Cannot generate music for chat {self.chat_id}: effective_google_api_key is None."
            )
            return {
                "status": "error",
                "message": "API key not available for music generation.",
            }
        return await generate_music_impl(
            prompt=prompt, api_key_for_tool=self.effective_google_api_key
        )

    def _create_tool_list(self) -> list[Any]:
        """Helper to create the list of tools, using wrapper methods and ADK AgentTools."""
        tools_list: list[Any] = [
            get_current_time,
            self.get_chat_history,
            get_weather,
            self.generate_speech,
            self.generate_image,
            self.generate_music,
        ]
        if ENABLE_WEB_SEARCH:
            tools_list.append(AgentTool(agent=self._create_web_search_agent()))
        return tools_list

    def update_model(
        self,
        new_model_name: str,
        new_api_key: str | None,
        new_thinking_level: str | None = None,
    ) -> bool:
        try:
            processed_new_model_name = new_model_name.replace("models/", "")
            new_effective_api_key = (
                new_api_key if new_api_key is not None else GOOGLE_API_KEY
            )
            resolved_thinking = (
                new_thinking_level
                if new_thinking_level in VALID_THINKING_LEVELS
                else self.thinking_level
            )

            logger.info(
                f"Attempting to update agent instance {self.root_agent.name}: "
                f"new model_name='{processed_new_model_name}' (raw: {new_model_name}, thinking: {resolved_thinking}), "
                f"new API key source='{'user-provided' if new_api_key else ('bot-default' if GOOGLE_API_KEY else 'None')}'."
            )

            new_gemini_llm_instance_for_adk = self._build_gemini_llm(
                processed_new_model_name, new_effective_api_key
            )

            self.current_model_name = processed_new_model_name
            self.raw_model_name = new_model_name
            self.effective_google_api_key = new_effective_api_key
            self.thinking_level = resolved_thinking
            self.gemini_llm_for_adk = new_gemini_llm_instance_for_adk

            self._tools = self._create_tool_list()
            planner = self._build_planner(self.current_model_name, self.thinking_level)

            self.root_agent = Agent(
                name=self.root_agent.name,
                description=self.root_agent.description,
                model=self.gemini_llm_for_adk,
                tools=self._tools,
                planner=planner,
                instruction=_compose_system_instruction(self.custom_system_prompt),
            )

            logger.info(
                f"Successfully updated agent instance {self.root_agent.name} to model '{self.current_model_name}' "
                f"(thinking: {self.thinking_level})."
            )
            return True
        except Exception as e:
            logger.error(
                f"Failed to update model for agent instance {self.root_agent.name} to {new_model_name}: {e}",
                exc_info=True,
            )
            return False


_agent_instances_cache: dict[
    tuple[int, int, str, str | None, str, str], TelegramBotAgent
] = {}


def get_or_create_agent(
    chat_id: int,
    model_name: str,
    api_key: str | None,
    thinking_level: str | None = None,
    thread_id: int | None = None,
) -> TelegramBotAgent | None:
    """
    Retrieves an existing TelegramBotAgent instance or creates a new one.
    """
    global _agent_instances_cache

    prefs = get_chat_preferences(chat_id)
    normalized_model_name = model_name.replace("models/", "")
    effective_thinking = (
        thinking_level
        if thinking_level in VALID_THINKING_LEVELS
        else prefs["thinking_level"]
    )
    custom_prompt = prefs["custom_system_prompt"]
    agent_cache_key = (
        chat_id,
        thread_id or 0,
        normalized_model_name,
        api_key,
        effective_thinking,
        custom_prompt,
    )

    if agent_cache_key in _agent_instances_cache:
        agent_instance = _agent_instances_cache[agent_cache_key]
        new_request_effective_api_key = (
            api_key if api_key is not None else GOOGLE_API_KEY
        )
        if (
            agent_instance.current_model_name != normalized_model_name
            or agent_instance.effective_google_api_key != new_request_effective_api_key
            or agent_instance.thinking_level != effective_thinking
        ):
            logger.warning(
                f"Cached TelegramBotAgent instance mismatch for key {agent_cache_key}. Updating instance."
            )
            if not agent_instance.update_model(
                model_name, api_key, new_thinking_level=effective_thinking
            ):
                logger.error(
                    f"Failed to update mismatched cached TelegramBotAgent instance {agent_instance.root_agent.name}. Removing from cache and re-creating."
                )
                _agent_instances_cache.pop(agent_cache_key, None)
            else:
                return agent_instance
        else:
            logger.debug(
                f"Reusing cached TelegramBotAgent instance for key: {agent_cache_key}"
            )
            return agent_instance

    try:
        logger.info(
            f"Creating new TelegramBotAgent instance for cache key: {agent_cache_key}"
        )
        agent_instance = TelegramBotAgent(
            chat_id=chat_id,
            model_name=model_name,
            api_key=api_key,
            thinking_level=effective_thinking,
            thread_id=thread_id,
            custom_system_prompt=custom_prompt,
        )
        _agent_instances_cache[agent_cache_key] = agent_instance
        return agent_instance
    except Exception as e:
        logger.error(
            f"Failed to create TelegramBotAgent instance for chat_id {chat_id}, model {model_name}: {e}",
            exc_info=True,
        )
        return None
