# Record-and-forward salon calls (bridge mode)

This is the recording deployment: customers call the salon's existing number,
the call is forwarded to the EC2 box, the whole salon↔customer conversation is
recorded to S3, and the call is bridged to the salon owner's mobile. The salon
keeps using its normal phones; there is no AI voice in the conversation.

```
customer's phone
   │  dials the salon's usual number (unchanged)
   ▼
salon's carrier / PBX
   │  forward (always, busy, or no-answer) → your DID
   ▼
Plivo / Vobiz  ──SIP/TLS:5061──►  EC2 Elastic IP
                                    ├─ livekit-sip   (caller leg, kind=SIP)
                                    ├─ LiveKit room  salon-<tenant>-<random>
                                    │     ├─ hidden recorder ──► S3 call.ogg + metadata.json
                                    │     ├─ bridge agent (announcement only, no STT/LLM/TTS)
                                    │     └─ owner leg (CreateSIPParticipant via outbound trunk)
                                    └─ owner's mobile phone rings
```

## Why the owner is dialed *into* the room

LiveKit also offers a SIP `REFER` transfer, which hands the caller directly to
the owner's phone. That is simpler, but the caller leaves the LiveKit room at
the moment of transfer, so **the recording stops at the handoff** — exactly the
part you want to hear.

Bridge mode instead adds the owner as a second SIP participant:

```
caller (SIP) ─┐
              ├─ LiveKit room ── recorder ── S3
owner  (SIP) ─┘
```

Both legs stay in the room, so the recorder mixes the entire conversation. The
owner answers on a normal mobile phone and does not install anything.

## What each party experiences

| Party | Experience |
|---|---|
| Customer | Short announcement ("this call is recorded"), a few seconds of ringback, then the salon owner answers. |
| Salon owner | Their mobile rings. They answer and talk normally. No app, no headset, no change to their workflow. |
| Salon | Nothing changes at the counter or on the existing phone system. Forwarding can be turned off per line at any time. |
| You | `call.ogg` + `metadata.json` in S3, namespaced by tenant and call. |

If the EC2 box or the SIP bridge is down, the forwarded leg fails. Configure
the carrier's "forward on failure" / failover to the salon's own number if the
carrier supports it, or use the provider's ability to route directly to the
salon as a backup.

## 1. Telephony prerequisites

You need three things from a SIP provider that terminates calls to Indian
mobiles. The setup scripts work with Plivo and Vobiz; the same shape applies to
any provider that speaks SIP over TLS with digest auth.

1. **An inbound DID** — the number the salon's carrier forwards to. Point it at
   `sip.<your-domain>:5061` with TLS.
2. **An outbound trunk** — host, username, password, and an approved Indian
   caller ID (DID). This is what dials the owner's mobile.
3. **Provider-side recording consent** — if the provider records on its side,
   disable it. One recorder is enough, and you want the audio in your bucket.

### Plivo (example)

In the Plivo console:

1. Buy an Indian DID and attach it to a **SIP trunk**.
2. **Inbound**: set the trunk's origination URI to
   `sip:sip.<your-domain>:5061;transport=tls`, and create a credential
   username/password. Put the same values in:
   ```bash
   INBOUND_TRUNK_AUTH_USER=...
   INBOUND_TRUNK_AUTH_PASS=...
   ```
3. **Outbound**: copy the trunk's SIP domain (`sip.plivo.com`), credential
   username/password, and approved outbound caller ID:
   ```bash
   OUTBOUND_TRUNK_ADDRESS=sip.plivo.com
   OUTBOUND_TRUNK_USERNAME=...
   OUTBOUND_TRUNK_PASSWORD=...
   OUTBOUND_TRUNK_FROM_NUMBER=+91XXXXXXXXXX
   OUTBOUND_TRUNK_DESTINATION_COUNTRY=IN
   ```
4. Ask the provider to confirm that the caller ID is enabled for outbound
   termination to Indian mobiles. An unverified caller ID is the most common
   reason a call rings once and drops.

### Vobiz (example)

Same fields, with Vobiz's SIP host (for example `sip.vobiz.ai`, or the regional
host shown in their console), the trunk credentials, and the Vobiz DID that is
approved as the outbound caller ID. Vobiz's inbound trunk points at the same
`sip.<domain>:5061;transport=tls` URI.

## 2. Point the salon's number at the bridge

Keep the salon's existing number and let the carrier/PBX forward it. This is
the least disruptive option and requires no change at the salon.

| Option | How | Notes |
|---|---|---|
| **Recommended** — forwarding | Salon's carrier forwards calls to the SIP DID (always, busy, or no-answer). | Test conditional forwarding first. The salon can revert instantly. |
| New number | Publish the DID as the salon's number. | No carrier forwarding, but customers must learn a new number. |
| PBX trunk | The salon's PBX sends the call to the DID over SIP. | Best audio and caller-ID preservation if the salon already has an IP PBX. |

The number the customer dials is what the salon's carrier sends to you. Put the
**inbound DID** (not the salon's public number) in that tenant's
`phone_numbers` list — the dispatch rule matches on the number the carrier
actually sends in the INVITE.

Example tenant:

```json
{
  "id": "glow-salon",
  "name": "Glow Salon",
  "phone_numbers": ["+911140001111"],
  "owner_phone": "+919876511111",
  "bridge_enabled": true,
  "recording_enabled": true,
  "transfer_phone": "+919876511111"
}
```

`owner_phone` is the number that rings. `transfer_phone` is the fallback when
`owner_phone` is empty (the original field, still used by the AI prompt in
`CALL_MODE=ai`). Set `bridge_enabled: false` on a tenant to keep the AI
assistant for that salon while everyone else is bridged.

## 3. Configure `.env`

```bash
MULTI_TENANT=1
CALL_MODE=bridge
TENANTS_FILE=tenants/tenants.json

# Outbound trunk (owner leg). bootstrap.sh creates it and writes runtime.env.
OUTBOUND_TRUNK_NAME=salon-owner-outbound
OUTBOUND_TRUNK_ADDRESS=sip.plivo.com
OUTBOUND_TRUNK_USERNAME=...
OUTBOUND_TRUNK_PASSWORD=...
OUTBOUND_TRUNK_FROM_NUMBER=+91XXXXXXXXXX
OUTBOUND_TRUNK_DESTINATION_COUNTRY=IN
OUTBOUND_TRUNK_TRANSPORT=tls
OUTBOUND_TRUNK_MEDIA_ENCRYPTION=allow

# The agent resolves this name to the trunk id on the first call.
SIP_OUTBOUND_TRUNK_NAME=salon-owner-outbound

# Consent announcement and timeouts.
BRIDGE_ANNOUNCEMENT_ENABLED=true
BRIDGE_RING_TIMEOUT_SECONDS=35
BRIDGE_PLAY_DIALTONE=true
BRIDGE_MAX_CALL_SECONDS=0

# Inbound hardening (same credentials configured on the Plivo/Vobiz trunk).
INBOUND_TRUNK_AUTH_USER=...
INBOUND_TRUNK_AUTH_PASS=...
```

Leave `SIP_OUTBOUND_TRUNK_ID` empty unless you want to pin the trunk by id and
skip the name lookup.

`bootstrap.sh` then:

1. writes `CALL_MODE`, trunk name/id, caller ID, and bridge settings into
   `runtime.env` so systemd sees them;
2. generates `assets/bridge-announcement.wav` with the configured Gemini voice
   (cached, so the caller hears it instantly and no TTS call is made);
3. creates the outbound trunk with `setup-outbound-trunk.py --upsert`;
4. creates the per-tenant inbound trunks/dispatch rules with
   `setup-tenants.py --reset --cleanup-legacy`;
5. restarts `voice-agent`.

## 4. Deploy and verify

```bash
python check_s3.py                 # bucket + write permission
.venv/bin/python deploy/aws/deploy.sh
```

If the domain or certificate is not set up yet, follow
[`README.md`](README.md) §3 first. Nothing can call you over TLS with a
self-signed certificate.

Verify the pieces before placing a real call:

```bash
# On the EC2 box or locally with LIVEKIT_* set:
.venv/bin/python sip/scripts/setup-outbound-trunk.py --dry-run
.venv/bin/python sip/scripts/setup-tenants.py --dry-run

ssh -i deploy/aws/voice-agent-sip.pem ubuntu@<ip>
sudo journalctl -u voice-agent -f
```

Place a test call to the salon's forwarded number. Expected log sequence:

```
starting bridge call for tenant=glow-salon name=Glow Salon room=salon-glow-salon-...
bridge call starting tenant=glow-salon room=... destination=********1111
call recorder joined room=...                 # recorder is in the room first
dialing owner tenant=glow-salon destination=********1111 room=...
owner answered tenant=glow-salon room=... identity=owner-... sip_call_id=SCL_...
... (conversation)
bridge call ended tenant=glow-salon room=...
call recording uploaded room=... file=call.ogg tracks=2 prefix=voice-recordings/glow-salon/sip/...
```

If the call connects but there is no recording, check `S3_BUCKET`, the
instance-profile policy, and `RECORDING_ENABLED`.

## 5. S3 layout and retention

```
voice-recordings/<tenant_id>/sip/<YYYY>/<MM>/<DD>/<room>/<job>/
    call.ogg          # caller + owner mixed, OGG/Opus, mono 48 kHz
    metadata.json     # schema v2: mode, timestamps, durations, track roles, S3 keys
```

`metadata.json` now includes `"mode": "bridge"`. The track list shows the
caller and owner legs, their start offsets, and any error. Recording starts
before the announcement and continues until either leg hangs up.

Recommended bucket controls:

- Block public access, SSE-KMS or SSE-S3, versioning optional.
- Lifecycle rule to expire recordings after the retention period your legal
  team approves (commonly 30–180 days for salon QA).
- Restrict read access to a small admin role; do not hand out the bucket to
  every staff member.
- If you need per-salon isolation, use one prefix per tenant (already the
  layout) and scoped IAM policies, or separate buckets for larger tenants.

You can apply a blanket retention rule from the deploy account:

```bash
aws s3api put-bucket-lifecycle-configuration \
  --bucket "$S3_BUCKET" \
  --lifecycle-configuration '{
    "Rules": [{
      "ID": "expire-voice-recordings-90d",
      "Filter": {"Prefix": "voice-recordings/"},
      "Status": "Enabled",
      "Expiration": {"Days": 90}
    }]
  }'
```

The AWS recorder only needs `s3:PutObject` on the prefix (see
`deploy/iam/s3-recording-policy.json`); nothing on the box can read or delete
recordings, which is intentional.

## 6. Consent and legal notes (India)

This is an engineering guide, not legal advice. Recording a phone call in India
engages the **DPDP Act 2023** and, depending on the context, interception and
privacy rules. Before going live:

- Keep the announcement enabled (`BRIDGE_ANNOUNCEMENT_ENABLED=true`). It plays
  before the owner's phone rings and before any conversation audio is useful.
- Publish a privacy notice that says calls are recorded, why, where they are
  stored, who can access them, and how long they are kept.
- Collect only what you need. The recording contains both parties; the caller
  may be a customer and the owner is an employee/agent.
- Use a short retention period, encrypt at rest, restrict access, and log
  access to recordings.
- Have the salon owner acknowledge the recording policy in writing as part of
  onboarding. The announcement covers the customer; the employer relationship
  covers the owner.
- If a caller objects, your process should be able to stop recording or end the
  call. Today that means disabling `recording_enabled` for the tenant or adding
  a DTMF opt-out route (a good next step).

## 7. Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| Caller hears the announcement, then silence and the call drops | Outbound trunk missing or the owner number is rejected | `journalctl -u voice-agent`, then `setup-outbound-trunk.py --dry-run`; check the caller ID is approved for outbound |
| Owner's phone never rings | `owner_phone` empty or wrong, or `SIP_OUTBOUND_TRUNK_NAME` does not match the trunk | Check tenant JSON and `setup-outbound-trunk.py` output; `SIP_OUTBOUND_TRUNK_ID` can bypass the name lookup |
| Owner answers but hears nothing / caller hears nothing | One-way audio, usually the outbound provider's SDP or codec | Confirm TLS + `OUTBOUND_TRUNK_MEDIA_ENCRYPTION=allow`; ask the provider to permit PCMU/PCMA and SDES |
| Call answers but there is no `call.ogg` | Recorder could not join or upload | Check `S3_BUCKET`, instance profile, `RECORDING_ENABLED`; look for `call recorder joined` in the log |
| Recording contains only the caller | Owner leg was not subscribed | Verify the owner participant has `kind=SIP` and `tracks=2` in the upload log; check `wait_until_answered` errors |
| `401`/`403` on INVITE | Inbound digest auth mismatch | Match `INBOUND_TRUNK_AUTH_USER/PASS` with the provider trunk credentials, then re-run `setup-tenants.py --reset` |
| INVITE never arrives | Provider points at the wrong host/port or the certificate is not trusted | `dig +short sip.<domain>`, `check-reachability.py`, and confirm a Let's Encrypt cert |
| Both legs join but the owner is silent for 1–2s | Recorder/announcement warmup | Increase `BRIDGE_RECORDER_START_TIMEOUT_SECONDS`; the announcement normally covers this |
| Call stays open after the owner hangs up | Owner leg event missed | The bridge ends on `participant_disconnected` for the `owner-` identity; check the owner's identity in the log |
| `CALL_MODE=bridge` but the AI answers | `bridge_enabled` is false for the tenant, or `CALL_MODE` is not in `runtime.env` | Check `systemctl show voice-agent -p Environment` and the tenant JSON |

## 8. Cost and sizing

| Load | Instance | Notes |
|---|---|---|
| 1–2 concurrent bridged calls | `t3.small` + swap | No STT/LLM/TTS, so CPU is mostly RTP and Opus encoding |
| 3–10 concurrent | `t3.medium` / `m7i-flex.large` | Watch CPU while the recorder mixes |
| 10+ concurrent | multiple boxes or move recording to Egress | One recorder per room; plan egress bandwidth |

Bridge mode is cheaper than AI mode because it makes no Deepgram, Gemini LLM, or
Gemini TTS calls. The variable costs are the SIP provider's inbound/outbound
minutes and S3 storage/egress. At 32 kbps Opus, one hour of audio is about
14 MB.

## 9. Deliberate limitations

- **No transcript.** This deployment records audio only. If you want searchable
  conversations, add a post-call batch transcription step (for example Deepgram
  prerecorded) after the recorder uploads `call.ogg`. That is a separate worker,
  not part of the call path, so it cannot affect the salon's call.
- **One owner per tenant.** For ring groups or multiple staff mobiles, dial them
  sequentially in `_run_bridge_call` or add a `owner_phones` list and ring the
  first that answers.
- **No mid-call control.** There is no dashboard or DTMF menu yet. The bridge is
  intentionally "announce, dial, record".
- **Caller ID to the owner** is the outbound trunk's approved DID, not the
  customer's number, unless the provider supports passing it through. That is a
  provider/compliance setting.
