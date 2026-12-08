"""Environment-backed configuration for the salon voice agent."""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(".env")

ROOT_DIR = Path(__file__).resolve().parent.parent
ASSETS_DIR = ROOT_DIR / "assets"
TENANTS_DIR = ROOT_DIR / "tenants"


def env_bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def call_mode() -> str:
    """Return the validated global call mode (``ai`` or ``bridge``)."""
    return CALL_MODE if CALL_MODE in CALL_MODES else "ai"


# --- models / providers -------------------------------------------------------
DEEPGRAM_MODEL = os.getenv("DEEPGRAM_MODEL", "nova-3")
DEEPGRAM_LANGUAGE = os.getenv("DEEPGRAM_LANGUAGE", "multi")

GEMINI_LLM_MODEL = os.getenv("GEMINI_LLM_MODEL", "gemini-3.8-flash")
GEMINI_THINKING_LEVEL = os.getenv("GEMINI_THINKING_LEVEL", "low")

GEMINI_TTS_MODEL = os.getenv("GEMINI_TTS_MODEL", "gemini-3.8-flash-lite-tts")
GEMINI_TTS_VOICE = os.getenv("GEMINI_TTS_VOICE", "Umbriel")
GEMINI_TTS_INSTRUCTIONS = os.getenv(
    "GEMINI_TTS_INSTRUCTIONS",
    "Speak naturally and conversationally in the language of the text. When speaking "
    "English words or phrases in Hinglish, use a warm, natural Indian English accent "
    "and cadence, like an urban Indian person on a phone call. Never translate or switch languages.",
)

# --- agent / telephony --------------------------------------------------------
AGENT_NAME = os.getenv("AGENT_NAME") or os.getenv("LIVEKIT_AGENT_NAME", "")
WHATSAPP_ROOM_PREFIX = "wa-call-"

# --- call handling ------------------------------------------------------------
# "ai"      = the assistant answers and talks to the caller (original behaviour).
# "bridge"  = no AI conversation: announce recording, dial the salon owner into
#             the same room, and let the recorder capture both legs.
CALL_MODES = ("ai", "bridge")
CALL_MODE = (os.getenv("CALL_MODE", "ai").strip().lower() or "ai")

BRIDGE_PARTICIPANT_PREFIX = os.getenv("BRIDGE_PARTICIPANT_PREFIX", "owner-")
BRIDGE_ANNOUNCEMENT_ENABLED = env_bool("BRIDGE_ANNOUNCEMENT_ENABLED", True)
BRIDGE_ANNOUNCEMENT_TEXT = os.getenv(
    "BRIDGE_ANNOUNCEMENT_TEXT",
    "Hello! यह call quality और training के लिए record की जा रही है. "
    "Please hold while we connect your call.",
)
BRIDGE_ANNOUNCEMENT_AUDIO = Path(
    os.getenv(
        "BRIDGE_ANNOUNCEMENT_AUDIO",
        str(ASSETS_DIR / "bridge-announcement.wav"),
    )
).expanduser()
BRIDGE_RING_TIMEOUT_SECONDS = env_float("BRIDGE_RING_TIMEOUT_SECONDS", 35.0)
BRIDGE_MAX_CALL_SECONDS = env_float("BRIDGE_MAX_CALL_SECONDS", 0.0)
BRIDGE_PLAY_DIALTONE = env_bool("BRIDGE_PLAY_DIALTONE", True)
BRIDGE_RECORDER_START_TIMEOUT_SECONDS = env_float(
    "BRIDGE_RECORDER_START_TIMEOUT_SECONDS", 3.0
)

# --- outbound SIP trunk (dialing the salon owner) -----------------------------
# Set SIP_OUTBOUND_TRUNK_ID to skip the name lookup at call time.
SIP_OUTBOUND_TRUNK_ID = os.getenv("SIP_OUTBOUND_TRUNK_ID", "").strip()
SIP_OUTBOUND_TRUNK_NAME = os.getenv("SIP_OUTBOUND_TRUNK_NAME", "").strip()
# Optional From/caller ID for the owner leg. Empty = use the trunk's number.
SIP_OUTBOUND_FROM_NUMBER = os.getenv("SIP_OUTBOUND_FROM_NUMBER", "").strip()

# --- tenant routing -----------------------------------------------------------
TENANTS_FILE = Path(
    os.getenv("TENANTS_FILE", str(TENANTS_DIR / "tenants.json"))
).expanduser()
# Used only when a call arrives without dispatch/room metadata (for example the
# legacy single-tenant trunk). Unknown tenants should normally fail closed.
DEFAULT_TENANT_ID = os.getenv("DEFAULT_TENANT_ID", "").strip()

# --- greeting -----------------------------------------------------------------
GREETING_TEXT = os.getenv(
    "GREETING_TEXT", "Hi! बताइए, how can I help you?"
)
GREETING_AUDIO_PATH = Path(
    os.getenv("GREETING_AUDIO_PATH", str(ASSETS_DIR / "greeting.wav"))
).expanduser()
GREETING_DELAY_SECONDS = env_float("GREETING_DELAY_SECONDS", 1.5)

# --- recording ----------------------------------------------------------------
RECORDING_ENABLED = env_bool("RECORDING_ENABLED", True)
