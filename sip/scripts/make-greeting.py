#!/usr/bin/env python3
"""Pre-synthesize opening greetings.

The greeting is played from a local WAV so the caller hears it immediately
instead of waiting for the LLM and a cold TTS connection. Re-run this script
after changing a tenant's greeting text or voice.

    python sip/scripts/make-greeting.py                 # global greeting
    python sip/scripts/make-greeting.py --tenant glow-salon-demo
    python sip/scripts/make-greeting.py --all --force   # every tenant
    python sip/scripts/make-greeting.py --announcement  # bridge recording notice
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from salon_agent import config  # noqa: E402
from salon_agent.prompts import build_greeting  # noqa: E402
from salon_agent.providers import build_tts  # noqa: E402
from salon_agent.tenants import TenantConfig, TenantRegistry  # noqa: E402


async def _synthesize(output: Path, text: str, tenant: TenantConfig | None) -> None:
    tts = build_tts(tenant)
    tts.prewarm()

    async with tts.synthesize(text) as stream:
        frame = await stream.collect()

    wav = frame.to_wav_bytes()
    output.parent.mkdir(parents=True, exist_ok=True)
    tmp = output.with_name(f".{output.name}.tmp")
    tmp.write_bytes(wav)
    os.replace(tmp, output)

    print(
        f"wrote {output} ({len(wav)} bytes, {frame.duration:.2f}s, "
        f"{frame.sample_rate} Hz, {frame.num_channels} ch)"
    )


def _tenant_output(tenant: TenantConfig) -> Path:
    return config.ASSETS_DIR / "greetings" / f"{tenant.id}.wav"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--tenant",
        help="generate the greeting for one tenant id",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="generate greetings for every tenant in the registry",
    )
    parser.add_argument(
        "--announcement",
        action="store_true",
        help="generate the cached bridge recording announcement instead of a greeting",
    )
    parser.add_argument(
        "--output",
        default=None,
        help=f"destination WAV (default: {config.GREETING_AUDIO_PATH})",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="regenerate even if the output file already exists",
    )
    args = parser.parse_args()

    if args.tenant and args.all:
        parser.error("--tenant and --all are mutually exclusive")
    if args.announcement and (args.tenant or args.all):
        parser.error("--announcement cannot be combined with --tenant or --all")
    if args.output and args.all:
        parser.error("--output cannot be combined with --all")

    if args.announcement:
        jobs = [
            (
                Path(args.output)
                if args.output
                else config.BRIDGE_ANNOUNCEMENT_AUDIO,
                config.BRIDGE_ANNOUNCEMENT_TEXT,
                None,
            )
        ]
    elif args.tenant or args.all:
        registry = TenantRegistry.load()
        tenants = (
            [registry.get(args.tenant)] if args.tenant else list(registry.tenants)
        )
        jobs = [
            (_tenant_output(tenant), build_greeting(tenant), tenant)
            for tenant in tenants
        ]
    else:
        jobs = [
            (
                Path(args.output) if args.output else config.GREETING_AUDIO_PATH,
                config.GREETING_TEXT,
                None,
            )
        ]

    for output, text, tenant in jobs:
        if output.is_file() and not args.force:
            print(f"{output} already exists; use --force to regenerate")
            continue
        label = (
            "bridge announcement"
            if args.announcement
            else (f"tenant {tenant.id}" if tenant else "global greeting")
        )
        print(f"synthesizing {label}: {text!r}")
        asyncio.run(_synthesize(output, text, tenant))


if __name__ == "__main__":
    main()
