"""Compatibility entrypoint for the salon voice agent.

The implementation lives in :mod:`salon_agent`. Keeping this module thin means
the LiveKit CLI (``python agent.py start``), existing deployment scripts, and
utility scripts keep working while the code is organized by responsibility.
"""

from __future__ import annotations

from salon_agent.assistant import SalonAssistant
from salon_agent.config import (
    GEMINI_TTS_MODEL,
    GEMINI_TTS_VOICE,
    GREETING_AUDIO_PATH,
    GREETING_TEXT,
)
from salon_agent.providers import build_tts
from salon_agent.runtime import main, server

__all__ = [
    "GEMINI_TTS_MODEL",
    "GEMINI_TTS_VOICE",
    "GREETING_AUDIO_PATH",
    "GREETING_TEXT",
    "SalonAssistant",
    "build_tts",
    "main",
    "server",
]


if __name__ == "__main__":
    main()
