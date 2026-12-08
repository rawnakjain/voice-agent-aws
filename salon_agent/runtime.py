"""LiveKit entrypoint for the multi-tenant salon voice agent.

Two call modes are supported:

``ai``
    The assistant answers, talks to the caller, and can book appointments.

``bridge``
    No AI conversation. The caller hears a short recording announcement, the
    salon owner is dialed into the same room, and the hidden recorder captures
    both legs until one of them hangs up. This is the recording-only deployment
    that leaves the salon's existing phone workflow untouched.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from pathlib import Path

from livekit import agents, api, rtc
from livekit.agents import AgentServer, AgentSession, TurnHandlingOptions, room_io
from livekit.agents.utils import audio as agent_audio
from livekit.agents.utils.audio import audio_frames_from_file

from . import config
from .assistant import SalonAssistant
from .backends import build_backend
from .bridge import (
    BridgeConfigError,
    BridgeDialError,
    call_mode_for,
    dial_owner,
    mask_phone,
)
from .bridge import owner_identity as bridge_owner_identity
from .prompts import build_greeting, greeting_audio_path
from .providers import build_llm, build_stt, build_tts, build_vad
from .recording import CallRecorder, recording_enabled
from .tenants import TenantConfig, TenantRegistry, TenantResolutionError

logger = logging.getLogger("salon-agent")


class _DropAgentSessionByteStreamNoise(logging.Filter):
    """Drop the RTC SDK's per-second unconsumed session-stream log line."""

    _NOISE = "ignoring byte stream with topic 'lk.agent.session'"

    def filter(self, record: logging.LogRecord) -> bool:
        return self._NOISE not in record.getMessage()


logging.getLogger().addFilter(_DropAgentSessionByteStreamNoise())


server = AgentServer()


def _resolve_tenant(ctx: agents.JobContext) -> TenantConfig:
    registry = TenantRegistry.load()
    participant_attributes: dict[str, str] = {}
    for participant in ctx.room.remote_participants.values():
        participant_attributes.update(participant.attributes)

    return registry.resolve(
        job_metadata=ctx.job.metadata or "",
        room_metadata=ctx.room.metadata or "",
        room_name=ctx.room.name,
        participant_attributes=participant_attributes,
        default_tenant_id=config.DEFAULT_TENANT_ID,
    )


# ---------------------------------------------------------------------------
# Recording lifecycle (shared by both call modes)
# ---------------------------------------------------------------------------


def _prepare_recorder(
    ctx: agents.JobContext, tenant: TenantConfig, *, mode: str
) -> tuple[CallRecorder | None, asyncio.Task[None] | None]:
    """Create the recorder and start it in the background.

    The recorder joins as its own hidden participant, independent of the agent
    handler, so it keeps working whether the call is an AI session or a bridge.
    """
    if not (recording_enabled() and tenant.recording_enabled):
        return None, None

    try:
        recorder = CallRecorder(
            room_name=ctx.room.name,
            job_id=getattr(ctx.job, "id", ctx.room.name),
            tenant_id=tenant.id,
            mode=mode,
        )
    except Exception:  # noqa: BLE001 - recording must not break the call
        logger.exception(
            "failed to configure call recorder for tenant %s room %s",
            tenant.id,
            ctx.room.name,
        )
        return None, None

    async def _start_recorder() -> None:
        try:
            await recorder.start()
        except Exception:  # noqa: BLE001
            logger.exception(
                "failed to start call recorder for tenant %s room %s",
                tenant.id,
                ctx.room.name,
            )

    task = asyncio.create_task(
        _start_recorder(), name=f"start-recorder-{ctx.room.name}"
    )
    return recorder, task


async def _stop_recorder(
    recorder: CallRecorder | None, start_task: asyncio.Task[None] | None
) -> None:
    if start_task is not None:
        if not start_task.done():
            start_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, asyncio.TimeoutError):
            try:
                await asyncio.wait_for(start_task, timeout=2.0)
            except asyncio.CancelledError:
                raise
            except asyncio.TimeoutError:
                raise
            except Exception:  # noqa: BLE001
                logger.exception("call recorder startup failed")
    if recorder is not None:
        try:
            await recorder.stop()
        except Exception:  # noqa: BLE001
            logger.exception("failed to finalize call recording")


async def _wait_for_recorder(
    start_task: asyncio.Task[None] | None, timeout: float
) -> None:
    """Give the recorder a head start so the first words are not missed."""
    if start_task is None:
        return
    if start_task.done():
        with contextlib.suppress(asyncio.CancelledError):
            start_task.exception()
        return
    try:
        await asyncio.wait_for(asyncio.shield(start_task), timeout=timeout)
    except asyncio.TimeoutError:
        logger.info(
            "call recorder still connecting; continuing with the call after %.1fs",
            timeout,
        )
    except Exception:  # noqa: BLE001
        logger.exception("call recorder startup failed")


# ---------------------------------------------------------------------------
# Bridge mode
# ---------------------------------------------------------------------------


async def _announcement_frames(tenant: TenantConfig) -> list[rtc.AudioFrame]:
    """Load the cached recording announcement, or synthesize it on demand."""
    path: Path = config.BRIDGE_ANNOUNCEMENT_AUDIO
    if path.is_file():
        return [
            frame
            async for frame in audio_frames_from_file(
                str(path), sample_rate=24_000, num_channels=1
            )
        ]

    logger.warning(
        "cached bridge announcement %s is missing; synthesizing it live", path
    )
    tts = build_tts(tenant)
    tts.prewarm()
    async with tts.synthesize(config.BRIDGE_ANNOUNCEMENT_TEXT) as stream:
        frame = await stream.collect()

    chunk = agent_audio.AudioByteStream(
        frame.sample_rate,
        frame.num_channels,
        samples_per_channel=max(1, frame.sample_rate // 50),  # 20 ms
    )
    frames = chunk.push(bytes(frame.data))
    frames.extend(chunk.flush())
    return frames


async def _play_announcement(
    room: rtc.Room, tenant: TenantConfig
) -> None:
    """Publish the announcement into the room, then remove the track."""
    frames = await _announcement_frames(tenant)
    if not frames:
        logger.warning("bridge announcement produced no audio; skipping it")
        return

    source = rtc.AudioSource(frames[0].sample_rate, frames[0].num_channels)
    track = rtc.LocalAudioTrack.create_audio_track("bridge-announcement", source)
    publication = await room.local_participant.publish_track(
        track,
        rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE),
    )
    try:
        # Give the recorder a moment to subscribe before the first word so the
        # consent notice is not clipped out of the recording.
        await asyncio.sleep(0.25)
        for frame in frames:
            await source.capture_frame(frame)
        await source.wait_for_playout()
        # The remote jitter buffer is still draining; unpublishing immediately
        # would cut the last syllable off for the caller (and the recorder).
        await asyncio.sleep(0.2)
    finally:
        with contextlib.suppress(Exception):
            await room.local_participant.unpublish_track(publication.sid)
        with contextlib.suppress(Exception):
            await source.aclose()


async def _end_bridge_room(ctx: agents.JobContext) -> None:
    """Hang up every SIP leg in the bridge room.

    ``ctx.room.disconnect()`` only removes the agent; the carrier would leave
    the caller (or the owner) listening to silence until its own timeout.
    Deleting the room makes LiveKit send a BYE to the remaining SIP
    participants, including an owner leg that is still ringing.
    """
    with contextlib.suppress(Exception):
        await ctx.api.room.delete_room(
            api.DeleteRoomRequest(room=ctx.room.name)
        )
    with contextlib.suppress(Exception):
        await ctx.room.disconnect()


async def _run_bridge_call(
    ctx: agents.JobContext,
    tenant: TenantConfig,
    recorder_start_task: asyncio.Task[None] | None,
) -> None:
    """Announce recording, dial the owner into the room, and stay until hangup."""
    destination = tenant.bridge_destination()
    if not destination:
        logger.error(
            "tenant %s is in bridge mode but has no owner_phone or transfer_phone",
            tenant.id,
        )
        await _end_bridge_room(ctx)
        return
    if not (config.SIP_OUTBOUND_TRUNK_ID or config.SIP_OUTBOUND_TRUNK_NAME):
        logger.error(
            "tenant %s is in bridge mode but no outbound SIP trunk is configured "
            "(set SIP_OUTBOUND_TRUNK_NAME or SIP_OUTBOUND_TRUNK_ID)",
            tenant.id,
        )
        await _end_bridge_room(ctx)
        return

    # No STT/LLM/TTS is used in bridge mode; connect for the announcement and
    # for room events only. The recorder subscribes to the audio separately.
    await ctx.connect(auto_subscribe=agents.AutoSubscribe.SUBSCRIBE_NONE)

    job_id = getattr(ctx.job, "id", "") or ctx.room.name
    owner = bridge_owner_identity(job_id)
    disconnected = asyncio.Event()

    def _is_caller(participant: rtc.RemoteParticipant) -> bool:
        # SIP caller (and WhatsApp connector, if it is ever bridged). The
        # hidden recorder and the owner leg must never count as callers.
        return participant.identity != owner and participant.kind in (
            rtc.ParticipantKind.PARTICIPANT_KIND_SIP,
            rtc.ParticipantKind.PARTICIPANT_KIND_CONNECTOR,
        )

    callers = {
        participant.identity
        for participant in ctx.room.remote_participants.values()
        if _is_caller(participant)
    }

    def _on_disconnected(reason: object = None) -> None:
        logger.info(
            "bridge room disconnected room=%s reason=%s", ctx.room.name, reason
        )
        disconnected.set()

    def _on_participant_connected(participant: rtc.RemoteParticipant) -> None:
        if _is_caller(participant):
            callers.add(participant.identity)

    def _on_participant_disconnected(participant: rtc.RemoteParticipant) -> None:
        if participant.identity == owner:
            logger.info(
                "owner hung up room=%s; ending the caller leg", ctx.room.name
            )
            disconnected.set()
            return
        if participant.identity in callers:
            callers.discard(participant.identity)
            if not callers:
                logger.info(
                    "caller hung up room=%s; ending the owner leg", ctx.room.name
                )
                disconnected.set()

    ctx.room.on("disconnected", _on_disconnected)
    ctx.room.on("participant_connected", _on_participant_connected)
    ctx.room.on("participant_disconnected", _on_participant_disconnected)

    logger.info(
        "bridge call starting tenant=%s room=%s destination=%s",
        tenant.id,
        ctx.room.name,
        mask_phone(destination),
    )

    try:
        await _wait_for_recorder(
            recorder_start_task, config.BRIDGE_RECORDER_START_TIMEOUT_SECONDS
        )

        if config.BRIDGE_ANNOUNCEMENT_ENABLED:
            try:
                await _play_announcement(ctx.room, tenant)
            except Exception:  # noqa: BLE001 - never drop the call over audio
                logger.exception(
                    "could not play the recording announcement for tenant %s",
                    tenant.id,
                )

        if disconnected.is_set():
            return

        dial_task = asyncio.create_task(
            dial_owner(
                client=ctx.api,
                room_name=ctx.room.name,
                tenant=tenant,
                job_id=job_id,
                participant_identity=owner,
            ),
            name=f"dial-owner-{ctx.room.name}",
        )
        disconnect_task = asyncio.create_task(
            disconnected.wait(), name=f"wait-disconnect-{ctx.room.name}"
        )
        try:
            done, _ = await asyncio.wait(
                {dial_task, disconnect_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if dial_task in done:
                try:
                    dial_task.result()
                except asyncio.CancelledError:
                    raise
                except (BridgeConfigError, BridgeDialError):
                    logger.exception(
                        "could not connect the salon owner; ending the call"
                    )
                    await _end_bridge_room(ctx)
                    return
                except Exception:  # noqa: BLE001
                    logger.exception(
                        "unexpected error dialing the salon owner; ending the call"
                    )
                    await _end_bridge_room(ctx)
                    return

            # One of the two legs hung up (or the room closed). Ensure the whole
            # call is torn down so the job does not sit idle in a dead room.
            await disconnected.wait()
        finally:
            for task in (dial_task, disconnect_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(dial_task, disconnect_task, return_exceptions=True)
    finally:
        await _end_bridge_room(ctx)
        logger.info("bridge call ended tenant=%s room=%s", tenant.id, ctx.room.name)


# ---------------------------------------------------------------------------
# AI mode (original behaviour)
# ---------------------------------------------------------------------------


async def _end_whatsapp_call(ctx: agents.JobContext) -> None:
    """Hang up the WhatsApp leg when the agent ends the call.

    This is retained for the existing WAVoice/WhatsApp path. The self-hosted
    AWS SIP path does not need it, but keeping the callback is harmless.
    """
    call_id = ""
    caller_present = False
    for participant in ctx.room.remote_participants.values():
        if participant.kind == rtc.ParticipantKind.PARTICIPANT_KIND_CONNECTOR:
            caller_present = True
            call_id = participant.attributes.get("whatsapp.call_id", "")
            if call_id:
                break
    if not caller_present:
        return
    if not call_id and ctx.room.name.startswith(config.WHATSAPP_ROOM_PREFIX):
        call_id = ctx.room.name[len(config.WHATSAPP_ROOM_PREFIX) :]
    if not call_id:
        return

    url = os.getenv("LIVEKIT_URL", "")
    api_key = os.getenv("LIVEKIT_API_KEY", "")
    api_secret = os.getenv("LIVEKIT_API_SECRET", "")
    wa_token = os.getenv("WHATSAPP_TOKEN", "")
    if not all((url, api_key, api_secret, wa_token)):
        logger.warning("cannot hang up WhatsApp call %s: missing credentials", call_id)
        return

    lkapi = api.LiveKitAPI(url=url, api_key=api_key, api_secret=api_secret)
    try:
        await lkapi.connector.disconnect_whatsapp_call(
            api.DisconnectWhatsAppCallRequest(
                whatsapp_call_id=call_id,
                whatsapp_api_key=wa_token,
                disconnect_reason=(
                    api.DisconnectWhatsAppCallRequest.BUSINESS_INITIATED
                ),
            )
        )
        logger.info("hung up WhatsApp call %s", call_id)
    except Exception as exc:  # noqa: BLE001 - the caller may have hung up first
        logger.debug("WhatsApp call %s was already closed: %s", call_id, exc)
    finally:
        await lkapi.aclose()


async def _run_ai_call(
    ctx: agents.JobContext,
    tenant: TenantConfig,
    recorder_start_task: asyncio.Task[None] | None,
    backend,
) -> None:
    session = AgentSession(
        vad=build_vad(),
        stt=build_stt(),
        llm=build_llm(),
        tts=build_tts(tenant),
        turn_handling=TurnHandlingOptions(
            turn_detection="vad",
            preemptive_generation={"enabled": True, "preemptive_tts": True},
        ),
        # A booking may need list -> availability -> book, and a reschedule may
        # need lookup -> availability -> reschedule. Leave room for a retry.
        max_tool_steps=5,
    )

    @session.on("conversation_item_added")
    def _log_item(ev) -> None:
        item = ev.item
        role = getattr(item, "role", None)
        text = getattr(item, "text_content", None)
        if role in ("user", "assistant") and text:
            logger.info("[%s] %s: %s", tenant.id, role, text)

    await session.start(
        room=ctx.room,
        agent=SalonAssistant(tenant, backend),
        room_options=room_io.RoomOptions(
            audio_input=room_io.AudioInputOptions(),
            participant_kinds=[
                rtc.ParticipantKind.PARTICIPANT_KIND_CONNECTOR,
                rtc.ParticipantKind.PARTICIPANT_KIND_SIP,
                rtc.ParticipantKind.PARTICIPANT_KIND_STANDARD,
            ],
        ),
        record=False,
    )

    if recorder_start_task is not None and not recorder_start_task.done():
        try:
            await asyncio.wait_for(asyncio.shield(recorder_start_task), timeout=1.0)
        except asyncio.TimeoutError:
            logger.info(
                "call recorder still connecting for tenant %s room %s; greeting continues",
                tenant.id,
                ctx.room.name,
            )

    if config.GREETING_DELAY_SECONDS > 0:
        logger.info(
            "waiting %.1fs before greeting for tenant %s",
            config.GREETING_DELAY_SECONDS,
            tenant.id,
        )
        await asyncio.sleep(config.GREETING_DELAY_SECONDS)

    greeting = build_greeting(tenant)
    greeting_audio = greeting_audio_path(tenant)
    if greeting_audio is not None and greeting_audio.is_file():
        await session.say(
            greeting,
            audio=audio_frames_from_file(
                str(greeting_audio), sample_rate=24000, num_channels=1
            ),
        )
    else:
        logger.info(
            "no matching cached greeting for tenant %s (looked for %s); "
            "falling back to live TTS",
            tenant.id,
            greeting_audio or config.ASSETS_DIR / "greetings" / f"{tenant.id}.wav",
        )
        await session.say(greeting)


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------


@server.rtc_session(agent_name=config.AGENT_NAME)
async def voice_agent(ctx: agents.JobContext) -> None:
    try:
        tenant = _resolve_tenant(ctx)
    except TenantResolutionError:
        logger.exception(
            "rejecting call in room %s: no tenant could be resolved", ctx.room.name
        )
        raise

    mode = call_mode_for(tenant)
    logger.info(
        "starting %s call for tenant=%s name=%s room=%s",
        mode,
        tenant.id,
        tenant.name,
        ctx.room.name,
    )

    backend = None
    if mode == "ai":
        try:
            backend = build_backend(tenant)
        except Exception:  # noqa: BLE001 - configuration errors should be visible
            logger.exception("failed to build booking backend for tenant %s", tenant.id)
            raise

    recorder, recorder_start_task = _prepare_recorder(ctx, tenant, mode=mode)

    async def _shutdown() -> None:
        await _stop_recorder(recorder, recorder_start_task)
        if backend is not None:
            try:
                await backend.aclose()
            except Exception:  # noqa: BLE001
                logger.exception(
                    "failed to close booking backend for tenant %s", tenant.id
                )
        await _end_whatsapp_call(ctx)

    ctx.add_shutdown_callback(_shutdown)

    if mode == "bridge":
        await _run_bridge_call(ctx, tenant, recorder_start_task)
        return

    await _run_ai_call(ctx, tenant, recorder_start_task, backend)


def main() -> None:
    agents.cli.run_app(server)
