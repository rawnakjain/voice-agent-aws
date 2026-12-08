"""Audio-only call recorder for LiveKit rooms.

The recorder joins a room as a hidden participant, mixes every published audio
track into one OGG/Opus file, and uploads it to S3. It is intentionally
independent of the agent pipeline and does not use LiveKit Egress or LiveKit
Cloud recordings.

It works with:
  * WhatsApp callers (kind=CONNECTOR)
  * normal phone calls (kind=SIP)
  * browser/test callers (kind=STANDARD)
  * the agent itself (kind=AGENT)

Usage from the agent::

    recorder = CallRecorder(room_name=ctx.room.name, job_id=ctx.job.id)
    await recorder.start()
    ...
    await recorder.stop()

The same class can later be used by a standalone recorder service triggered
by a ``room_started`` webhook.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import re
import shutil
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path
from typing import Any

import av
import boto3
from botocore.config import Config as BotoConfig
from dotenv import load_dotenv
from livekit import api, rtc

load_dotenv(".env")

logger = logging.getLogger("call-recorder")

SAMPLE_RATE = 48_000
NUM_CHANNELS = 1
DEFAULT_OPUS_BITRATE = 32_000
DEFAULT_FRAME_SIZE_MS = 20


# ---------------------------------------------------------------------------
# Configuration helpers
# ---------------------------------------------------------------------------


def _env_bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _env_str(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()


def _slug(value: str, *, max_len: int = 120) -> str:
    """Make a value safe for both a local path and an S3 key."""
    value = re.sub(r"[^A-Za-z0-9._+-]+", "_", value).strip("._-")
    return (value or "unknown")[:max_len]


def _normalize_bucket(value: str) -> str:
    """Accept a bucket name, an ``s3://`` URL, or an S3 console URL."""
    value = value.strip()
    if not value:
        return ""

    # s3://bucket/path
    if value.startswith("s3://"):
        return value[5:].split("/", 1)[0]

    # https://s3.console.aws.amazon.com/s3/buckets/bucket?region=...
    marker = "/buckets/"
    if marker in value:
        value = value.split(marker, 1)[1]

    value = value.split("?", 1)[0]
    value = value.split("/", 1)[0]
    return value.strip()


@dataclass(frozen=True)
class S3Config:
    bucket: str
    region: str
    prefix: str
    access_key_id: str
    secret_access_key: str
    endpoint_url: str | None = None
    force_path_style: bool = False

    @classmethod
    def from_env(cls) -> "S3Config":
        bucket = _normalize_bucket(_env_str("S3_BUCKET"))
        region = _env_str("S3_REGION") or _env_str("AWS_REGION") or "us-east-1"
        prefix = _env_str("S3_PREFIX", "voice-recordings/").strip("/")
        # Keep the trailing slash so keys are always under the prefix.
        prefix = f"{prefix}/" if prefix else ""

        access_key_id = _env_str("S3_ACCESS_KEY_ID") or _env_str("AWS_USER_ACCESS_KEY")
        secret_access_key = _env_str("S3_SECRET_ACCESS_KEY") or _env_str(
            "AWS_SECRET_ACCESS_KEY"
        )
        endpoint_url = _env_str("S3_ENDPOINT_URL") or None
        force_path_style = _env_bool("S3_FORCE_PATH_STYLE", False)

        missing = []
        if not bucket:
            missing.append("S3_BUCKET")
        # Credentials are optional: when both are empty boto3 falls back to its
        # default chain, which is how an EC2 instance profile / ECS task role
        # supplies access. A half-configured pair is always a mistake.
        if access_key_id and not secret_access_key:
            missing.append("S3_SECRET_ACCESS_KEY")
        if secret_access_key and not access_key_id:
            missing.append("S3_ACCESS_KEY_ID")
        if missing:
            raise RuntimeError(
                "recording is enabled but missing S3 configuration: "
                + ", ".join(missing)
            )

        return cls(
            bucket=bucket,
            region=region,
            prefix=prefix,
            access_key_id=access_key_id,
            secret_access_key=secret_access_key,
            endpoint_url=endpoint_url,
            force_path_style=force_path_style,
        )

    def client(self):
        addressing_style = "path" if self.force_path_style else "auto"
        return boto3.client(
            "s3",
            region_name=self.region,
            endpoint_url=self.endpoint_url,
            aws_access_key_id=self.access_key_id or None,
            aws_secret_access_key=self.secret_access_key or None,
            config=BotoConfig(
                signature_version="s3v4",
                s3={"addressing_style": addressing_style},
                connect_timeout=5,
                read_timeout=30,
                retries={"max_attempts": 3, "mode": "standard"},
            ),
        )


# ---------------------------------------------------------------------------
# OGG/Opus writer
# ---------------------------------------------------------------------------


class OggOpusWriter:
    """Encode LiveKit PCM frames as a single-channel OGG/Opus file."""

    def __init__(self, path: Path, *, bitrate: int = DEFAULT_OPUS_BITRATE) -> None:
        self.path = path
        self._container = av.open(str(path), mode="w", format="ogg")
        self._stream = self._container.add_stream(
            "libopus", rate=SAMPLE_RATE, layout="mono"
        )
        self._stream.bit_rate = bitrate
        self._pts = 0
        self._closed = False
        self.frames = 0
        self.bytes_written = 0

    def write(self, frame: rtc.AudioFrame) -> None:
        if self._closed:
            return
        samples = int(frame.samples_per_channel)
        if samples <= 0:
            return

        data = bytes(frame.data)
        expected = samples * frame.num_channels * 2  # int16
        if len(data) < expected:
            logger.warning(
                "dropping short audio frame: got %d bytes, expected %d",
                len(data),
                expected,
            )
            return

        # AudioStream is configured for mono, but keep this defensive in case
        # the source changes. For stereo we keep the left channel only.
        if frame.num_channels > 1:
            pcm = bytearray(samples * 2)
            for i in range(samples):
                offset = i * frame.num_channels * 2
                pcm[i * 2 : i * 2 + 2] = data[offset : offset + 2]
            data = bytes(pcm)
        else:
            data = data[:expected]

        av_frame = av.AudioFrame(format="s16", layout="mono", samples=samples)
        av_frame.planes[0].update(data)
        av_frame.sample_rate = SAMPLE_RATE
        av_frame.pts = self._pts
        av_frame.time_base = Fraction(1, SAMPLE_RATE)
        self._pts += samples

        for packet in self._stream.encode(av_frame):
            self._container.mux(packet)
        self.frames += samples
        self.bytes_written += len(data)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            for packet in self._stream.encode(None):
                self._container.mux(packet)
        finally:
            self._container.close()

    @property
    def duration_ms(self) -> int:
        if not self.frames:
            return 0
        return int(self.frames * 1000 / SAMPLE_RATE)


# ---------------------------------------------------------------------------
# Mixed audio recorder
# ---------------------------------------------------------------------------


@dataclass
class TrackInfo:
    participant_identity: str
    participant_kind: str
    role: str
    track_sid: str
    track_source: str
    started_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    ended_at: datetime | None = None
    error: str | None = None

    def to_dict(self, call_started_at: datetime) -> dict[str, Any]:
        offset_ms = int((self.started_at - call_started_at).total_seconds() * 1000)
        return {
            "participant_identity": self.participant_identity,
            "participant_kind": self.participant_kind,
            "role": self.role,
            "track_sid": self.track_sid,
            "track_source": self.track_source,
            "started_at": self.started_at.isoformat(),
            "ended_at": self.ended_at.isoformat() if self.ended_at else None,
            "offset_ms": max(0, offset_ms),
            "error": self.error,
        }


class MixedRecorder:
    """Mix every subscribed audio track into one OGG/Opus file.

    Using a live mixer means the caller and agent are aligned in the resulting
    file without any post-processing or extra ffmpeg dependency.
    """

    def __init__(self, *, path: Path, opus_bitrate: int) -> None:
        self.path = path
        self._opus_bitrate = opus_bitrate
        self._mixer = rtc.AudioMixer(
            SAMPLE_RATE,
            NUM_CHANNELS,
            blocksize=SAMPLE_RATE * DEFAULT_FRAME_SIZE_MS // 1000,
            stream_timeout_ms=250,
            capacity=2000,
        )
        self._streams: dict[str, rtc.AudioStream] = {}
        self._inputs: dict[str, Any] = {}
        self.tracks: dict[str, TrackInfo] = {}
        self._writer: OggOpusWriter | None = None
        self._task = asyncio.create_task(self._run(), name=f"mixer-{path.stem}")
        self._closing = False
        self.frames = 0
        self.duration_ms = 0
        self.size_bytes = 0
        self.error: str | None = None

    def add_track(
        self,
        track: rtc.Track,
        publication: rtc.RemoteTrackPublication,
        participant: rtc.RemoteParticipant,
    ) -> None:
        if self._closing:
            return
        track_sid = str(publication.sid)
        if track_sid in self._streams:
            return

        stream = rtc.AudioStream(
            track,
            sample_rate=SAMPLE_RATE,
            num_channels=NUM_CHANNELS,
            frame_size_ms=DEFAULT_FRAME_SIZE_MS,
            capacity=250,
        )

        async def frames():
            async for event in stream:
                yield event.frame

        input_iter = frames()
        self._streams[track_sid] = stream
        self._inputs[track_sid] = input_iter
        self.tracks[track_sid] = TrackInfo(
            participant_identity=participant.identity,
            participant_kind=_participant_kind_name(participant.kind),
            role=_role_for_participant(participant.kind),
            track_sid=track_sid,
            track_source=_track_source_name(publication.source),
        )
        self._mixer.add_stream(input_iter)

    async def remove_track(self, track_sid: str) -> None:
        stream = self._streams.pop(track_sid, None)
        input_iter = self._inputs.pop(track_sid, None)
        if stream is not None:
            with contextlib.suppress(Exception):
                await stream.aclose()
        if input_iter is not None:
            with contextlib.suppress(Exception):
                self._mixer.remove_stream(input_iter)
        info = self.tracks.get(track_sid)
        if info is not None and info.ended_at is None:
            info.ended_at = datetime.now(timezone.utc)

    async def stop(self) -> None:
        if self._closing:
            return
        self._closing = True
        for track_sid in list(self._streams):
            await self.remove_track(track_sid)
        self._mixer.end_input()
        try:
            await asyncio.wait_for(self._task, timeout=8.0)
        except asyncio.TimeoutError:
            logger.warning("mixed recorder did not flush in time; closing it")
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            with contextlib.suppress(Exception):
                await self._mixer.aclose()
        except asyncio.CancelledError:
            pass

    async def _run(self) -> None:
        try:
            async for frame in self._mixer:
                if self._writer is None:
                    self._writer = OggOpusWriter(
                        self.path, bitrate=self._opus_bitrate
                    )
                self._writer.write(frame)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - recording must not kill the call
            self.error = f"{type(exc).__name__}: {exc}"
            logger.exception("mixed audio recorder failed")
        finally:
            if self._writer is not None:
                try:
                    self._writer.close()
                    self.frames = self._writer.frames
                    self.duration_ms = self._writer.duration_ms
                except Exception:  # noqa: BLE001
                    logger.exception(
                        "failed to finalize mixed recording %s", self.path
                    )
            if self.path.exists():
                self.size_bytes = self.path.stat().st_size


# ---------------------------------------------------------------------------
# Room recorder
# ---------------------------------------------------------------------------


class CallRecorder:
    """Record every audio track in a LiveKit room and upload to S3."""

    def __init__(
        self,
        *,
        room_name: str,
        job_id: str,
        channel_hint: str | None = None,
        tenant_id: str | None = None,
        mode: str = "",
    ) -> None:
        self.room_name = room_name
        self.job_id = job_id
        self.channel_hint = channel_hint
        self.tenant_id = (tenant_id or "").strip()
        self.mode = (mode or "").strip()
        self.started_at = datetime.now(timezone.utc)
        self.ended_at: datetime | None = None
        self._stopped = False
        self._stop_lock = asyncio.Lock()

        self._url = _env_str("LIVEKIT_URL")
        self._api_key = _env_str("LIVEKIT_API_KEY")
        self._api_secret = _env_str("LIVEKIT_API_SECRET")
        if not all((self._url, self._api_key, self._api_secret)):
            raise RuntimeError(
                "recording requires LIVEKIT_URL, LIVEKIT_API_KEY and "
                "LIVEKIT_API_SECRET"
            )

        self._s3 = S3Config.from_env()
        self._s3_client = self._s3.client()
        self._opus_bitrate = int(
            _env_str("RECORDING_OPUS_BITRATE", str(DEFAULT_OPUS_BITRATE))
        )
        self._keep_local = _env_bool("RECORDING_KEEP_LOCAL", False)
        local_root = Path(
            _env_str("RECORDING_DIR", str(Path(tempfile.gettempdir()) / "livekit-recordings"))
        )
        local_root.mkdir(parents=True, exist_ok=True)
        self._local_dir = Path(
            tempfile.mkdtemp(
                prefix=f"{_slug(job_id, max_len=40)}-",
                dir=str(local_root),
            )
        )

        self._room = rtc.Room()
        self._mixed = MixedRecorder(
            path=self._local_dir / "call.ogg",
            opus_bitrate=self._opus_bitrate,
        )
        self._participant_kinds: set[int] = set()
        self._disconnected = asyncio.Event()

        self._room.on("track_subscribed", self._on_track_subscribed)
        self._room.on("track_unsubscribed", self._on_track_unsubscribed)
        self._room.on("participant_disconnected", self._on_participant_disconnected)
        self._room.on("disconnected", self._on_disconnected)

    # -- lifecycle ---------------------------------------------------------

    async def start(self) -> None:
        token = (
            api.AccessToken(self._api_key, self._api_secret)
            .with_identity(f"recorder-{_slug(self.job_id, max_len=60)}")
            .with_name("Call Recorder")
            .with_grants(
                api.VideoGrants(
                    room_join=True,
                    room=self.room_name,
                    can_publish=False,
                    can_subscribe=True,
                    hidden=True,
                    recorder=True,
                )
            )
            .to_jwt()
        )

        await self._room.connect(
            self._url,
            token,
            options=rtc.RoomOptions(auto_subscribe=True),
        )
        logger.info(
            "call recorder joined room=%s job=%s tracks=%d",
            self.room_name,
            self.job_id,
            len(self._room.remote_participants),
        )

        # Catch tracks that were already published before we joined.
        for participant in list(self._room.remote_participants.values()):
            for publication in list(participant.track_publications.values()):
                if publication.track is not None:
                    self._start_track(publication.track, publication, participant)

    async def stop(self) -> None:
        async with self._stop_lock:
            if self._stopped:
                return
            self._stopped = True
            self.ended_at = datetime.now(timezone.utc)

            await self._mixed.stop()

            with contextlib.suppress(Exception):
                await self._room.disconnect()

            try:
                await self._finalize()
            except Exception:  # noqa: BLE001 - never break call cleanup
                logger.exception(
                    "failed to finalize recording room=%s job=%s",
                    self.room_name,
                    self.job_id,
                )

    # -- LiveKit events ----------------------------------------------------

    def _on_track_subscribed(
        self,
        track: rtc.Track,
        publication: rtc.RemoteTrackPublication,
        participant: rtc.RemoteParticipant,
    ) -> None:
        if track.kind != rtc.TrackKind.KIND_AUDIO:
            return
        self._start_track(track, publication, participant)

    def _on_track_unsubscribed(
        self,
        track: rtc.Track,
        publication: rtc.RemoteTrackPublication,
        participant: rtc.RemoteParticipant,
    ) -> None:
        track_sid = str(publication.sid)
        if track_sid in self._mixed.tracks:
            asyncio.create_task(
                self._mixed.remove_track(track_sid), name=f"stop-track-{track_sid}"
            )

    def _on_participant_disconnected(self, participant: rtc.RemoteParticipant) -> None:
        for track_sid, info in list(self._mixed.tracks.items()):
            if info.participant_identity == participant.identity:
                asyncio.create_task(
                    self._mixed.remove_track(track_sid),
                    name=f"stop-participant-{track_sid}",
                )

    def _on_disconnected(self, reason: Any = None) -> None:
        self._disconnected.set()
        logger.info(
            "call recorder disconnected room=%s reason=%s",
            self.room_name,
            reason,
        )

    # -- track management --------------------------------------------------

    def _start_track(
        self,
        track: rtc.Track,
        publication: rtc.RemoteTrackPublication,
        participant: rtc.RemoteParticipant,
    ) -> None:
        if self._stopped:
            return
        track_sid = str(publication.sid)
        if track_sid in self._mixed.tracks:
            return

        kind_name = _participant_kind_name(participant.kind)
        self._participant_kinds.add(participant.kind)
        role = _role_for_participant(participant.kind)
        self._mixed.add_track(track, publication, participant)
        logger.info(
            "recording track room=%s participant=%s kind=%s role=%s track=%s",
            self.room_name,
            participant.identity,
            kind_name,
            role,
            track_sid,
        )

    # -- upload ------------------------------------------------------------

    def _channel(self) -> str:
        if self.channel_hint:
            return self.channel_hint
        kinds = self._participant_kinds
        if rtc.ParticipantKind.PARTICIPANT_KIND_CONNECTOR in kinds:
            return "whatsapp"
        if rtc.ParticipantKind.PARTICIPANT_KIND_SIP in kinds:
            return "sip"
        if rtc.ParticipantKind.PARTICIPANT_KIND_STANDARD in kinds:
            return "webrtc"
        return "unknown"

    def _base_key(self) -> str:
        channel = self._channel()
        date = self.started_at.strftime("%Y/%m/%d")
        room = _slug(self.room_name)
        job = _slug(self.job_id)
        tenant = f"{_slug(self.tenant_id)}/" if self.tenant_id else ""
        return f"{self._s3.prefix}{tenant}{channel}/{date}/{room}/{job}"

    async def _finalize(self) -> None:
        self.ended_at = self.ended_at or datetime.now(timezone.utc)
        base_key = self._base_key()
        tracks = [
            info.to_dict(self.started_at) for info in self._mixed.tracks.values()
        ]

        if not self._mixed.path.exists() or self._mixed.size_bytes <= 0:
            logger.warning(
                "no audio was recorded room=%s job=%s", self.room_name, self.job_id
            )
            if not self._keep_local:
                shutil.rmtree(self._local_dir, ignore_errors=True)
            return

        key = f"{base_key}/call.ogg"
        await asyncio.to_thread(
            self._upload_file,
            self._mixed.path,
            key,
            "audio/ogg",
            {
                "call-id": _safe_metadata(self.job_id),
                "channel": _safe_metadata(self._channel()),
                "tenant-id": _safe_metadata(self.tenant_id or "unknown"),
                "mode": _safe_metadata(self.mode or "unknown"),
            },
        )

        metadata = {
            "schema_version": 2,
            "call_id": self.job_id,
            "tenant_id": self.tenant_id or None,
            "room": self.room_name,
            "channel": self._channel(),
            "mode": self.mode or None,
            "recording_mode": "mixed",
            "started_at": self.started_at.isoformat(),
            "ended_at": self.ended_at.isoformat(),
            "duration_ms": self._mixed.duration_ms,
            "call_duration_ms": int(
                (self.ended_at - self.started_at).total_seconds() * 1000
            ),
            "file": {
                "filename": "call.ogg",
                "s3_key": key,
                "duration_ms": self._mixed.duration_ms,
                "size_bytes": self._mixed.size_bytes,
            },
            "tracks": tracks,
            "s3": {
                "bucket": self._s3.bucket,
                "prefix": self._s3.prefix,
                "base_key": base_key,
            },
            "recorder": "livekit-hidden-participant",
        }
        metadata_key = f"{base_key}/metadata.json"
        await asyncio.to_thread(
            self._upload_json,
            metadata_key,
            metadata,
        )
        logger.info(
            "call recording uploaded room=%s job=%s file=call.ogg tracks=%d prefix=%s",
            self.room_name,
            self.job_id,
            len(tracks),
            base_key,
        )

        if not self._keep_local:
            shutil.rmtree(self._local_dir, ignore_errors=True)

    def _upload_file(
        self,
        path: Path,
        key: str,
        content_type: str,
        metadata: dict[str, str],
    ) -> None:
        self._s3_client.upload_file(
            str(path),
            self._s3.bucket,
            key,
            ExtraArgs={"ContentType": content_type, "Metadata": metadata},
        )

    def _upload_json(self, key: str, payload: dict[str, Any]) -> None:
        self._s3_client.put_object(
            Bucket=self._s3.bucket,
            Key=key,
            Body=json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8"),
            ContentType="application/json",
        )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def recording_enabled() -> bool:
    """Return whether S3 recording should be attempted for a new call."""
    return _env_bool("RECORDING_ENABLED", True)


def _safe_metadata(value: str) -> str:
    # S3 user metadata must be ASCII; normalize and cap the length.
    return _slug(value, max_len=200)


def _participant_kind_name(kind: int) -> str:
    mapping = {
        rtc.ParticipantKind.PARTICIPANT_KIND_STANDARD: "STANDARD",
        rtc.ParticipantKind.PARTICIPANT_KIND_AGENT: "AGENT",
        rtc.ParticipantKind.PARTICIPANT_KIND_SIP: "SIP",
        rtc.ParticipantKind.PARTICIPANT_KIND_CONNECTOR: "CONNECTOR",
        rtc.ParticipantKind.PARTICIPANT_KIND_EGRESS: "EGRESS",
        rtc.ParticipantKind.PARTICIPANT_KIND_INGRESS: "INGRESS",
    }
    return mapping.get(kind, f"UNKNOWN_{kind}")


def _track_source_name(source: int) -> str:
    try:
        return rtc.TrackSource.Name(source)
    except Exception:  # noqa: BLE001
        return f"UNKNOWN_{source}"


def _role_for_participant(kind: int) -> str:
    if kind == rtc.ParticipantKind.PARTICIPANT_KIND_AGENT:
        return "agent"
    if kind == rtc.ParticipantKind.PARTICIPANT_KIND_CONNECTOR:
        return "caller"
    if kind == rtc.ParticipantKind.PARTICIPANT_KIND_SIP:
        return "caller"
    if kind == rtc.ParticipantKind.PARTICIPANT_KIND_STANDARD:
        return "caller"
    return "participant"


# ---------------------------------------------------------------------------
# CLI for local testing / future standalone service
# ---------------------------------------------------------------------------


async def _run_cli(room_name: str, job_id: str) -> None:
    recorder = CallRecorder(room_name=room_name, job_id=job_id)
    await recorder.start()
    logger.info("recording room %s; press Ctrl+C to stop", room_name)
    try:
        await recorder._disconnected.wait()  # noqa: SLF001 - CLI only
    except asyncio.CancelledError:
        pass
    finally:
        await recorder.stop()


def main() -> None:
    parser = argparse.ArgumentParser(description="Record a LiveKit room to S3")
    parser.add_argument("--room", required=True, help="LiveKit room name")
    parser.add_argument(
        "--job-id",
        default=f"manual-{int(time.time())}-{uuid.uuid4().hex[:6]}",
        help="Recording identifier used in the S3 key",
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )
    try:
        asyncio.run(_run_cli(args.room, args.job_id))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
