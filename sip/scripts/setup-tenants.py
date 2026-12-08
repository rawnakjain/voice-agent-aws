#!/usr/bin/env python3
"""Provision one LiveKit inbound trunk + dispatch rule per salon.

Each salon gets its own dialed number, room prefix, and dispatch metadata::

    salon-<tenant_id>-<random>
    metadata = {"tenant_id": "<tenant_id>", "tenant_name": "..."}

The agent resolves the tenant from that metadata before starting a session.
Run this instead of ``setup-trunk.py`` when ``MULTI_TENANT=1``:

    .venv/bin/python sip/scripts/setup-tenants.py --reset

Use ``--tenant`` to provision only one salon, or ``--dry-run`` to inspect the
plan without changing LiveKit.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

from livekit import api

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from salon_agent.tenants import (  # noqa: E402
    TenantConfig,
    TenantRegistry,
    normalize_phone,
)


def _client() -> api.LiveKitAPI:
    return api.LiveKitAPI(
        url=os.getenv("LIVEKIT_HTTP_URL", "http://127.0.0.1:7880"),
        api_key=os.getenv("LIVEKIT_API_KEY", "devkey"),
        api_secret=os.getenv("LIVEKIT_API_SECRET", "secret"),
    )


async def _delete_named(lk: api.LiveKitAPI, name: str) -> None:
    rules = await lk.sip.list_dispatch_rule(api.ListSIPDispatchRuleRequest())
    for rule in rules.items:
        if rule.name == name:
            await lk.sip.delete_dispatch_rule(
                api.DeleteSIPDispatchRuleRequest(
                    sip_dispatch_rule_id=rule.sip_dispatch_rule_id
                )
            )
            print(f"deleted dispatch rule {rule.sip_dispatch_rule_id} ({name})")

    trunks = await lk.sip.list_inbound_trunk(api.ListSIPInboundTrunkRequest())
    for trunk in trunks.items:
        if trunk.name == name:
            await lk.sip.delete_trunk(
                api.DeleteSIPTrunkRequest(sip_trunk_id=trunk.sip_trunk_id)
            )
            print(f"deleted inbound trunk {trunk.sip_trunk_id} ({name})")


def _resource_name(tenant: TenantConfig) -> str:
    return f"whatsapp-sip-{tenant.id}"


def _metadata(tenant: TenantConfig) -> str:
    return json.dumps(
        {"tenant_id": tenant.id, "tenant_name": tenant.name},
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _dialed_numbers(tenant: TenantConfig) -> list[str]:
    numbers: list[str] = []
    for value in tenant.phone_numbers:
        if value.strip() == "*":
            numbers.append("*")
            continue
        digits = normalize_phone(value)
        numbers.append(f"+{digits}" if digits else value.strip())
    return numbers


async def _provision(
    lk: api.LiveKitAPI,
    tenant: TenantConfig,
    *,
    agent_name: str,
    encryption: api.SIPMediaEncryption.ValueType,
    reset: bool,
    auth_username: str = "",
    auth_password: str = "",
    allowed_addresses: list[str] | None = None,
) -> None:
    name = _resource_name(tenant)
    if reset:
        await _delete_named(lk, name)

    metadata = _metadata(tenant)
    numbers = _dialed_numbers(tenant)
    trunk = await lk.sip.create_inbound_trunk(
        api.CreateSIPInboundTrunkRequest(
            trunk=api.SIPInboundTrunkInfo(
                name=name,
                numbers=numbers,
                auth_username=auth_username,
                auth_password=auth_password,
                allowed_addresses=allowed_addresses or [],
                # Set both the deprecated top-level field and the new media
                # block for compatibility with older livekit-sip builds.
                media_encryption=encryption,
                media=api.SIPMediaConfig(encryption=encryption),
            )
        )
    )
    print(f"[{tenant.id}] inbound trunk {trunk.sip_trunk_id} numbers={numbers}")

    prefix = f"salon-{tenant.id}-"
    rule = await lk.sip.create_dispatch_rule(
        api.CreateSIPDispatchRuleRequest(
            dispatch_rule=api.SIPDispatchRuleInfo(
                name=name,
                media_encryption=encryption,
                media=api.SIPMediaConfig(encryption=encryption),
                rule=api.SIPDispatchRule(
                    dispatch_rule_individual=api.SIPDispatchRuleIndividual(
                        room_prefix=prefix
                    )
                ),
                room_config=api.RoomConfiguration(
                    metadata=metadata,
                    agents=[
                        api.RoomAgentDispatch(
                            agent_name=agent_name,
                            metadata=metadata,
                        )
                    ],
                ),
            )
        )
    )
    print(
        f"[{tenant.id}] dispatch rule {rule.sip_dispatch_rule_id} "
        f"room_prefix={prefix} agent={agent_name}"
    )


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reset", action="store_true", help="delete same-named resources first")
    parser.add_argument(
        "--tenant",
        action="append",
        default=[],
        help="tenant id to provision; repeat for multiple (default: all)",
    )
    parser.add_argument("--agent", default="voice-agent")
    parser.add_argument(
        "--tenants-file",
        type=Path,
        default=None,
        help="path to the tenant registry (default: $TENANTS_FILE or tenants/tenants.json)",
    )
    parser.add_argument(
        "--encryption",
        choices=["disable", "allow", "require"],
        default="require",
        help="require = SRTP mandatory, matching Meta",
    )
    parser.add_argument(
        "--cleanup-legacy",
        action="store_true",
        help="also delete the old single-tenant 'whatsapp-sip' trunk/rule",
    )
    parser.add_argument(
        "--auth-user",
        default=os.getenv("INBOUND_TRUNK_AUTH_USER", ""),
        help="require digest auth on inbound INVITEs (default: env "
        "INBOUND_TRUNK_AUTH_USER)",
    )
    parser.add_argument(
        "--auth-pass",
        default=os.getenv("INBOUND_TRUNK_AUTH_PASS", ""),
        help="inbound digest password (default: env INBOUND_TRUNK_AUTH_PASS)",
    )
    parser.add_argument(
        "--allowed-address",
        action="append",
        default=[],
        help="SIP peer IP/CIDR allowed to send INVITEs; repeatable. Default: env "
        "INBOUND_ALLOWED_ADDRESSES (comma-separated), otherwise any.",
    )
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    allowed_addresses = list(args.allowed_address)
    if not allowed_addresses:
        allowed_addresses = [
            item.strip()
            for item in os.getenv("INBOUND_ALLOWED_ADDRESSES", "").split(",")
            if item.strip()
        ]
    if bool(args.auth_user) != bool(args.auth_pass):
        parser.error("--auth-user and --auth-pass must be used together")

    registry = TenantRegistry.load(args.tenants_file)
    selected = (
        [registry.get(tenant_id) for tenant_id in args.tenant]
        if args.tenant
        else list(registry.tenants)
    )
    if not selected:
        parser.error("no tenants selected")

    for tenant in selected:
        if not tenant.phone_numbers:
            parser.error(f"tenant {tenant.id!r} has no phone_numbers")
    if len(selected) > 1 and any("*" in tenant.phone_numbers for tenant in selected):
        parser.error(
            "wildcard phone number '*' is only safe for a single tenant; assign "
            "each salon an exact dialed number before enabling multi-tenant routing"
        )

    encryption = {
        "disable": api.SIPMediaEncryption.SIP_MEDIA_ENCRYPT_DISABLE,
        "allow": api.SIPMediaEncryption.SIP_MEDIA_ENCRYPT_ALLOW,
        "require": api.SIPMediaEncryption.SIP_MEDIA_ENCRYPT_REQUIRE,
    }[args.encryption]

    if args.dry_run:
        for tenant in selected:
            print(
                f"would provision {_resource_name(tenant)}: "
                f"numbers={_dialed_numbers(tenant)} "
                f"room_prefix=salon-{tenant.id}- metadata={_metadata(tenant)} "
                f"auth={'yes' if args.auth_user else 'no'} "
                f"allowed_addresses={allowed_addresses or 'any'}"
            )
        return 0

    lk = _client()
    try:
        if args.cleanup_legacy:
            await _delete_named(lk, "whatsapp-sip")
        for tenant in selected:
            await _provision(
                lk,
                tenant,
                agent_name=args.agent,
                encryption=encryption,
                reset=args.reset,
                auth_username=args.auth_user,
                auth_password=args.auth_pass,
                allowed_addresses=allowed_addresses,
            )
        return 0
    finally:
        await lk.aclose()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
