"""Smoke-test every provider used by the agent.

Usage:
    python check_setup.py

Checks LiveKit credentials, Deepgram, Gemini LLM and Gemini TTS (Vertex AI/ADC or
Gemini API key) without joining a room or using a microphone. WhatsApp calling
is configured by WAVoice; use ``uvx wavoice livekit doctor`` for it.
"""

from __future__ import annotations

import asyncio
import os

import httpx
from dotenv import load_dotenv

load_dotenv(".env")

OK = "  OK  "
FAIL = " FAIL "


def _mask(value: str | None) -> str:
    if not value:
        return "<empty>"
    return f"{value[:6]}...{value[-4:]}" if len(value) > 12 else "***"


async def check_livekit() -> bool:
    from livekit.api import ListRoomsRequest, LiveKitAPI

    url = os.getenv("LIVEKIT_URL")
    key = os.getenv("LIVEKIT_API_KEY")
    secret = os.getenv("LIVEKIT_API_SECRET")
    if not (url and key and secret):
        print(
            f"[{FAIL}] LiveKit: missing LIVEKIT_URL / LIVEKIT_API_KEY / LIVEKIT_API_SECRET"
        )
        return False

    api = LiveKitAPI(url=url, api_key=key, api_secret=secret)
    try:
        rooms = await api.room.list_rooms(ListRoomsRequest())
        print(f"[{OK}] LiveKit: connected to {url} ({len(rooms.rooms)} active rooms)")
        return True
    except Exception as exc:  # noqa: BLE001
        print(f"[{FAIL}] LiveKit: {type(exc).__name__}: {exc}")
        return False
    finally:
        await api.aclose()


async def check_deepgram() -> bool:
    key = os.getenv("DEEPGRAM_API_KEY")
    if not key:
        print(f"[{FAIL}] Deepgram: missing DEEPGRAM_API_KEY")
        return False
    async with httpx.AsyncClient(timeout=15) as http:
        res = await http.get(
            "https://api.deepgram.com/v1/projects",
            headers={"Authorization": f"Token {key}"},
        )
    if res.status_code == 200:
        print(f"[{OK}] Deepgram: key {_mask(key)} valid")
        return True
    print(f"[{FAIL}] Deepgram: HTTP {res.status_code} {res.text[:200]}")
    return False


async def check_gemini_llm() -> bool:
    from google import genai
    from salon_agent import config

    try:
        use_vertex = config.env_bool("GOOGLE_GENAI_USE_VERTEXAI", True)
        kwargs = {"vertexai": True} if use_vertex else {}
        if use_vertex:
            project = os.getenv("GOOGLE_CLOUD_PROJECT")
            if project:
                kwargs["project"] = project
            kwargs["location"] = os.getenv("GOOGLE_CLOUD_LOCATION", "us-central1")
        client = genai.Client(**kwargs)
        try:
            response = await client.aio.models.generate_content(
                model=config.GEMINI_LLM_MODEL,
                contents="Reply with the single word: ready",
            )
            print(f"[{OK}] Gemini LLM: {config.GEMINI_LLM_MODEL} replied {response.text!r}")
            return bool(response.text)
        finally:
            await client.aio.aclose()
    except Exception as exc:  # noqa: BLE001
        print(f"[{FAIL}] Gemini LLM: {type(exc).__name__}: {exc}")
        if "credentials" in str(exc).lower() or "reauth" in str(exc).lower():
            print("       Check Vertex AI ADC / service-account permissions")
        return False

async def check_gemini_tts() -> bool:
    from agent import GEMINI_TTS_MODEL, GEMINI_TTS_VOICE, build_tts

    try:
        engine = build_tts()
        stream = engine.synthesize("Hello from your voice agent.")
        frames = 0
        async for _ in stream:
            frames += 1
        print(
            f"[{OK}] Gemini TTS: {GEMINI_TTS_MODEL} / {GEMINI_TTS_VOICE} "
            f"({engine.provider}), {frames} audio frames"
        )
        return True
    except Exception as exc:  # noqa: BLE001
        print(f"[{FAIL}] Gemini TTS: {type(exc).__name__}: {exc}")
        if "credentials" in str(exc).lower() or "reauth" in str(exc).lower():
            print("       Run: gcloud auth application-default login")
        return False


async def main() -> None:
    print("Provider checks\n--------------")
    results = await asyncio.gather(
        check_livekit(),
        check_deepgram(),
        check_gemini_llm(),
        check_gemini_tts(),
    )
    print("--------------")
    print(f"{sum(results)}/{len(results)} checks passed")


if __name__ == "__main__":
    asyncio.run(main())
