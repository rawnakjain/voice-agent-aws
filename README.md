# LiveKit Voice Agent

A realtime voice agent built with [LiveKit Agents](https://docs.livekit.io/agents/).

| Stage | Provider | Model / setting |
| --- | --- | --- |
| VAD + turn detection | Silero | VAD, `turn_detection="vad"` |
| STT | Deepgram | `nova-3`, `multi` (55 languages) |
| LLM | Groq | `openai/gpt-oss-120b`, `reasoning_effort=low` |
| TTS | Gemini (Vertex AI) | `gemini-3.8-flash-lite-tts`, voice `Umbriel` |
| Transport | LiveKit Cloud | WebRTC room |
| Inbound calls | WhatsApp Business Calling API | WAVoice CLI → LiveKit WhatsApp Connector → room |

## Language behavior

The agent understands multilingual callers but **speaks Hinglish by default**:
a natural, casual Hindi-English mix rather than formal Hindi. It does not mirror
the caller's language automatically. If someone speaks English or Gujarati
without asking for a language change, the agent understands them and replies in
Hinglish.

It switches spoken language only when the caller explicitly asks, for example:

- `speak in Gujarati` / `Gujarati ma bolo` / `ગુજરાતીમાં બોલો`
- `speak English` / `English mein baat karo` / `अंग्रेज़ी में बोलो`
- `Hindi mein bolo` to switch to pure Hindi
- `Hinglish mein bolo` to switch back to Hinglish

After an explicit request, the agent keeps using that language until the caller
asks to switch again. Asking *whether* it can speak a language does not trigger
a switch; it answers in Hinglish first. The cached opening greeting is Hinglish
too.

STT uses Deepgram Nova-3 `language=multi`, which supports Hindi, Gujarati,
English, and 52 other languages with mid-conversation code-switching. TTS is
Gemini 3.8 Flash-Lite, which auto-detects the language of the reply text and
supports Hindi and Gujarati. Hinglish is written with Hindi words in Devanagari
and English words in Latin script so the TTS pronounces both naturally.

## Multi-tenant salon mode

The agent is now tenant-aware. A call is mapped to one salon before the prompt,
voice, greeting, booking tools, or recording path is selected. Each salon has
its own services, staff, hours, policies, phone number, and optional booking
backend. Unknown tenants fail closed rather than answering as another salon.

The local registry is `tenants/tenants.json`. For self-hosted AWS, set
`MULTI_TENANT=1` to create one inbound trunk and dispatch rule per salon:

```bash
MULTI_TENANT=1 DOMAIN=sip.raunakjain.tech EMAIL=you@example.com \
  ./deploy/aws/deploy.sh
```

See [MULTI_TENANT.md](MULTI_TENANT.md) for the architecture critique, tenant
schema, onboarding steps, migration plan, and the remaining production work
(control plane, real booking adapter, tenant-scoped secrets, observability,
and evaluation).

## Files

| File | Purpose |
| --- | --- |
| `agent.py` | Thin LiveKit CLI entrypoint; implementation lives in `salon_agent/` |
| `salon_agent/` | Tenant-aware package: config, prompts, tools, backends, runtime, recording |
| `tenants/tenants.json` | Local/dev salon registry (one demo salon) |
| `tenants/tenants.example.json` | Tenant onboarding template |
| `recorder.py` | Backward-compatible import shim for `salon_agent/recording.py` |
| `check_s3.py` | Verifies S3 bucket, credentials, and write permission |
| `main.py` | Thin launcher so `python main.py dev` also works |
| `check_setup.py` | Tests LiveKit, Deepgram, Groq and Gemini TTS credentials |
| `whatsapp_meta.py` | Meta-side diagnostics, webhook subscription, and calling enablement |
| `wavoice.sh` | Wrapper for `uvx wavoice livekit setup/dev/doctor` |
| `MULTI_TENANT.md` | **Multi-salon architecture, critique, onboarding, and production gaps** |
| `WHATSAPP_SETUP.md` | **Full WhatsApp runbook:** architecture, Meta setup, webhooks, debugging |
| `RECORDING.md` | **Call recording runbook:** S3 setup, IAM, architecture, troubleshooting |
| `.env` | Real credentials (tracked only because this repo is private) |
| `.env.example` | Template with placeholders |

## 1. Prerequisites

- Python 3.10+ (tested on 3.13)
- `uv` (or use `pip`); WAVoice is fetched on demand with `uvx`
- A LiveKit Cloud project and its **API secret**
- A GCP project with the Vertex AI API enabled and an authenticated `gcloud`
- *(optional, for WhatsApp calling)* a **LiveKit Cloud** project, plus a Meta app
  with WhatsApp Cloud API and a System User token (see §7)

## 2. Fill in `.env`

The LiveKit secret is intentionally empty — copy it from
**LiveKit Cloud → Project settings → Keys**:

```dotenv
LIVEKIT_API_SECRET=...
```

Then confirm the GCP project:

```dotenv
GOOGLE_CLOUD_PROJECT=magnetic-alloy-448111-e7   # ai-photo-service
GOOGLE_CLOUD_LOCATION=global                    # 3.8 TTS is global-only
```

> `unque-photo-services` is **not accessible** to `p.raunak@unque.me`
> (`serviceusage.services.list` is denied), so requests to it return 403.
> Use `magnetic-alloy-448111-e7`, where the account has `roles/owner` and
> `roles/aiplatform.user` and the Vertex AI API is enabled.

> **About the TTS model.** The default is `gemini-3.8-flash-lite-tts`, the
> recommended replacement for `gemini-3.1-flash-tts-preview` (see the
> [migration guide](https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/text-to-speech/migration-guide)).
> Tested against `magnetic-alloy-448111-e7` on the **global** endpoint:
>
> | Model | Result |
> | --- | --- |
> | `gemini-3.8-flash-lite-tts` | ✅ works (default) |
> | `gemini-3.8-flash-tts` | ✅ works |
> | `gemini-2.5-flash-tts` | ✅ works (`us-central1` or `global`) |
> | `gemini-2.5-pro-tts` | ✅ works (`us-central1` or `global`) |
> | `gemini-3.1-flash-tts-preview` | ✅ works (`us-central1` or `global`) |
>
> The 3.8 models are **global-only** and reject `temperature`, `topP`, `topK`,
> `candidateCount`, and `systemInstruction`. They also read style from
> `speech_metadata.style` rather than text prepended to the prompt.
> `salon_agent/providers.py` handles both details: `build_tts()` forces
> `location=global`, and `_Gemini38TTS` adds the `role: "user"` field that
> LiveKit 1.8's Google plugin
> omits when it sends per-part styles. Without that field Vertex returns
> `400 Please use a valid role: user, model`.
>
> Style directions now go through `GEMINI_TTS_INSTRUCTIONS`, which the plugin
> forwards as `speech_metadata.style`. Do not put directions in the spoken text;
> the 3.8 models read the transcript verbatim.

## 3. Authenticate Google Cloud (for Gemini TTS)

The agent uses **Vertex AI with Application Default Credentials**, not an API key:

```bash
gcloud config set project magnetic-alloy-448111-e7
gcloud services enable aiplatform.googleapis.com
gcloud auth application-default login
```

Verify the ADC token works:

```bash
gcloud auth application-default print-access-token | head -c 20
```

If you prefer the Gemini Developer API instead, set
`GOOGLE_GENAI_USE_VERTEXAI=false` and provide a real `GOOGLE_API_KEY`
(Gemini keys start with `AIza`).

## 4. Install

```bash
uv sync
```

Or with an existing virtualenv:

```bash
uv pip install "livekit-agents[silero,turn-detector]~=1.8" \
  livekit-plugins-deepgram~=1.8 livekit-plugins-groq~=1.8 \
  livekit-plugins-google~=1.8 livekit-api~=1.2 httpx python-dotenv
```

WhatsApp calling needs no extra Python packages: `./wavoice.sh` runs the
[WAVoice](https://github.com/amitbhakt/wavoice) CLI in its own `uvx` environment.

## 5. Verify credentials

```bash
python check_setup.py
```

Expected: `4/4 checks passed`. This makes a tiny Gemini TTS request, so it also
proves the Vertex AI model name and location are valid. For WhatsApp, run
`./wavoice.sh doctor` after §7.2.

## 6. Run

```bash
python agent.py console   # talk to the agent locally (mic + speakers)
python agent.py dev       # connect to LiveKit Cloud (dev mode)
python agent.py start     # production mode
```

> `dev` mode prints a deprecation notice: the Python CLI no longer does
> in-process hot reload. Install the LiveKit CLI
> (`curl -sSL https://get.livekit.io/cli | bash`) and use `lk agent dev` if you
> want reload-on-save. Otherwise `python agent.py start` is equivalent for
> running the worker.

With the agent running, open the LiveKit Cloud dashboard:

- **Agents → Console** to talk to the agent in the browser, or
- [Agents Playground](https://agents-playground.livekit.io) with your LiveKit URL.

`AGENT_NAME` is set to `voice-agent` in `.env.example` (and in the current
`.env`). Keep it — WAVoice dispatches WhatsApp calls by name. For console or
playground use you can still talk to it directly; only new rooms need an
explicit dispatch when the agent is named.

Keep `LIVEKIT_AGENT_NAME` (read by WAVoice) equal to `AGENT_NAME`; `agent.py`
falls back to `LIVEKIT_AGENT_NAME` if `AGENT_NAME` is unset.

## 6.1 Call recording to AWS S3

Every call handled by the agent is recorded audio-only by a hidden LiveKit
participant and uploaded to your own S3 bucket. This works for both WhatsApp
(`CONNECTOR`) and normal phone/SIP (`SIP`) callers.

```bash
python check_s3.py       # verify bucket + write permission
python agent.py dev      # recording starts automatically
```

Each call is saved as one mixed `call.ogg` file plus a `metadata.json` manifest.
LiveKit Egress and LiveKit Cloud recordings are not used. See
[`RECORDING.md`](RECORDING.md) for the architecture, IAM policy, S3 layout, and
troubleshooting.

### Record-and-forward bridge (`CALL_MODE=bridge`)

To record real salon phone calls and forward them to the owner's mobile without
changing the salon's workflow, set `CALL_MODE=bridge`. The agent skips
STT/LLM/TTS entirely, plays a short recording announcement, dials the owner into
the same LiveKit room through an outbound SIP trunk, and the recorder captures
both legs until either side hangs up. See
[`deploy/aws/RECORDING_BRIDGE.md`](deploy/aws/RECORDING_BRIDGE.md) for the
Plivo/Vobiz trunk setup, call-forwarding model, consent, and S3 retention.

## 7. WhatsApp AI calling (WAVoice)

> **Full runbook:** [`WHATSAPP_SETUP.md`](WHATSAPP_SETUP.md). It covers the
> architecture, every Meta ID and dashboard step, the three webhook tiers, the
> WAVoice internals, a symptom → cause → fix debugging table, and production
> deployment. Read that file alone if you are setting this up again.

WhatsApp calling is handled by [WAVoice](https://github.com/amitbhakt/wavoice),
a small CLI that wraps LiveKit's **WhatsApp Connector**. It discovers your WABA
and phone number IDs, enables voice calling, starts a Cloudflare quick tunnel,
and registers Meta's phone/WABA webhooks. The app-level `calls,messages`
subscription is added by `whatsapp_meta.py configure` — WAVoice 0.4.2 does not
configure it. No WhatsApp server runs in this repo — only the agent worker.

```
WhatsApp caller → Meta webhook → WAVoice (tunnel + webhook relay)
                                      │ AcceptWhatsAppCall
                                      ▼
                         LiveKit WhatsApp Connector → room → agent.py
```

### 7.1 Prerequisites

1. A **Meta app** with the WhatsApp product added.
2. A **System User access token** with both `whatsapp_business_messaging` and
   `whatsapp_business_management`. Tokens expire; use a long-lived system-user
   token.
3. A **WhatsApp Business phone number** (Meta's free test number works). Set
   business **call hours**; calls outside them are not delivered.
4. A **LiveKit Cloud** project (`LIVEKIT_URL`, `LIVEKIT_API_KEY`,
   `LIVEKIT_API_SECRET` in `.env`). Connectors are not available self-hosted.
5. `uv` installed — `uvx` fetches WAVoice (Python 3.12+) automatically.

### 7.2 One-time setup

```bash
./wavoice.sh setup
# equivalent: uvx wavoice livekit setup
```

The wizard reads your LiveKit credentials from `.env`, then asks for:

- the Meta System User token,
- the Meta App Secret (Meta App → Settings → Basic),
- an ingress method: **1** = Cloudflare quick tunnel (local testing), **2** =
  your own public HTTPS URL.

It attempts to enable calling and writes these to `.env` (preserving your other
lines). If the summary shows `WhatsApp Business Number: Unknown`, the token
could not discover the account — see §7.2.1.

```dotenv
WHATSAPP_TOKEN=...
WHATSAPP_PHONE_NUMBER_ID=...
WHATSAPP_WABA_ID=...
WHATSAPP_APP_SECRET=...
# Leave empty to use the Cloudflare quick tunnel.
PUBLIC_URL=
```

Answer **No** to "start the server now" and run the two processes separately.

### 7.2.1 If setup cannot find your number

`uvx wavoice livekit setup` discovers the WABA from
`debug_token.granular_scopes[].target_ids`. System-user tokens commonly return
no targets, so setup may leave the `WHATSAPP_PHONE_NUMBER_ID` /
`WHATSAPP_WABA_ID` keys out of `.env` (it only writes non-empty values) and
skips enabling calling and webhooks. Its “Calling status: ENABLED” line is
printed unconditionally — check the real state with:

```bash
python whatsapp_meta.py status
```

If `Phone number ID` / `WABA ID` are empty:

1. **App Dashboard → WhatsApp → API Setup**: copy the numeric **Phone number
   ID** and **WhatsApp Business Account ID**. If there is no number, add a
   Cloud API number (or the test number) first. The WhatsApp Business app on a
   phone is not a Cloud API number.
2. **Business Settings → Users → System Users** → your system user → **Add
   Assets** → **WhatsApp Accounts** → assign the WABA (Full control). Without
   this, the token cannot see or configure the number.
3. Add both IDs to `.env`:
   ```dotenv
   WHATSAPP_PHONE_NUMBER_ID=123456789012345
   WHATSAPP_WABA_ID=987654321098765
   ```
   > Re-running `./wavoice.sh setup` can leave these lines missing if discovery
   > fails again. Re-check `.env` afterwards. See
   > [`WHATSAPP_SETUP.md` §6.4](WHATSAPP_SETUP.md#64-wavoice-livekit-setup--what-it-does).
4. Calling cannot be enabled until the app is subscribed to the `calls` webhook
   field and to the WABA (Meta error `138018`). Start the bridge first, copy the
   `Webhook: https://.../webhook` URL it prints, then run:
   ```bash
   python whatsapp_meta.py configure --webhook-url https://.../webhook
   ```
   This subscribes the app to `calls,messages`, subscribes the WABA, sets the
   phone/WABA callback overrides, and enables calling. Re-run it whenever the
   quick-tunnel URL changes (or use a permanent `PUBLIC_URL`).
5. Re-check:
   ```bash
   python whatsapp_meta.py status
   ```
   You want `calling is ENABLED` plus `app webhook subscriptions include calls`.

Meta also requires a **daily messaging limit of 2,000+ unique recipients**
before calling can be enabled (error `138015`); a brand-new number at
250/1,000 must scale up first. A credit line/payment method on the WhatsApp
Business Account is required for calling.

### 7.3 Run

Terminal 1 — the voice agent:

```bash
python agent.py dev
```

Terminal 2 — the WhatsApp bridge:

```bash
./wavoice.sh dev
# equivalent:
# uvx wavoice livekit dev --agent-name voice-agent --no-agent
```

`--no-agent` is important: without it WAVoice also launches its own bundled test
agent. The wrapper forwards an exported `AGENT_NAME` as `--agent-name`;
otherwise WAVoice uses `LIVEKIT_AGENT_NAME` from `.env` (`voice-agent` here).

If you had to set the IDs manually (§7.2.1), copy the `Webhook: ...` URL printed
by the bridge and run the one-time Meta configuration in a third terminal:

```bash
python whatsapp_meta.py configure --webhook-url https://.../webhook
```

Now call your WhatsApp Business number. On every start WAVoice re-points Meta's
phone/WABA webhooks at the current tunnel URL, so a new `trycloudflare.com` URL
per restart is fine. Re-run `whatsapp_meta.py configure` when you want the
app-level callback URL updated too.

### 7.4 Diagnostics and production

```bash
./wavoice.sh doctor          # LiveKit credentials + connectivity
./wavoice.sh dev --public-url https://voice.example.com
```

`uvx wavoice livekit start` is an alias for `dev`. With `--public-url` (or
`PUBLIC_URL` in `.env`) WAVoice skips the tunnel; point that hostname at port
`8000` on the machine running the bridge. Pass `--port 8080` if 8000 is taken.

### 7.5 Notes

- **Inbound only.** Business-initiated calls need Meta's call-permission flow
  and a different handshake; WAVoice's LiveKit path does not implement it.
- **LiveKit Cloud required.** The connector terminates WhatsApp's WebRTC media;
  the bridge and agent can run anywhere.
- **Dispatch is by name.** If the agent worker is not registered as
  `voice-agent` (or `LIVEKIT_AGENT_NAME`), the call connects but nobody answers.
  `agent.py` includes `CONNECTOR` participants in `room_io` so the caller is
  heard, and hangs up the WhatsApp leg if the agent ends the call first.
- **Telemetry.** WAVoice sends anonymous usage stats by default. `.env` sets
  `WAVOICE_TELEMETRY=false`; you can also add `--no-telemetry` to any command.
- WhatsApp has no carrier voicemail, so declined/ignored calls end with a
  `terminate` webhook instead of an answering machine.
- WAVoice uses Meta's official Cloud API; unofficial WhatsApp Web bridges cannot
  receive voice calls and risk a ban.

## Configuration reference

| Variable | Default | Notes |
| --- | --- | --- |
| `DEEPGRAM_MODEL` | `nova-3` | `nova-2`, `flux-general-en` also work |
| `DEEPGRAM_LANGUAGE` | `multi` | Nova-3 multilingual, 55 languages incl. Hindi, Gujarati, English |
| `GROQ_MODEL` | `openai/gpt-oss-120b` | `openai/gpt-oss-20b` is faster |
| `GROQ_REASONING_EFFORT` | `low` | `low` keeps voice latency down |
| `GEMINI_TTS_MODEL` | `gemini-3.8-flash-lite-tts` | `gemini-3.8-flash-tts`, `gemini-2.5-flash-tts`, `gemini-2.5-pro-tts`, `gemini-3.1-flash-tts-preview` |
| `GEMINI_TTS_VOICE` | `Umbriel` | Any of the 30 Gemini voices |
| `GEMINI_TTS_INSTRUCTIONS` | language-neutral | Style sent as `speech_metadata.style` (3.8) / prompt prefix (2.5, 3.1) |
| `GREETING_TEXT` | `Hi! बताइए, how can I help you?` | Opening line (Hinglish); also used for the cached-greeting transcript |
| `GREETING_AUDIO_PATH` | `assets/greeting.wav` | Pre-synthesized greeting; missing file falls back to live TTS |
| `GREETING_DELAY_SECONDS` | `1.5` | Pause before the greeting so the SIP audio path is ready |
| `GOOGLE_CLOUD_LOCATION` | `global` | Required for 3.8 TTS; 2.5/3.1 also work on `global` |
| `GOOGLE_GENAI_USE_VERTEXAI` | `true` | `false` = Developer API key mode (2.5/3.1 only) |
| `AGENT_NAME` | `voice-agent` | Worker registration name; must match `LIVEKIT_AGENT_NAME` |
| `LIVEKIT_AGENT_NAME` | `voice-agent` | Name WAVoice dispatches WhatsApp calls to |

### Call recording (`.env`)

| Variable | Default | Notes |
| --- | --- | --- |
| `RECORDING_ENABLED` | `true` | Start the hidden S3 recorder for each call |
| `S3_REGION` | `us-east-1` | AWS region of the bucket |
| `S3_BUCKET` | — | Bucket name only, no console URL |
| `S3_PREFIX` | `voice-recordings/` | Key prefix for all call audio |
| `S3_ACCESS_KEY_ID` | — | IAM access key; use an IAM role on EC2 instead |
| `S3_SECRET_ACCESS_KEY` | — | IAM secret; never log or commit |
| `S3_ENDPOINT_URL` | empty | Only for S3-compatible stores |
| `S3_FORCE_PATH_STYLE` | `false` | `true` for MinIO |
| `RECORDING_OPUS_BITRATE` | `32000` | Opus bitrate per track |
| `RECORDING_DIR` | `/tmp/livekit-recordings` | Local staging before upload |
| `RECORDING_KEEP_LOCAL` | `false` | Keep staging files after upload |

### WhatsApp calling (WAVoice, `.env`)

| Variable | Notes |
| --- | --- |
| `WHATSAPP_TOKEN` | System-user token with messaging + management scopes (written by setup) |
| `WHATSAPP_PHONE_NUMBER_ID` | Auto-discovered by setup |
| `WHATSAPP_WABA_ID` | Auto-discovered; used for the WABA webhook subscription |
| `WHATSAPP_APP_SECRET` | Verifies `X-Hub-Signature-256` on webhooks |
| `WHATSAPP_WEBHOOK_VERIFY_TOKEN` | Handshake token; keep stable across restarts |
| `PUBLIC_URL` | Permanent HTTPS ingress; empty = Cloudflare quick tunnel |
| `LIVEKIT_AGENT_NAME` | Agent name dispatched by WAVoice |
| `WAVOICE_TELEMETRY` | `false` opts out of anonymous usage stats |

## Troubleshooting

**`Reauthentication is needed. Please run gcloud auth application-default login`**
Your ADC refresh token expired. Run the login command again (step 3). This is
separate from `gcloud auth login`.

**`403 PERMISSION_DENIED` / `aiplatform.endpoints.predict`**
You are pointing at a GCP project the account cannot use. Confirm with
`gcloud projects list`; this project should be the one where
`gcloud projects get-iam-policy <project> --flatten="bindings[].members"
--filter="bindings.members:<you>"` shows `roles/aiplatform.user`. Here that is
`magnetic-alloy-448111-e7`.

**`400 Please use a valid role: user, model`**
The LiveKit 1.8 Google plugin sends per-part `speech_metadata.style` without a
`role` field, which Gemini 3.8 rejects. `salon_agent/providers.py` fixes this in
`_Gemini38TTS` by adding `role: "user"` before the request leaves the client.
If you see this after upgrading `livekit-plugins-google`, check that the plugin
still routes its styled request through `client.aio.models.generate_content_stream`
and that `build_tts()` still returns `_Gemini38TTS`.

**`404 ... gemini-3.8-flash-lite-tts was not found`**
The 3.8 TTS models are served from the **global** endpoint only. Set
`GOOGLE_CLOUD_LOCATION=global` (the agent also forces this automatically for
3.8 models) and make sure the model is enabled in `magnetic-alloy-448111-e7`.

**Agent starts but never joins a room**
This agent is registered under `AGENT_NAME` (`voice-agent`). A named worker only
receives explicit dispatches: use that name in the Agent Console/Playground, or
make sure WAVoice dispatches the same name.

**High latency on first reply**
Gemini TTS is not a streaming model: audio is generated per sentence. Keep
`GROQ_REASONING_EFFORT=low`, and consider `openai/gpt-oss-20b` for faster turns.

**`401` from Groq**
Regenerate the key at <https://console.groq.com/keys>.

**WhatsApp says "This business isn't accepting calls"**
Calling is not actually enabled on the number. Run
`python whatsapp_meta.py status`; if it does not say `calling is ENABLED`,
follow §7.2.1 (set the numeric phone/WABA IDs, assign the WABA to the system
user, then run `whatsapp_meta.py configure`). Common causes: `138018` (app not
subscribed to the `calls` field/WABA), `138015` (messaging limit below 2,000),
or a number that is still on the WhatsApp Business app instead of Cloud API.

**Setup printed `WhatsApp Business Number: Unknown`**
WAVoice could not discover the WABA/phone ID (its “ENABLED” line is hardcoded).
Follow §7.2.1, then re-run `python whatsapp_meta.py status`.

**WhatsApp call rings, then "not answered"**
Run `./wavoice.sh doctor` first. Then check the bridge logs: a `401/403` means an
expired/invalid `WHATSAPP_TOKEN` or a missing scope; `Invalid parameter` usually
means calling is not enabled on the number or the phone number ID is stale. Also
confirm `LIVEKIT_URL` is a LiveKit Cloud project and that the business call
hours include the current time.

**The agent doesn't answer WhatsApp calls**
The bridge accepted the call but no worker picked it up. Confirm
`python agent.py dev` is running and that `AGENT_NAME` / `LIVEKIT_AGENT_NAME`
both equal the name WAVoice dispatches (`voice-agent`). Start the agent before
the bridge so the worker is online when the call arrives.

**WAVoice launched a second agent / duplicate responses**
`--no-agent` was omitted. Use `./wavoice.sh dev`, or add `--no-agent` to
`uvx wavoice livekit dev`.

**Webhook verification fails (403)**
Keep `WHATSAPP_WEBHOOK_VERIFY_TOKEN` stable in `.env`; WAVoice re-registers
Meta's phone/WABA webhooks at startup with that value. A wrong
`WHATSAPP_APP_SECRET` also makes Meta-signed POSTs fail (WAVoice enforces the
HMAC when the secret is set).

**A call ended but the agent kept running**
WAVoice disconnects on Meta's `terminate` webhook. If the agent itself ends the
call, `agent.py` calls `DisconnectWhatsAppCall` (`BUSINESS_INITIATED`) during
shutdown. Otherwise LiveKit cleans the connector up ~30 s after a user hangup.

**Port already in use**
WAVoice defaults to `8000`. Pass `--port 8080` (or any free port); the tunnel
and Meta webhook registration follow the chosen port.

**The tunnel URL changes on every restart**
Expected with the Cloudflare quick tunnel. WAVoice re-points the webhooks each
time. For production, set `PUBLIC_URL` or pass
`--public-url https://voice.example.com` so the URL is permanent.
