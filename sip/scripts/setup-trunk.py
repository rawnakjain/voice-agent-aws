#!/usr/bin/env python3
"""Create the LiveKit inbound trunk + dispatch rule for the SIP test.

    .venv/bin/python sip/scripts/setup-trunk.py --reset

The trunk accepts any inbound call with SRTP required (SDES), matching what
Meta's SIP mode negotiates. By default each call gets its own room
(``<room>-<random>``) so concurrent callers never share audio; use ``--direct``
to force one fixed room for debugging.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys

from livekit import api


def _client() -> api.LiveKitAPI:
    return api.LiveKitAPI(
        url=os.getenv("LIVEKIT_HTTP_URL", "http://127.0.0.1:7880"),
        api_key=os.getenv("LIVEKIT_API_KEY", "devkey"),
        api_secret=os.getenv("LIVEKIT_API_SECRET", "secret"),
    )


async def _delete_existing(lk: api.LiveKitAPI, name: str) -> None:
    rules = await lk.sip.list_dispatch_rule(api.ListSIPDispatchRuleRequest())
    for rule in rules.items:
        if rule.name == name:
            await lk.sip.delete_dispatch_rule(
                api.DeleteSIPDispatchRuleRequest(sip_dispatch_rule_id=rule.sip_dispatch_rule_id)
            )
            print(f"deleted dispatch rule {rule.sip_dispatch_rule_id}")

    trunks = await lk.sip.list_inbound_trunk(api.ListSIPInboundTrunkRequest())
    for trunk in trunks.items:
        if trunk.name == name:
            await lk.sip.delete_trunk(
                api.DeleteSIPTrunkRequest(sip_trunk_id=trunk.sip_trunk_id)
            )
            print(f"deleted inbound trunk {trunk.sip_trunk_id}")


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--reset", action="store_true", help="delete same-named resources first")
    parser.add_argument("--name", default="whatsapp-sip")
    parser.add_argument(
        "--room",
        default="sip-test",
        help="room name with --direct, otherwise the per-call room prefix",
    )
    parser.add_argument(
        "--direct",
        action="store_true",
        help="use one fixed room for every call (debugging only)",
    )
    parser.add_argument("--agent", default="voice-agent")
    parser.add_argument(
        "--number",
        action="append",
        help="accept only this dialed number; default '*' (any). LiveKit requires "
        "numbers, allowed addresses, or digest auth to be set.",
    )
    parser.add_argument(
        "--auth-user",
        default=os.getenv("META_SIP_AUTH_USER", ""),
        help="enable digest auth with this username (default: $META_SIP_AUTH_USER)",
    )
    parser.add_argument(
        "--auth-pass",
        default=os.getenv("META_SIP_AUTH_PASS", ""),
        help="digest auth password (default: $META_SIP_AUTH_PASS)",
    )
    parser.add_argument(
        "--encryption",
        choices=["disable", "allow", "require"],
        default="require",
        help="require = SRTP mandatory, like Meta",
    )
    args = parser.parse_args()

    numbers = args.number or ["*"]
    if bool(args.auth_user) != bool(args.auth_pass):
        parser.error("--auth-user and --auth-pass must be used together")

    encryption = {
        "disable": api.SIPMediaEncryption.SIP_MEDIA_ENCRYPT_DISABLE,
        "allow": api.SIPMediaEncryption.SIP_MEDIA_ENCRYPT_ALLOW,
        "require": api.SIPMediaEncryption.SIP_MEDIA_ENCRYPT_REQUIRE,
    }[args.encryption]

    lk = _client()
    try:
        if args.reset:
            await _delete_existing(lk, args.name)

        trunk = await lk.sip.create_inbound_trunk(
            api.CreateSIPInboundTrunkRequest(
                trunk=api.SIPInboundTrunkInfo(
                    name=args.name,
                    numbers=numbers,
                    auth_username=args.auth_user or "",
                    auth_password=args.auth_pass or "",
                    # Set both the deprecated top-level field and the new media
                    # block: older livekit-sip builds read the former and will
                    # otherwise answer plain RTP/AVP even when media says require.
                    media_encryption=encryption,
                    media=api.SIPMediaConfig(encryption=encryption),
                )
            )
        )
        print(f"inbound trunk:  {trunk.sip_trunk_id} (encryption={args.encryption})")

        if args.direct:
            dispatch_rule = api.SIPDispatchRule(
                dispatch_rule_direct=api.SIPDispatchRuleDirect(room_name=args.room)
            )
            room_label = f"room {args.room}"
        else:
            prefix = f"{args.room}-"
            dispatch_rule = api.SIPDispatchRule(
                dispatch_rule_individual=api.SIPDispatchRuleIndividual(
                    room_prefix=prefix
                )
            )
            room_label = f"room prefix {prefix}"

        rule = await lk.sip.create_dispatch_rule(
            api.CreateSIPDispatchRuleRequest(
                dispatch_rule=api.SIPDispatchRuleInfo(
                    name=args.name,
                    media_encryption=encryption,
                    media=api.SIPMediaConfig(encryption=encryption),
                    rule=dispatch_rule,
                    room_config=api.RoomConfiguration(
                        agents=[api.RoomAgentDispatch(agent_name=args.agent)]
                    ),
                )
            )
        )
        print(
            f"dispatch rule: {rule.sip_dispatch_rule_id} -> {room_label}, "
            f"agent {args.agent}"
        )
        return 0
    finally:
        await lk.aclose()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
