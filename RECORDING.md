# Call recording to AWS S3

This project records **audio only** for every call handled by the agent and
stores it in **your own AWS S3 bucket**. It does not use LiveKit Egress, LiveKit
Cloud recordings, or LiveKit Cloud storage.

## Architecture

```text
WhatsApp caller ─┐
                 ├─ LiveKit room ─┬─ agent.py
SIP/mobile caller┘                └─ hidden recorder participant
                                      ├─ call.ogg (caller + agent mixed)
                                      └─ metadata.json
                                            ↓
                                         AWS S3
```

The recorder subscribes to both the caller and agent audio tracks and mixes them
live with LiveKit's `AudioMixer`, so you get one playable file instead of two
separate files.

The recorder is a separate participant, not part of the STT/LLM/TTS pipeline.
It works the same way for:

| Caller type | LiveKit participant kind |
| --- | --- |
| WhatsApp | `CONNECTOR` |
| Normal phone / SIM | `SIP` |
| Browser or test client | `STANDARD` |

The agent is `AGENT`. The recorder joins as a **hidden** participant with
`can_publish=False`, so it does not appear to other participants and does not
interfere with `RoomIO`.

## Why not LiveKit Egress?

On LiveKit Cloud, Egress is billed by egress/transcode minutes. It also ties the
recording path to a LiveKit Cloud service, which does not carry over to a
self-hosted LiveKit deployment.

The hidden recorder uses only ordinary LiveKit participant APIs and writes
directly to S3. The same code will work against a self-hosted LiveKit server
later.

The agent is started with `record=False`, so LiveKit Cloud Agent Insights does
not upload a second copy.

## What gets stored

```text
s3://<bucket>/<prefix>/
  whatsapp/2026/10/22/wa-call-<id>/<job-id>/
    call.ogg
    metadata.json
  sip/2026/10/22/<room-name>/<job-id>/
    call.ogg
    metadata.json
  webrtc/...
```

- Format: **OGG/Opus**, mono, 48 kHz.
- One mixed file, `call.ogg`, contains both caller and agent audio.
- `metadata.json` records the room, channel, participants, track IDs, recording
  duration, file size, and S3 key.
- No database is required for the first version. Add one later if you need fast
  search/list views.

Example metadata:

```json
{
  "schema_version": 2,
  "call_id": "AJ_5fP4WC77eMKq",
  "room": "demo-_+917378272751_W7343y3EB3DB",
  "channel": "sip",
  "recording_mode": "mixed",
  "started_at": "2026-10-22T15:51:00+00:00",
  "ended_at": "2026-10-22T15:52:11+00:00",
  "duration_ms": 71000,
  "call_duration_ms": 71000,
  "file": {
    "filename": "call.ogg",
    "s3_key": "voice-recordings/<tenant_id>/sip/2026/10/22/.../call.ogg",
    "duration_ms": 71000,
    "size_bytes": 280000
  },
  "tracks": [
    {
      "participant_identity": "sip_+917378272751",
      "participant_kind": "SIP",
      "role": "caller",
      "track_sid": "TR_...",
      "offset_ms": 0
    },
    {
      "participant_identity": "agent-...",
      "participant_kind": "AGENT",
      "role": "agent",
      "track_sid": "TR_...",
      "offset_ms": 1200
    }
  ],
  "recorder": "livekit-hidden-participant"
}
```

## AWS setup

### 1. Bucket

- Create a private S3 bucket.
- Block all public access.
- Enable default encryption (SSE-S3 is enough to start).
- Use a region close to the agent, for example `ap-southeast-2`.

### 2. IAM permissions

Create a dedicated IAM user or role for the recorder. Do not use root
credentials.

Minimum policy for the recorder prefix:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": [
        "s3:PutObject",
        "s3:GetObject",
        "s3:AbortMultipartUpload",
        "s3:ListMultipartUploadParts"
      ],
      "Resource": "arn:aws:s3:::YOUR_BUCKET/voice-recordings/*"
    },
    {
      "Effect": "Allow",
      "Action": "s3:ListBucket",
      "Resource": "arn:aws:s3:::YOUR_BUCKET"
    },
    {
      "Effect": "Allow",
      "Action": "s3:DeleteObject",
      "Resource": "arn:aws:s3:::YOUR_BUCKET/voice-recordings/_healthcheck/*"
    }
  ]
}
```

Replace `YOUR_BUCKET`. If you use a different `S3_PREFIX`, update the resource
path too.

If the agent runs on EC2, attach an IAM role with this policy instead of putting
access keys in `.env`. Boto3 will use the instance role automatically.

### 3. Configuration

Add to `.env`:

```dotenv
RECORDING_ENABLED=true
S3_REGION=ap-southeast-2
S3_BUCKET=your-private-bucket
S3_PREFIX=voice-recordings/
S3_ACCESS_KEY_ID=...
S3_SECRET_ACCESS_KEY=...

# Leave blank for AWS S3.
S3_ENDPOINT_URL=
S3_FORCE_PATH_STYLE=false

RECORDING_OPUS_BITRATE=32000
RECORDING_DIR=/tmp/livekit-recordings
RECORDING_KEEP_LOCAL=false
```

`S3_BUCKET` must be the **bucket name only**, not the S3 console URL. For
example:

```text
unque-voice-recording-dev
```

not:

```text
https://s3.console.aws.amazon.com/s3/buckets/unque-voice-recording-dev?region=...
```

`salon_agent/recording.py` normalizes common `s3://` and console URL forms, but
the plain bucket name is best.

## Verify S3 access

```bash
python check_s3.py
```

Expected:

```text
head_bucket: ok
put_object: ok
get_object: ok
delete_object: ok
S3 recording configuration is ready.
```

If `put_object` returns `AccessDenied`, attach the IAM policy above to the
principal that owns `S3_ACCESS_KEY_ID`. The user in the error message must have
`s3:PutObject` on:

```text
arn:aws:s3:::<bucket>/<prefix>*
```

## Run and verify a recording

1. Start the agent:

   ```bash
   python agent.py dev
   ```

2. Start WAVoice for WhatsApp, if needed:

   ```bash
   ./wavoice.sh dev
   ```

3. Call the WhatsApp number or the normal phone number.
4. Hang up.
5. Check the S3 prefix. You should see:

   ```text
   <prefix>/<channel>/<date>/<room>/<job-id>/call.ogg
   <prefix>/<channel>/<date>/<room>/<job-id>/metadata.json
   ```

6. The agent log should contain:

   ```text
   call recorder joined room=...
   recording track room=... participant=... kind=SIP role=caller
   recording track room=... participant=... kind=AGENT role=agent
   call recording uploaded room=... job=... file=call.ogg tracks=2
   ```

## Troubleshooting

**`put_object: FAIL (AccessDenied)`**

The IAM principal is missing `s3:PutObject` for the recorder prefix. Attach the
policy above. `head_bucket` succeeding only proves `s3:ListBucket`; it does not
prove write access.

**`Invalid bucket name "s3/buckets/..."`**

`S3_BUCKET` contains a console URL instead of a bucket name. Set it to the
plain name, for example `unque-voice-recording-dev`.

**`recording is enabled but missing S3 configuration`**

One of `S3_BUCKET`, `S3_ACCESS_KEY_ID`, or `S3_SECRET_ACCESS_KEY` is empty.
Run `python check_s3.py` for a direct diagnostic.

**`call.ogg` is missing one side of the conversation**

The recorder joined after that track was unpublished, or it was not subscribed.
Check the `recording track ...` log lines. For normal phone calls, the caller
should be `kind=SIP`; for WhatsApp, `kind=CONNECTOR`; the agent should appear as
`kind=AGENT`. The mixed file only contains tracks that were subscribed while the
recorder was in the room.

**The agent stops hearing the caller after enabling recording**

The hidden recorder should not be selected by `RoomIO`. Check that the token
grants include `hidden=True` and `can_publish=False`. If needed, set
`participant_identity` in `room_io.RoomOptions` to the caller identity.

**Uploads fail at call end**

The call still completes; the error is logged and local files are kept under
`/tmp/livekit-recordings` unless `RECORDING_KEEP_LOCAL=false` removed them.
Check the S3 policy, bucket region, and network access. For recovery, set
`RECORDING_KEEP_LOCAL=true` and upload manually.

**Recordings are missing entirely**

- `RECORDING_ENABLED=false` in `.env`.
- `CallRecorder.start()` failed; search the agent log for
  `failed to start call recorder`.
- The call was not dispatched to this agent worker.

## Moving to self-hosted LiveKit

The recorder does not depend on LiveKit Cloud. When you move:

1. Change `LIVEKIT_URL`, `LIVEKIT_API_KEY`, and `LIVEKIT_API_SECRET`.
2. Keep the same S3 configuration.
3. Run the recorder against the new LiveKit server.

The WhatsApp Connector and WAVoice bridge are Cloud-only and will need a
different ingress path when you self-host. The SIP/PSTN path will move to your
own LiveKit SIP service. The recorder itself does not need to change.

For production, move the recorder out of the agent process into a standalone
service triggered by the LiveKit `room_started` webhook. That ensures calls are
recorded even if the agent fails to join. The `CallRecorder` class in
`salon_agent/recording.py` is already usable from such a service. In
multi-tenant mode, pass `tenant_id` so the object key is
`<prefix>/<tenant_id>/<channel>/...` and recordings from different salons never
share a prefix.

## Compliance

Call recording is regulated in many jurisdictions. Announce recording and obtain
consent where required before starting. For calls that require consent, start
the recorder only after the caller acknowledges the disclosure. Also check
WhatsApp/Meta and telephony-provider policies for your use case.
