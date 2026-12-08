# Multi-tenant salon architecture

This document explains how the voice agent was refactored for a salon
management company that runs many salons, and what still needs to be built
before it is a production multi-tenant product.

## 1. Critique of the original structure

The original code was a good single-tenant prototype, but almost every layer
assumed one salon:

| Area | Original assumption | Risk with many salons |
| --- | --- | --- |
| Tenant identity | None | The agent cannot tell which salon answered the call |
| Prompt | One global Hinglish prompt | Every salon gets the same name, services, hours, and policies |
| Phone routing | One inbound trunk with `numbers=["*"]` | Any dialed number reaches the same agent and the same configuration |
| Greeting | One global `assets/greeting.wav` | Every salon hears the same opening line and voice |
| Recording | One global S3 prefix | Recordings from different salons are mixed together |
| Booking | No booking tools at all | The agent can only chat; it cannot actually book, reschedule, or cancel |
| Secrets | One global `.env` | One salon's calendar/API credentials could be used for another salon |
| Deployment | One EC2 instance, one config | Onboarding a salon means editing and redeploying the whole service |
| Language | Prompt-only global behavior | No per-call language state; no per-tenant default language |
| Observability | Room/job logs only | No tenant dimension in logs, metrics, recordings, or errors |
| Tests | None for tenant behavior | A routing or prompt regression is only found on a live call |

The biggest structural problem was not the voice pipeline. It was the missing
**tenant boundary**. In a multi-tenant product, the tenant must be resolved
before any prompt, greeting, voice, recording path, tool, or credential is
selected.

## 2. Target architecture

```
                         ┌─────────────────────────────────────┐
                         │ Salon management platform (control)  │
                         │ tenants, numbers, services, staff,   │
                         │ hours, policies, bookings, billing   │
                         └──────────────┬──────────────────────┘
                                        │ API / webhooks
                                        ▼
┌──────────────┐    TLS/SIP    ┌──────────────────────┐
│ Meta / carrier│ ────────────▶│ livekit-sip          │
│ phone number  │              │ inbound trunk + rule │
└──────────────┘              └──────────┬───────────┘
                                         │ room metadata:
                                         │ {"tenant_id": "..."}
                                         ▼
                              ┌────────────────────────┐
                              │ LiveKit room            │
                              │ salon-<tenant_id>-...   │
                              └──────────┬─────────────┘
                                         │ agent dispatch
                                         ▼
                              ┌────────────────────────┐
                              │ voice-agent worker(s)   │
                              │ resolve tenant          │
                              │ tenant prompt + voice   │
                              │ tenant booking backend  │
                              │ tenant recording prefix │
                              └──────────┬─────────────┘
                                         │
                    ┌────────────────────┼────────────────────┐
                    ▼                    ▼                    ▼
              salon API            S3 recordings        logs/metrics
              (tenant-scoped)      <tenant_id>/...      tenant_id field
```

The important design rule is **fail closed**: if a call cannot be mapped to
exactly one tenant, the agent should not guess. It should log the failure and
reject the call (or route it to a human fallback), never answer as another
salon.

## 3. New code structure

```
agent.py                     # thin compatibility launcher for LiveKit CLI
salon_agent/
  config.py                  # env-backed settings and paths
  tenants.py                 # TenantConfig, registry, validation, resolution
  prompts.py                 # tenant context + language policy + greeting
  providers.py               # Deepgram, Groq, Gemini TTS factories
  backends.py                # booking backend interface + mock/HTTP adapters
  assistant.py               # SalonAssistant + function tools
  runtime.py                 # AgentServer, per-call wiring, recording, shutdown
  recording.py               # hidden recorder, tenant-aware S3 keys
recorder.py                  # backward-compatible recorder import shim
tenants/
  tenants.json               # local/dev registry (one demo salon)
  tenants.example.json       # onboarding template
sip/scripts/
  setup-trunk.py             # legacy single-tenant provisioning
  setup-tenants.py           # one trunk + dispatch rule per salon
  make-greeting.py           # global or per-tenant cached greetings
tests/
  test_tenants.py            # routing, prompt, and mock-booking tests
MULTI_TENANT.md              # this document
```

`agent.py` stays at the repository root because existing deploy scripts and
the LiveKit CLI invoke `python agent.py start`. It now only re-exports the
package entrypoint, so old commands keep working.

## 4. Tenant model

The local registry is `tenants/tenants.json`. A tenant looks like this:

```json
{
  "id": "glow-salon-bandra",
  "name": "Glow Salon Bandra",
  "phone_numbers": ["+919876543210"],
  "timezone": "Asia/Kolkata",
  "default_language": "hinglish",
  "supported_languages": ["hinglish", "hindi", "english", "gujarati"],
  "greeting": "Hi! बताइए, how can I help you?",
  "voice": "Umbriel",
  "business_hours": {
    "mon": [["10:00", "20:00"]],
    "sun": []
  },
  "services": [
    {
      "id": "haircut",
      "name": "Haircut",
      "duration_minutes": 45,
      "price_inr": 800
    }
  ],
  "staff": [
    {
      "id": "priya",
      "name": "Priya",
      "service_ids": ["haircut"]
    }
  ],
  "booking": {
    "provider": "mock"
  },
  "transfer_phone": "+919999999999",
  "recording_enabled": true,
  "policies": {
    "cancellation": "Free cancellation up to 4 hours before the appointment."
  }
}
```

Validation happens at load time:

- tenant ids must be unique and URL/room-safe;
- phone numbers cannot map to two tenants;
- service ids must be unique;
- staff can only reference existing services;
- the default language is always included in the supported languages.

For production, replace the JSON file with a tenant API or database read. Keep
the same dataclasses so the agent code does not change.

## 5. Per-call flow

1. Meta/carrier sends a SIP call to `sip.<domain>:5061`.
2. `livekit-sip` matches the salon's inbound trunk.
3. The dispatch rule creates a room named `salon-<tenant_id>-<random>` and sets
   both room metadata and agent dispatch metadata to
   `{"tenant_id": "<tenant_id>", "tenant_name": "..."}`.
4. `runtime.voice_agent` resolves the tenant from, in order:
   - job metadata;
   - room metadata;
   - the `salon-<tenant_id>-` room prefix;
   - the dialed phone number in SIP participant attributes;
   - `DEFAULT_TENANT_ID`, if explicitly configured;
   - the only tenant, if the registry has exactly one.
5. The agent builds the tenant prompt, voice, greeting, backend, and recording
   path. Unknown tenants raise `TenantResolutionError`.
6. Tools call the tenant's booking backend. The backend must scope every read
   and write by `tenant_id`.
7. Recordings upload under
   `S3_PREFIX/<tenant_id>/<channel>/<date>/<room>/<job>/`.
8. Shutdown closes the backend and finalizes the recording.

## 6. Onboarding a salon

### Local/dev

1. Copy `tenants/tenants.example.json` to `tenants/tenants.json` and edit it.
2. Run the tests:

   ```bash
   python -m unittest discover -s tests -v
   ```

3. Preview the LiveKit resources:

   ```bash
   .venv/bin/python sip/scripts/setup-tenants.py --dry-run
   ```

4. Start LiveKit locally and provision the trunks:

   ```bash
   .venv/bin/python sip/scripts/setup-tenants.py --reset
   ```

### AWS / self-hosted

1. Add the salon to `tenants/tenants.json` with its exact dialed number.
2. Set `MULTI_TENANT=1` in `.env`.
3. Deploy:

   ```bash
   DOMAIN=sip.raunakjain.tech EMAIL=yedoglapanhai@gmail.com \
     ./deploy/aws/deploy.sh
   ```

   The bootstrap step will:
   - generate missing per-tenant greetings;
   - create one inbound trunk and one dispatch rule per salon;
   - delete the legacy `whatsapp-sip` wildcard trunk;
   - restart the agent.

4. Generate or refresh a tenant greeting:

   ```bash
   .venv/bin/python sip/scripts/make-greeting.py --tenant glow-salon-bandra --force
   ```

5. Point the salon's number at the SIP trunk and place a test call.

> `MULTI_TENANT=0` keeps the old single-tenant wildcard trunk. That is useful
> while migrating, but it must not be used once two salons share the service.

## 7. What this refactor already fixes

- Tenant identity is resolved before the session starts.
- Prompt, greeting, voice, timezone, services, staff, and policies are
  tenant-specific.
- Booking tools are real interfaces, not prompt hallucination.
- Every tool is bound to one tenant and one backend.
- Recordings are namespaced by tenant.
- Unknown calls fail closed instead of answering as the wrong salon.
- Per-tenant cached greetings can be generated independently.
- The old `agent.py`, `main.py`, `check_setup.py`, and `recorder.py` imports
  still work.
- Unit tests cover routing, validation, prompts, and booking lifecycle.

## 8. What still needs improvement

### 8.1 Replace the static registry with a control plane

The JSON file is fine for development, but a salon management company needs a
database or API as the source of truth. Recommended:

- `tenants` table: id, name, timezone, default language, status;
- `tenant_phone_numbers` table: E.164 number, provider, trunk id;
- `tenant_services`, `tenant_staff`, `tenant_hours`;
- `tenant_integrations`: provider, secret reference, config version;
- `tenant_config_versions`: immutable snapshots for rollback and audit.

The agent should fetch a tenant snapshot at call start with a short cache, and
record the config version in the call metadata.

### 8.2 Build the real booking adapter

`MockSalonBackend` is only for development. Implement the real adapter against
the salon platform's API and make it:

- **tenant-scoped**: never accept a tenant id from the model;
- **idempotent**: use a stable key for create/reschedule/cancel;
- **transactional**: check availability and book in one server-side operation;
- **authoritative**: the platform, not the LLM, decides slots and prices;
- **observable**: log request id, tenant id, booking id, and latency;
- **resilient**: retries, timeouts, and a clear "try again / human callback"
  path.

Do not let the model invent a booking id. Confirm bookings only after the API
returns a confirmed record.

### 8.3 Make language state explicit

The current language policy is prompt-enforced. That passes the current tests
but is not a hard guarantee. Add a small per-call state machine:

- `active_language` starts at the tenant default;
- an explicit request changes it;
- every reply is checked or generated with that state;
- capability questions do not change it;
- log the state transitions for evaluation.

This also makes it possible to add a tenant-specific default (for example a
Gujarati-first salon) without rewriting the prompt.

### 8.4 Separate control plane and data plane deployments

Do not deploy one EC2 instance per salon. Run a shared worker fleet and route
calls by tenant metadata. Keep the control plane (salon data, onboarding,
billing) independent of the data plane (SIP, LiveKit, workers). This lets you:

- scale workers horizontally;
- deploy during business hours without dropping calls;
- roll back one tenant's config without redeploying the fleet;
- run canary tenants on a new model or prompt.

### 8.5 Harden tenant isolation and secrets

- Store per-tenant API credentials in AWS Secrets Manager or SSM Parameter
  Store, not in tenant JSON or `.env`.
- Use one S3 prefix per tenant and, if required, one KMS key per tenant.
- Add tenant id to every log line, metric, trace, transcript, and recording.
- Enforce authorization on the control-plane API; a salon must only see its own
  calls and bookings.
- Add retention and deletion jobs per tenant.
- Never let model output choose a tenant, backend URL, or credential.

### 8.6 Add real observability

Track at minimum:

- calls started, answered, failed, and abandoned by tenant;
- tenant-resolution failures;
- tool latency and error rate by tool and tenant;
- booking conversion rate and no-show/cancel rate;
- greeting first-audio latency;
- recording upload success and duration;
- LLM/TTS/STT cost per call and per tenant.

Use structured logs with `tenant_id`, `room`, `job_id`, and `config_version`.
Add dashboards and alerts per tenant, not just per instance.

### 8.7 Improve telephony routing

For production, prefer one exact inbound number per salon, or a shared number
with an IVR/DTMF salon selector. Avoid wildcard trunks when more than one salon
is active. Also consider:

- digest auth or Meta IP allow-listing on the SIP trunk;
- a dedicated SIP domain and certificate per environment;
- number portability and carrier failover;
- a human transfer/callback path when the agent cannot help.

### 8.8 Add evaluation and regression tests

Add tests for:

- every routing source (metadata, room prefix, phone, default);
- unknown tenant fails closed;
- prompt snapshots per tenant;
- tool contract tests against a fake salon API;
- booking idempotency and double-booking prevention;
- language switching and persistence;
- greeting audio existence and duration;
- load/concurrency behavior with many simultaneous calls.

Run a small evaluation set of real call transcripts per tenant before rollout.

### 8.9 Fix the remaining single-tenant assumptions

- The greeting cache still has a global fallback. That is intentional, but
  production should require a tenant greeting or explicitly allow fallback.
- The recorder is still a hidden participant. It is simple and self-hosted, but
  it adds a second RTC join per call; evaluate LiveKit Egress or a dedicated
  recorder service at scale.
- Redis is intentionally non-persistent. After an instance stop/start, rerun
  `setup-tenants.py --reset` or redeploy.
- The agent still uses one process-wide model configuration. Per-tenant model
  selection is possible but should be added deliberately with cost controls.

## 9. Production checklist

- [ ] Every salon has an exact E.164 number and a unique tenant id.
- [ ] `MULTI_TENANT=1` and the legacy wildcard trunk is deleted.
- [ ] Tenant registry is loaded from the control plane, not a hand-edited JSON.
- [ ] Per-tenant credentials are in Secrets Manager/SSM.
- [ ] Booking adapter is idempotent and tenant-scoped.
- [ ] Recordings are tenant-prefixed and retention is configured.
- [ ] Logs/metrics include `tenant_id` and `config_version`.
- [ ] Unknown tenant calls fail closed and alert.
- [ ] Tenant-specific greetings exist or fallback is explicitly allowed.
- [ ] Tests cover routing, tools, language state, and double booking.
- [ ] A human callback/transfer path exists for unsupported requests.
- [ ] SIP exposure is restricted to Meta/carrier ranges or protected by digest.

## 10. Migration from the current single-tenant AWS deployment

The current live AWS path uses `setup-trunk.py` with a wildcard number. To move
to multi-tenant safely:

1. Keep `MULTI_TENANT=0` until the new code is deployed and tested.
2. Add the real salon number(s) to `tenants/tenants.json`.
3. Deploy with `MULTI_TENANT=1`; bootstrap creates per-tenant trunks and removes
   the legacy wildcard trunk.
4. Verify the dispatch metadata and room prefix in LiveKit logs.
5. Place a test call per salon and confirm the greeting, language, services, and
   recording prefix.
6. Only then point production numbers at the new trunks.

If a call still reaches the old wildcard trunk, the agent will fall back to the
single tenant only when the registry has exactly one tenant. With multiple
tenants it fails closed, which is the safe behavior.
