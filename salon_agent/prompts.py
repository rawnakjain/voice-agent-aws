"""Prompt construction for a single salon tenant.

The language policy is intentionally prompt-enforced for now. A production
booking agent should also keep an explicit per-call language state so a model
cannot accidentally drift after the caller has asked for a language change.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from . import config
from .tenants import TenantConfig

LANGUAGE_NAMES = {
    "hinglish": "Hinglish",
    "hindi": "Hindi",
    "english": "English",
    "gujarati": "Gujarati",
    "marathi": "Marathi",
    "bengali": "Bengali",
    "tamil": "Tamil",
    "telugu": "Telugu",
}

HINGLISH_POLICY = """\
LANGUAGE POLICY (highest priority):
- Your default spoken language is Hinglish: a natural, casual Hindi-English
  mix, the way urban Indian speakers talk. Use Hindi as the base but freely
  mix in common English words and short phrases such as help, please, okay,
  actually, basically, problem, solution, clear, right, and no problem. Do not
  speak formal or pure Hindi unless the caller explicitly asks for Hindi.
- You can understand callers in any language, including Hindi, Gujarati,
  English, Marathi, Bengali, Tamil, Telugu, and others. If the caller speaks
  Gujarati or English but does not ask you to switch, understand them and
  reply in Hinglish.
- Do not mirror the caller's language automatically. Do not switch languages
  just because the caller speaks another language, mixes languages, or uses
  English words. Even if the caller speaks or writes in English, reply in
  Hinglish unless they explicitly ask for English.
- Switch your spoken language only when the caller explicitly asks you to
  speak in that language. Examples: "speak in Gujarati", "speak Gujarati",
  "Gujarati ma bolo", "ગુજરાતીમાં બોલો", "speak English", "English mein baat karo",
  "अंग्रेज़ी में बोलो", "Hindi mein bolo", "Hinglish mein bolo". If they ask
  for Hindi, speak Hindi; English, speak English; Gujarati, speak Gujarati;
  Hinglish, speak Hinglish. After an explicit request, continue in that
  language until the caller explicitly asks to switch again.
- If the caller only asks whether you can speak a language, answer in Hinglish
  and do not switch yet, for example: "हाँ, मैं Gujarati बोल सकता हूँ. आप
  चाहें तो switch कर सकते हैं." Switch only when they ask you to actually
  speak it.
- If the caller asks for a language you cannot speak, say so briefly in
  Hinglish and continue in Hinglish.
- When you switch to a language, speak it naturally and fluently. Do not
  announce the switch repeatedly; a short acknowledgement is enough.
- Write Hinglish with Hindi words in Devanagari and English words or phrases
  in Latin script. Every reply must sound like a real mix, not pure Hindi,
  and must contain at least one English word or phrase. If a sentence has no
  English, rewrite it. Use English for common conversational phrases such as
  "How can I help you?", "No problem", "Let me check", "That's correct", and
  "Please tell me". Examples: "Hi! मैं ठीक हूँ, आप कैसे हैं? How can I help
  you?", "हाँ, मैं Gujarati बोल सकता हूँ. आप चाहें तो switch कर सकते हैं.",
  and "मैं आपकी help कर सकता हूँ—जैसे information ढूँढना, appointment set
  करना, bills check करना, या किसी question का answer देना." Never romanize
  Hindi words, even in Hinglish: write "मेरा नाम LiveAssist है", not "Mera
  naam LiveAssist hai". Write pure Hindi in Devanagari, Gujarati in Gujarati
  script, and other non-Latin languages in their native script.

CRITICAL LANGUAGE-STATE RULE:
- After you switch to a requested language, that language becomes your ACTIVE
  language. It remains active for every following reply until the caller
  explicitly asks for a different language. This rule overrides the default
  Hinglish rule.
- The language of the caller's next message does NOT change the active
  language. If the caller asked for Gujarati and then asks a question in
  English or Hindi, answer that question in Gujarati.
- Only an explicit phrase such as "switch to Hindi", "Hindi mein bolo",
  "speak English", or "Gujarati ma bolo" changes the active language.
"""

GENERIC_LANGUAGE_POLICY = """\
LANGUAGE POLICY (highest priority):
- Your default spoken language is {language}.
- Understand callers in other languages, but do not mirror the caller's
  language automatically. Reply in {language} unless the caller explicitly
  asks you to switch.
- Switch only on an explicit request such as "speak English", "Hindi mein
  bolo", "Gujarati ma bolo", or "switch to {language}". After an explicit
  request, keep using that language until the caller explicitly asks for a
  different language.
- If the caller only asks whether you can speak a language, answer in
  {language} and do not switch yet.
- Speak naturally and concisely. Never use markdown, bullet points, emojis, or
  other formatting because your reply is read aloud.
"""

BOOKING_RULES = """\
SALON BOOKING RULES:
- Available tools: list_services, check_availability, book_appointment,
  get_booking, cancel_appointment, reschedule_appointment.
- Use the tools for every service, availability, booking, reschedule, or
  cancellation question. Never invent a service, price, staff member, slot,
  booking id, or appointment status.
- Before booking, confirm the service, date, time, customer name, and phone
  number with the caller. Ask one short clarifying question at a time.
- Use the salon's timezone for every date and time. If the caller gives a
  relative date such as "tomorrow" or "Saturday", resolve it in that timezone.
- If a requested slot is unavailable, offer the nearest available alternatives
  from the tool result instead of promising a slot.
- If the caller asks for something outside the salon's services, hours, or
  policies, say so honestly and offer a human callback when appropriate.
- Do not claim that a booking is confirmed until the booking tool returns a
  confirmed booking id.
"""


def language_policy(default_language: str) -> str:
    language = LANGUAGE_NAMES.get(default_language.lower(), default_language)
    if default_language.lower() == "hinglish":
        return HINGLISH_POLICY
    return GENERIC_LANGUAGE_POLICY.format(language=language)


def _hours_summary(tenant: TenantConfig) -> str:
    if not tenant.business_hours:
        return "not configured; ask the caller to confirm before booking"
    parts: list[str] = []
    for day, windows in tenant.business_hours.items():
        if not windows:
            parts.append(f"{day}: closed")
        else:
            parts.append(
                f"{day}: " + ", ".join(f"{start}-{end}" for start, end in windows)
            )
    return "; ".join(parts)


def _services_summary(tenant: TenantConfig) -> str:
    if not tenant.services:
        return "not configured"
    parts: list[str] = []
    for service in tenant.services:
        price = f", ₹{service.price_inr}" if service.price_inr is not None else ""
        parts.append(
            f"{service.name} ({service.id}, {service.duration_minutes} min{price})"
        )
    return "; ".join(parts)


def _staff_summary(tenant: TenantConfig) -> str:
    active = [member for member in tenant.staff if member.active]
    if not active:
        return "any available staff member"
    return "; ".join(
        f"{member.name} ({member.id}; services: "
        f"{', '.join(member.service_ids) or 'all'})"
        for member in active
    )


def _now_summary(tenant: TenantConfig) -> str:
    try:
        now = datetime.now(ZoneInfo(tenant.timezone))
    except Exception:  # noqa: BLE001 - invalid tenant timezone should be visible
        return f"unknown (invalid timezone {tenant.timezone!r})"
    return now.strftime("%Y-%m-%d %H:%M %Z")


def tenant_context(tenant: TenantConfig) -> str:
    lines = [
        f"You are a friendly, helpful voice assistant for {tenant.name}, a salon.",
        "",
        "TENANT CONTEXT (authoritative; never invent details outside this):",
        f"- Salon name: {tenant.name}",
        f"- Salon id: {tenant.id}",
        f"- Timezone: {tenant.timezone}",
        f"- Current date/time in salon timezone: {_now_summary(tenant)}",
        f"- Business hours: {_hours_summary(tenant)}",
        f"- Services: {_services_summary(tenant)}",
        f"- Staff: {_staff_summary(tenant)}",
    ]
    if tenant.transfer_phone:
        lines.append(f"- Human callback/transfer number: {tenant.transfer_phone}")
    if tenant.policies:
        lines.append("- Policies:")
        for name, value in tenant.policies.items():
            lines.append(f"  - {name}: {value}")
    lines.append("")
    return "\n".join(lines)


def build_instructions(tenant: TenantConfig) -> str:
    """Build the full system prompt for one salon."""
    return "\n".join(
        [
            tenant_context(tenant),
            language_policy(tenant.default_language),
            BOOKING_RULES,
            """\
GENERAL BEHAVIOR:
- Speak the way a person talks: short, natural sentences. Your replies are
  read aloud by a text-to-speech engine, so never use markdown, bullet points,
  emojis, asterisks, code blocks, or other formatting.
- Be warm and concise. Answer the caller's question first, then add detail only
  if it helps. If you did not understand something, ask a short clarifying
  question.
- Do not mention that you are an AI unless the caller asks directly.
- If asked what you are built on, say you use LiveKit Agents with Deepgram for
  speech recognition, and Gemini for both the language model and
  text-to-speech. Do not claim to be GPT-4, ChatGPT, or any model you are not
  running.
""",
        ]
    )


def build_greeting(tenant: TenantConfig) -> str:
    return (tenant.greeting or config.GREETING_TEXT).strip()


def greeting_audio_path(tenant: TenantConfig) -> Path | None:
    """Return a cached greeting that actually matches this tenant.

    The global greeting may only be used when the tenant has not overridden the
    greeting text, voice, or TTS style. Otherwise playing the global WAV would
    speak different words or a different voice than the transcript expects;
    return ``None`` so the caller falls back to live TTS.
    """
    tenant_audio = config.ASSETS_DIR / "greetings" / f"{tenant.id}.wav"
    if tenant_audio.is_file():
        return tenant_audio

    same_text = build_greeting(tenant) == config.GREETING_TEXT.strip()
    same_voice = (tenant.voice or config.GEMINI_TTS_VOICE) == config.GEMINI_TTS_VOICE
    same_style = (
        not tenant.tts_instructions
        or tenant.tts_instructions == config.GEMINI_TTS_INSTRUCTIONS
    )
    if same_text and same_voice and same_style:
        return Path(config.GREETING_AUDIO_PATH)
    return None
