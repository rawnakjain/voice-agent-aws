"""Model/provider factories shared by the agent and utility scripts."""

from __future__ import annotations

import logging
import os

from livekit.plugins import deepgram, google, silero

from . import config
from .tenants import TenantConfig

logger = logging.getLogger("salon-agent.providers")


def _is_gemini_38_tts(model: str) -> bool:
    return model.startswith("gemini-3.8")


class _Gemini38TTS(google.beta.GeminiTTS):
    """Gemini TTS with the request shape the 3.8 models require.

    LiveKit 1.8's Google plugin sends per-part ``speech_metadata.style`` inside
    ``extra_body["contents"]`` without a ``role``. Gemini 3.8 rejects that with
    ``400 Please use a valid role: user, model`` (2.5/3.1 ignore the style field,
    so they never hit this path). Add the role at the client boundary rather
    than forking the plugin -- see the TTS migration guide:
    https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/text-to-speech/migration-guide
    """

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        models = self._client.aio.models
        generate_content_stream = models.generate_content_stream

        async def with_role(*args, **call_kwargs):
            request_config = call_kwargs.get("config")
            extra_body = getattr(
                getattr(request_config, "http_options", None), "extra_body", None
            )
            for content in (extra_body or {}).get("contents", []):
                content.setdefault("role", "user")
            return await generate_content_stream(*args, **call_kwargs)

        models.generate_content_stream = with_role


def build_tts(tenant: TenantConfig | None = None) -> google.beta.GeminiTTS:
    """Create the Gemini TTS instance (Vertex AI/ADC by default)."""
    voice = (tenant.voice if tenant else None) or config.GEMINI_TTS_VOICE
    instructions = (
        (tenant.tts_instructions if tenant else None)
        or config.GEMINI_TTS_INSTRUCTIONS
    )
    kwargs: dict = {
        "model": config.GEMINI_TTS_MODEL,
        "voice_name": voice,
        "instructions": instructions,
    }

    if config.env_bool("GOOGLE_GENAI_USE_VERTEXAI", True):
        kwargs["vertexai"] = True
        location = os.getenv("GOOGLE_CLOUD_LOCATION", "us-central1")
        if _is_gemini_38_tts(config.GEMINI_TTS_MODEL) and location != "global":
            # 3.8 TTS is only served from the global endpoint. Override instead
            # of failing with a confusing "model not found" in a region.
            logger.warning(
                "Gemini 3.8 TTS is global-only; overriding GOOGLE_CLOUD_LOCATION "
                "%s -> global",
                location,
            )
            location = "global"
        kwargs["location"] = location
        project = os.getenv("GOOGLE_CLOUD_PROJECT")
        if project:
            kwargs["project"] = project
        # When project is omitted the plugin resolves it from gcloud ADC.
        logger.info(
            "Gemini TTS via Vertex AI (project=%s, location=%s, model=%s)",
            project or "<from ADC>",
            kwargs["location"],
            config.GEMINI_TTS_MODEL,
        )
    else:
        if _is_gemini_38_tts(config.GEMINI_TTS_MODEL):
            raise ValueError(
                "Gemini 3.8 TTS requires Vertex AI; set "
                "GOOGLE_GENAI_USE_VERTEXAI=true (the Developer API does not "
                "serve these models)"
            )
        # Falls back to GOOGLE_API_KEY from the environment.
        logger.info(
            "Gemini TTS via Gemini Developer API (model=%s)", config.GEMINI_TTS_MODEL
        )

    if _is_gemini_38_tts(config.GEMINI_TTS_MODEL):
        return _Gemini38TTS(**kwargs)
    return google.beta.GeminiTTS(**kwargs)


def build_stt() -> deepgram.STT:
    return deepgram.STT(
        model=config.DEEPGRAM_MODEL,
        language=config.DEEPGRAM_LANGUAGE,
        # Deepgram recommends 100 ms endpointing for code-switching.
        endpointing_ms=100,
        smart_format=True,
        punctuate=True,
    )


def build_llm() -> google.LLM:
    """Create the Gemini chat model using Vertex AI/ADC by default."""
    kwargs: dict = {
        "model": config.GEMINI_LLM_MODEL,
        "thinking_config": {"thinking_level": config.GEMINI_THINKING_LEVEL},
    }

    if config.env_bool("GOOGLE_GENAI_USE_VERTEXAI", True):
        kwargs["vertexai"] = True
        kwargs["location"] = os.getenv("GOOGLE_CLOUD_LOCATION", "us-central1")
        project = os.getenv("GOOGLE_CLOUD_PROJECT")
        if project:
            kwargs["project"] = project
        logger.info(
            "Gemini LLM via Vertex AI (project=%s, location=%s, model=%s)",
            project or "<from ADC>",
            kwargs["location"],
            config.GEMINI_LLM_MODEL,
        )
    else:
        logger.info("Gemini LLM via Gemini Developer API (model=%s)", config.GEMINI_LLM_MODEL)

    return google.LLM(**kwargs)


def build_vad() -> silero.VAD:
    return silero.VAD.load(min_silence_duration=0.35)
