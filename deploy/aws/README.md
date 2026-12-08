# AWS deployment (self-hosted LiveKit SIP)

```
WhatsApp ──TLS:5061──► EC2 Elastic IP
                         ├─ livekit-sip (host net, 5061 + UDP 10000-10020, SDES/SRTP)
                         ├─ livekit-server (127.0.0.1:7880)
                         ├─ redis (127.0.0.1:6379)
                         └─ voice-agent (systemd, ws://127.0.0.1:7880)
                              └─ S3 recordings via instance profile
```

No LiveKit Cloud, no WAVoice, no webhook, no Caddy. Meta talks SIP directly.

## 0. One-time credentials

### AWS deploy key (console)

1. Sign in to the AWS account that owns `unque-voice-recording-dev`.
2. **IAM → Users → Create user**.
3. Name `voice-agent-deploy`, **do not** enable console access.
4. **Attach policies directly → AdministratorAccess** (temporary; scope down
   after the first successful deploy).
5. Create the user → open it → **Security credentials → Access keys →
   Create access key → CLI**.
6. Copy the access key ID and secret, then locally:

   ```bash
   export PATH="$HOME/.local/bin:$PATH"
   aws configure
   # region: ap-southeast-2
   ```

   The CLI was installed at `~/.local/bin/aws` (no sudo).

### Vertex TTS key

`gcloud` is signed in but the token expired. Re-auth, then the key is created
for you:

```bash
~/google-cloud-sdk/bin/gcloud auth login
```

## 1. Provision the box

```bash
cd ~/PycharmProjects/Live-Kit-Voice-Agent
.venv/bin/python deploy/aws/provision.py
```

Creates the key pair, security group, IAM role, Ubuntu 24.04 `t3.medium`, and an
Elastic IP. It writes `deploy/aws/state.json` and prints the SSH command.

Security group ingress is deliberately tiny:

| port | source | purpose |
|---|---|---|
| 22/tcp | your current IP | SSH |
| 80/tcp | 0.0.0.0/0 | Let's Encrypt HTTP-01 |
| 5061/tcp | 0.0.0.0/0 | Meta SIP TLS |
| 10000-10020/udp | 0.0.0.0/0 | SRTP media |

## 2. First deploy (no domain needed)

```bash
.venv/bin/python deploy/aws/deploy.sh
```

This installs Docker if cloud-init has not finished, builds the venv, starts the
three containers, creates the inbound trunk + dispatch rule, and starts the
agent unit. Because no domain is set, it uses the Elastic IP and a self-signed
certificate.

Check it:

```bash
ssh -i deploy/aws/voice-agent-sip.pem ubuntu@<ip>
sudo docker ps
sudo systemctl status voice-agent --no-pager
sudo docker logs --tail=50 $(sudo docker ps -qf name=sip)
```

At this point the SIP stack answers TLS on `5061`, but Meta cannot use it yet
(self-signed cert).

## 3. Domain + real certificate

1. Buy a domain, add an **A record** `sip.<domain>` → the Elastic IP.
2. Wait for `dig +short sip.<domain>` to return the IP.
3. Re-run:

   ```bash
   DOMAIN=sip.<domain> EMAIL=you@example.com .venv/bin/python deploy/aws/deploy.sh
   ```

Bootstrap requests a Let's Encrypt cert over HTTP-01, installs a renewal deploy
hook, rewrites `sip/.env` to use the hostname, and restarts the SIP container.

Verify from outside:

```bash
.venv/bin/python sip/scripts/check-reachability.py <elastic-ip> 5061
```

All probe nodes must be OK before touching Meta.

## 4. Flip the WhatsApp number to SIP

Dry run, then apply:

```bash
.venv/bin/python sip/scripts/enable-meta-sip.py --host sip.<domain> --port 5061
.venv/bin/python sip/scripts/enable-meta-sip.py --apply --host sip.<domain> --port 5061 --srtp SDES
```

Then call the test number. Revert with:

```bash
.venv/bin/python sip/scripts/enable-meta-sip.py --disable --apply
```

## Multi-tenant salon mode

The default deployment is still the single-tenant wildcard trunk. To serve
multiple salons:

1. Add each salon to `tenants/tenants.json` with its exact E.164 dialed number.
2. Set `MULTI_TENANT=1` in `.env`.
3. Redeploy:

   ```bash
   MULTI_TENANT=1 DOMAIN=sip.<domain> EMAIL=you@example.com \
     .venv/bin/python deploy/aws/deploy.sh
   ```

Bootstrap then:

- generates missing per-tenant greetings in `assets/greetings/<tenant_id>.wav`;
- runs `sip/scripts/setup-tenants.py --reset --cleanup-legacy`;
- creates one inbound trunk and one dispatch rule per salon;
- sets dispatch/room metadata to `{"tenant_id": "<id>"}`;
- uses the room prefix `salon-<tenant_id>-`;
- restarts the agent.

The agent resolves the tenant before building the prompt, voice, tools, or
recording path. Calls that cannot be mapped to one tenant fail closed. See
[`MULTI_TENANT.md`](../../MULTI_TENANT.md) for the full design and migration
plan.

To regenerate one salon's cached greeting:

```bash
ssh -i deploy/aws/voice-agent-sip.pem ubuntu@<ip>
sudo -u voiceagent /opt/livekit-voice-agent/.venv/bin/python \
  /opt/livekit-voice-agent/sip/scripts/make-greeting.py \
  --tenant <tenant_id> --force
```

Recordings are always namespaced by tenant after this refactor:
`voice-recordings/<tenant_id>/<channel>/<date>/<room>/<job>/`.

## Record-and-forward (bridge) mode

The default deployment answers with the AI assistant. If the goal is only to
record real salon calls and forward them to the owner's mobile, set
`CALL_MODE=bridge`:

```
customer → salon's existing number → carrier forward → Plivo/Vobiz DID
        → livekit-sip → room ── recorder → S3
                            └─ owner leg (outbound trunk → owner's mobile)
```

Bridge mode uses no STT/LLM/TTS on the call. It plays a cached consent
announcement, dials `owner_phone` into the same room through an outbound SIP
trunk, and keeps both legs in the room so the recorder captures the whole
conversation. A SIP `REFER` transfer is deliberately not used because it stops
the recording at the handoff.

Provisioning is automatic in `bootstrap.sh`: it creates the outbound trunk from
`OUTBOUND_TRUNK_*` and the consent WAV, then reuses the per-tenant inbound
trunks. See **[`RECORDING_BRIDGE.md`](RECORDING_BRIDGE.md)** for Plivo/Vobiz
setup, forwarding options, consent/retention, and the troubleshooting table.

Quick check:

```bash
CALL_MODE=bridge .venv/bin/python sip/scripts/setup-outbound-trunk.py --dry-run
CALL_MODE=bridge .venv/bin/python sip/scripts/setup-tenants.py --dry-run
```

## Cost

The deploy account here is on the AWS **Free plan**, which rejects `t3.medium`
(`InvalidParameterCombination: not eligible for Free Tier`). This deployment uses
**`t3.small` + 2 GB swap** (about **$20–24/month** with the public IPv4 and 30 GB
gp3). It runs one call comfortably (~800 MB RAM free after a call); upgrade the
account to a paid plan for `t3.medium` before expecting concurrency.
`m7i-flex.large` (8 GB) is also free-tier-eligible if you need headroom without
upgrading.

## Current deployment (verified)

- Account `531689205235`, region `ap-southeast-2`, instance `i-0a1843a0001cf3783`
- Elastic IP `3.104.18.210`, `t3.small`, Let's Encrypt cert for
  `sip.raunakjain.tech` (renews via `certbot.timer`)
- Public TLS `OPTIONS` returns `200 OK`; INVITE returns `RTP/SAVP` with
  `a=crypto:AES_CM_128_HMAC_SHA1_80`
- Agent joins as `sip_alice`, plays the cached greeting in about one second,
  closes on BYE
- Recorder uploads `voice-recordings/<tenant_id>/sip/<date>/<room>/<job>/call.ogg` + metadata
- SSH is restricted to `157.48.0.0/16` (Jio rotates the source IP; the initial
  `/32` missed). If SSH stops working, update that rule or add SSM Session
  Manager.

## Notes

- `deploy/aws/bootstrap.sh` is idempotent: rerunning it keeps the generated
  LiveKit keys, the venv, and the certificates. It now restarts
  `voice-agent.service` after syncing, so code changes actually take effect.
- The first deploy pre-synthesizes the Hinglish `assets/greeting.wav` with the
  configured Gemini voice and keeps it across deploys. To regenerate after
  changing `GREETING_TEXT`, `GEMINI_TTS_MODEL`, or `GEMINI_TTS_VOICE`:
  `ssh ... 'sudo rm /opt/livekit-voice-agent/assets/greeting.wav'` then redeploy.
- `DEEPGRAM_LANGUAGE=multi` keeps STT multilingual (Hindi, Gujarati, English,
  code-switching). The LLM prompt controls the *spoken* language: Hinglish by
  default, switching only on an explicit caller request such as
  “speak in Gujarati” or “English mein baat karo”. The TTS instructions are
  language-neutral so Gemini follows the reply text instead of forcing Hindi.
- `GREETING_DELAY_SECONDS` defaults to `1.5`. SIP calls can join the room before
  the caller's audio path is ready; the delay prevents the first greeting words
  from being clipped.
- The agent filters the SDK's per-second `ignoring byte stream with topic
  'lk.agent.session'` INFO line at the root logger; other RTC logs are kept.
- The agent runs as the `voiceagent` user with `EnvironmentFile` order
  `.env` then `runtime.env`, so the server's local LiveKit URL/keys win over the
  Cloud values in `.env`.
- `livekit-sip` authenticates to the SFU with the same `LIVEKIT_API_KEY` /
  `LIVEKIT_API_SECRET`; these are written into `sip/.env` by bootstrap and
  interpolated into the compose config. A mismatch shows up as
  `401 invalid API key` and a SIP `486` on INVITE.
- Recording uses the instance profile; no S3 keys on disk.
- `CALL_MODE=bridge` switches the agent to record-and-forward. The consent WAV
  is cached at `assets/bridge-announcement.wav`; delete it and redeploy after
  changing `BRIDGE_ANNOUNCEMENT_TEXT`. `bridge_enabled: false` on a tenant keeps
  the AI assistant for that salon.
- The old root-level `deploy/*.sh` scripts are the previous Cloud/WAVoice path
  and are not used here.
