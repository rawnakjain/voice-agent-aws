#!/usr/bin/env python3
"""Create the LiveKit outbound SIP trunk used to dial the salon owner.

Bridge mode dials the owner with ``CreateSIPParticipant`` through this trunk, so
the owner's leg joins the same room as the caller and the recorder captures
both sides of the conversation.

Plivo / Vobiz example (values come from the provider console):

    export OUTBOUND_TRUNK_NAME=salon-owner-outbound
    export OUTBOUND_TRUNK_ADDRESS=sip.plivo.com      # or sip.vobiz.ai
    export OUTBOUND_TRUNK_USERNAME=...               # SIP trunk username
    export OUTBOUND_TRUNK_PASSWORD=...               # SIP trunk password
    export OUTBOUND_TRUNK_FROM_NUMBER=+911140000000  # your outbound DID
    export OUTBOUND_TRUNK_DESTINATION_COUNTRY=IN
    .venv/bin/python sip/scripts/setup-outbound-trunk.py --upsert

The script is idempotent: ``--upsert`` replaces the trunk with the same name.
Use ``--dry-run`` to inspect the plan without changing LiveKit.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys

from livekit import api

TRANSPORTS = {
    "auto": api.SIPTransport.SIP_TRANSPORT_AUTO,
    "udp": api.SIPTransport.SIP_TRANSPORT_UDP,
    "tcp": api.SIPTransport.SIP_TRANSPORT_TCP,
    "tls": api.SIPTransport.SIP_TRANSPORT_TLS,
}

ENCRYPTION = {
    "disable": api.SIPMediaEncryption.SIP_MEDIA_ENCRYPT_DISABLE,
    "allow": api.SIPMediaEncryption.SIP_MEDIA_ENCRYPT_ALLOW,
    "require": api.SIPMediaEncryption.SIP_MEDIA_ENCRYPT_REQUIRE,
}


def _env(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()


def _client() -> api.LiveKitAPI:
    return api.LiveKitAPI(
        url=os.getenv("LIVEKIT_HTTP_URL", "http://127.0.0.1:7880"),
        api_key=os.getenv("LIVEKIT_API_KEY", "devkey"),
        api_secret=os.getenv("LIVEKIT_API_SECRET", "secret"),
    )


def _numbers(*values: str | None) -> list[str]:
    numbers: list[str] = []
    for value in values:
        for item in (value or "").split(","):
            item = item.strip()
            if item:
                numbers.append(item)
    return numbers


async def _delete_named(lk: api.LiveKitAPI, name: str) -> None:
    trunks = await lk.sip.list_outbound_trunk(api.ListSIPOutboundTrunkRequest())
    for trunk in trunks.items:
        if trunk.name == name:
            await lk.sip.delete_trunk(
                api.DeleteSIPTrunkRequest(sip_trunk_id=trunk.sip_trunk_id)
            )
            print(f"deleted outbound trunk {trunk.sip_trunk_id} ({name})")


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--name",
        default=_env("OUTBOUND_TRUNK_NAME", "salon-owner-outbound"),
        help="trunk name; the agent resolves this when SIP_OUTBOUND_TRUNK_ID is unset",
    )
    parser.add_argument(
        "--address",
        default=_env("OUTBOUND_TRUNK_ADDRESS"),
        help="SIP provider host, e.g. sip.plivo.com or sip.vobiz.ai",
    )
    parser.add_argument(
        "--username",
        default=_env("OUTBOUND_TRUNK_USERNAME"),
        help="SIP digest username from the provider",
    )
    parser.add_argument(
        "--password",
        default=_env("OUTBOUND_TRUNK_PASSWORD"),
        help="SIP digest password from the provider",
    )
    parser.add_argument(
        "--from-number",
        default=_env("OUTBOUND_TRUNK_FROM_NUMBER"),
        help="caller ID / outbound DID; comma-separated for multiple numbers",
    )
    parser.add_argument(
        "--country",
        default=_env("OUTBOUND_TRUNK_DESTINATION_COUNTRY", "IN"),
        help="ISO 3166-1 alpha-2 country for call routing (default: IN)",
    )
    parser.add_argument(
        "--transport",
        choices=sorted(TRANSPORTS),
        default=_env("OUTBOUND_TRUNK_TRANSPORT", "tls").lower(),
    )
    parser.add_argument(
        "--encryption",
        choices=sorted(ENCRYPTION),
        default=_env("OUTBOUND_TRUNK_MEDIA_ENCRYPTION", "allow").lower(),
        help="SRTP policy for the outbound leg (default: allow)",
    )
    parser.add_argument(
        "--upsert",
        action="store_true",
        help="delete an existing trunk with the same name before creating it",
    )
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    address = args.address.strip()
    if not address:
        parser.error("--address or OUTBOUND_TRUNK_ADDRESS is required")
    if address.lower().startswith(("sip:", "sips:")):
        parser.error("address must be a host, not a SIP URI (drop the sip: prefix)")
    if bool(args.username) != bool(args.password):
        parser.error("--username and --password must be used together")

    numbers = _numbers(args.from_number)
    encryption = ENCRYPTION[args.encryption]
    transport = TRANSPORTS[args.transport]

    if args.dry_run:
        print(
            f"would create outbound trunk name={args.name!r} address={address!r} "
            f"transport={args.transport} country={args.country} "
            f"numbers={numbers} auth={'yes' if args.username else 'no'}"
        )
        return 0

    lk = _client()
    try:
        if args.upsert:
            await _delete_named(lk, args.name)

        trunk = await lk.sip.create_outbound_trunk(
            api.CreateSIPOutboundTrunkRequest(
                trunk=api.SIPOutboundTrunkInfo(
                    name=args.name,
                    address=address,
                    destination_country=args.country.upper(),
                    transport=transport,
                    numbers=numbers,
                    auth_username=args.username,
                    auth_password=args.password,
                    media=api.SIPMediaConfig(encryption=encryption),
                )
            )
        )
        print(
            f"outbound trunk: {trunk.sip_trunk_id} name={trunk.name!r} "
            f"address={trunk.address} numbers={numbers}"
        )
        print("set these on the agent (deploy/aws/bootstrap.sh writes them for you):")
        print(f"  SIP_OUTBOUND_TRUNK_NAME={trunk.name}")
        if numbers:
            print(f"  SIP_OUTBOUND_FROM_NUMBER={numbers[0]}")
        return 0
    finally:
        await lk.aclose()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
