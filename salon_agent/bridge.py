"""Bridge a call to a human by dialing them into the caller's room.

The recorder works by joining the LiveKit room as a hidden participant and
mixing every audio track it can subscribe to. A SIP ``REFER`` transfer would
tear the caller out of the room and stop the recording at the handoff, so this
module deliberately *adds* the owner as a second SIP participant instead. Both
legs stay in the room for the whole conversation:

    caller (SIP) ─┐
                  ├─ LiveKit room ── hidden recorder ── S3 (OGG + metadata)
    owner  (SIP) ─┘

The owner answers on their normal phone; nothing changes in the salon's
workflow.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any

from livekit import api

from . import config
from .tenants import TenantConfig

logger = logging.getLogger("salon-agent.bridge")

_TRUNK_CACHE: dict[str, tuple[float, str]] = {}
_TRUNK_CACHE_TTL_SECONDS = 300.0


class BridgeConfigError(RuntimeError):
    """The bridge is misconfigured (no destination or no outbound trunk)."""


class BridgeDialError(RuntimeError):
    """The owner leg could not be established."""


def call_mode_for(tenant: TenantConfig) -> str:
    """Resolve the effective mode for one tenant."""
    mode = config.call_mode()
    if mode == "bridge" and not tenant.bridge_enabled:
        return "ai"
    return mode


def mask_phone(number: str, *, keep: int = 4) -> str:
    """Mask a phone number for logs (never log the full owner number)."""
    digits = "".join(ch for ch in number or "" if ch.isdigit())
    if not digits:
        return "<empty>"
    return "*" * max(0, len(digits) - keep) + digits[-keep:]


def owner_identity(job_id: str) -> str:
    """Stable participant identity for the owner leg of one call."""
    safe = "".join(ch if ch.isalnum() else "-" for ch in (job_id or "")).strip("-")
    return f"{config.BRIDGE_PARTICIPANT_PREFIX}{safe[-40:] or 'call'}"


def build_dial_request(
    *,
    trunk_id: str,
    call_to: str,
    room_name: str,
    participant_identity: str,
    from_number: str = "",
    ringing_timeout_seconds: float | None = None,
    max_call_seconds: float | None = None,
    metadata: dict[str, Any] | None = None,
    play_dialtone: bool = True,
) -> api.CreateSIPParticipantRequest:
    """Build the CreateSIPParticipant request for the owner leg."""
    if not trunk_id:
        raise BridgeConfigError("no outbound SIP trunk id")
    if not call_to:
        raise BridgeConfigError("no bridge destination number")

    request = api.CreateSIPParticipantRequest(
        sip_trunk_id=trunk_id,
        sip_call_to=call_to,
        room_name=room_name,
        participant_identity=participant_identity,
        participant_name="Salon owner",
        participant_metadata=json.dumps(metadata or {}, ensure_ascii=False),
        wait_until_answered=True,
        play_dialtone=play_dialtone,
        hide_phone_number=True,
    )

    if from_number:
        request.sip_number = from_number

    if ringing_timeout_seconds and ringing_timeout_seconds > 0:
        request.ringing_timeout.FromNanoseconds(
            int(ringing_timeout_seconds * 1_000_000_000)
        )
    if max_call_seconds and max_call_seconds > 0:
        request.max_call_duration.FromNanoseconds(
            int(max_call_seconds * 1_000_000_000)
        )

    return request


async def resolve_outbound_trunk_id(client: api.LiveKitAPI) -> str:
    """Return the configured outbound trunk id, resolving a name if needed."""
    if config.SIP_OUTBOUND_TRUNK_ID:
        return config.SIP_OUTBOUND_TRUNK_ID

    name = config.SIP_OUTBOUND_TRUNK_NAME
    if not name:
        raise BridgeConfigError(
            "bridge mode needs SIP_OUTBOUND_TRUNK_ID or SIP_OUTBOUND_TRUNK_NAME"
        )

    cached = _TRUNK_CACHE.get(name)
    if cached and time.monotonic() - cached[0] < _TRUNK_CACHE_TTL_SECONDS:
        return cached[1]

    response = await client.sip.list_outbound_trunk(
        api.ListSIPOutboundTrunkRequest()
    )
    matches = [trunk for trunk in response.items if trunk.name == name]
    if not matches:
        raise BridgeConfigError(
            f"no outbound SIP trunk named {name!r}; run "
            "sip/scripts/setup-outbound-trunk.py"
        )
    if len(matches) > 1:
        raise BridgeConfigError(
            f"{len(matches)} outbound SIP trunks are named {name!r}; names must be "
            "unique or set SIP_OUTBOUND_TRUNK_ID"
        )

    trunk_id = matches[0].sip_trunk_id
    _TRUNK_CACHE[name] = (time.monotonic(), trunk_id)
    return trunk_id


async def dial_owner(
    *,
    client: api.LiveKitAPI,
    room_name: str,
    tenant: TenantConfig,
    job_id: str,
    participant_identity: str | None = None,
) -> api.SIPParticipantInfo:
    """Dial the salon owner into ``room_name`` and wait for them to answer."""
    destination = tenant.bridge_destination()
    if not destination:
        raise BridgeConfigError(
            f"tenant {tenant.id!r} has no owner_phone or transfer_phone"
        )

    trunk_id = await resolve_outbound_trunk_id(client)
    identity = participant_identity or owner_identity(job_id)
    request = build_dial_request(
        trunk_id=trunk_id,
        call_to=destination,
        room_name=room_name,
        participant_identity=identity,
        from_number=config.SIP_OUTBOUND_FROM_NUMBER,
        ringing_timeout_seconds=config.BRIDGE_RING_TIMEOUT_SECONDS,
        max_call_seconds=config.BRIDGE_MAX_CALL_SECONDS,
        metadata={
            "tenant_id": tenant.id,
            "role": "owner",
            "room": room_name,
            "job_id": job_id,
        },
        play_dialtone=config.BRIDGE_PLAY_DIALTONE,
    )

    logger.info(
        "dialing owner tenant=%s destination=%s room=%s identity=%s",
        tenant.id,
        mask_phone(destination),
        room_name,
        identity,
    )
    try:
        info = await client.sip.create_sip_participant(request)
    except Exception as exc:  # noqa: BLE001 - surface a useful bridge error
        raise BridgeDialError(
            f"could not reach owner {mask_phone(destination)} for tenant "
            f"{tenant.id!r}: {exc}"
        ) from exc

    logger.info(
        "owner answered tenant=%s room=%s identity=%s sip_call_id=%s",
        tenant.id,
        room_name,
        info.participant_identity,
        info.sip_call_id,
    )
    return info
