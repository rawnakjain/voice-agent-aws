# Self-hosted WhatsApp calling over SIP (no LiveKit Cloud)

This is the fully self-hosted path: Meta sends a **SIP INVITE over TLS** straight
to your machine, `livekit-sip` terminates SRTP, and the caller lands in a LiveKit
room as `PARTICIPANT_KIND_SIP`. No WAVoice, no webhook, no Cloudflare tunnel, no
LiveKit Cloud.

```
WhatsApp caller → Meta SIP gateway ──TLS:5061──► livekit-sip ──► LiveKit room
                              └──SDES/SRTP UDP 10000-10020──┘        │
                                                          agent.py (voice-agent)
```

## Why two stages

| Stage | What it proves | Needs |
|---|---|---|
| 1. Softphone | TLS, SDES/SRTP, trunk, dispatch, room, agent, recording | nothing external |
| 2. WhatsApp | Meta interop | inbound 5061/TCP + UDP range, public cert, DNS |

Stage 1 exercises the same media path Meta uses. Do not flip the Meta number
until Stage 1 passes.

Verified on this machine: TLS INVITE to `:5061` returns `200 OK` with
`m=audio ... RTP/SAVP` and `a=crypto:1 AES_CM_128_HMAC_SHA1_80`, the room is
created, and the `voice-agent` worker joins as `sip_<caller>` and speaks the
greeting.

## Stage 1 — softphone on your LAN

```bash
cd sip
cp .env.example .env          # defaults to your LAN IP; adjust if needed
./scripts/gen-selfsigned.sh
docker compose up -d
docker compose ps
docker compose logs -f sip    # expect "starting sip server" / TLS listener
```

Create the trunk + dispatch rule (once, or after `--reset`):

```bash
cd ..    # repo root, so the venv and scripts resolve
.venv/bin/python sip/scripts/setup-trunk.py --reset
```

For multiple salons, use the tenant-aware provisioning instead. It creates one
inbound trunk and one dispatch rule per salon, with `tenant_id` metadata and a
`salon-<tenant_id>-` room prefix:

```bash
.venv/bin/python sip/scripts/setup-tenants.py --reset --cleanup-legacy
```

See [`MULTI_TENANT.md`](../MULTI_TENANT.md) for the registry format and
migration notes.

Start the agent against the local server:

```bash
LIVEKIT_URL=ws://127.0.0.1:7880 \
LIVEKIT_API_KEY=devkey LIVEKIT_API_SECRET=secret \
RECORDING_ENABLED=false \
.venv/bin/python agent.py dev
```

`RECORDING_ENABLED=false` keeps S3 out of the loop; drop it to test the recorder
too.

### Softphone setup (Linphone / Zoiper)

- Account: any user, e.g. `test@<SIP_HOSTNAME>` (the trunk accepts `*`)
- Proxy/domain: `<SIP_HOSTNAME>:5061` from `sip/.env`
- Transport: **TLS**
- Media encryption: **SRTP** (SDES)
- Codec: **PCMU** or **PCMA** (LiveKit SIP's defaults; Opus also works)
- Self-signed cert: accept the untrusted certificate for this test

Call `sip:test@sip.local`. Expected: agent answers with the greeting, you get a
two-way conversation, `docker compose logs sip` shows the INVITE and a room, and
`journalctl`/terminal shows `user:` / `assistant:` turns.

If you hear the agent but it cannot hear you, the SDP address is wrong: set
`PUBLIC_IP` to the address the phone can reach (LAN IP for Stage 1).

## Stage 2 — real WhatsApp call, still local

1. **Router**: forward `5061/tcp` and `10000-10020/udp` to this machine's LAN IP
   (`10.105.68.171`). If the Jio router is locked down, use AWS instead.
2. **DNS**: A record `sip.example.com` → your public IPv4 (`157.48.240.116`).
3. **Cert** (Meta rejects self-signed):

   ```bash
   cd sip
   sudo LETSENCRYPT_EMAIL=you@example.com ./scripts/get-cert.sh --http
   docker compose restart sip
   ```

4. **Env**: set `SIP_HOSTNAME=sip.example.com` and `PUBLIC_IP=157.48.240.116`,
   then `docker compose up -d`.
5. **Reachability** from real external nodes:

   ```bash
   .venv/bin/python sip/scripts/check-reachability.py 157.48.240.116 5061
   ```

   All nodes must be OK before touching Meta.
6. **Meta**, dry run first:

   ```bash
   .venv/bin/python sip/scripts/enable-meta-sip.py \
     --host sip.example.com --port 5061
   ```

   Then cut over the **test number**:

   ```bash
   .venv/bin/python sip/scripts/enable-meta-sip.py \
     --apply --host sip.example.com --port 5061 --srtp SDES
   ```

   Meta's field for codec additions is `calling.audio.additional_codecs`; the
   script sends `PCMA,PCMU` because Opus is always offered but LiveKit SIP's
   default negotiation is PCMU/PCMA.

7. Call the WhatsApp test number from a phone that is an approved recipient.

## Revert

```bash
.venv/bin/python sip/scripts/enable-meta-sip.py --disable --apply
```

`calling.sip.status=DISABLED` restores Graph-API calling, so WAVoice works
again. The SIP server config is retained, so re-enabling is one call.

## Troubleshooting

| Symptom | Cause |
|---|---|
| `sip` container exits at boot | cert files missing/unreadable; check `docker compose logs sip` |
| INVITE never arrives | cert hostname mismatch, 5061 not forwarded, or Meta app not in Live mode |
| Softphone cannot connect on the LAN | host firewall must allow 5060/tcp+udp, 5061/tcp, 10000-10020/udp |
| INVITE arrives, no audio | `PUBLIC_IP`/`media_nat_1_to_1_ip` wrong, or UDP range not forwarded |
| Answer is `RTP/AVP`, no `a=crypto` | SRTP was set only on the trunk; this livekit-sip build reads it from the **dispatch rule** — `setup-trunk.py` sets both |
| One-way audio | NAT 1:1 IP advertises the wrong interface |
| Call answers but agent silent | worker not registered as `voice-agent`, or dispatch rule missing `room_config.agents` |
| `enable-meta-sip.py` 400 on `srtp_key_exchange_protocol` | wrong enum value; rerun without `--srtp` and set it from WhatsApp Manager |

## Notes

- `agent.py` needs no changes for SIP: it already subscribes to
  `PARTICIPANT_KIND_SIP`, and `_end_whatsapp_call()` exits early because there is
  no `CONNECTOR` participant. Hangup is a SIP BYE from Meta.
- LiveKit SIP's RTP range is narrowed to 20 ports for a small firewall footprint.
  Two concurrent calls use two ports, so this is plenty for testing.
- Do not expose `7880` or Redis publicly. Only 5061/TCP and the UDP range face
  the internet.
