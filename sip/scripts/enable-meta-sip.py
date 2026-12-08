#!/usr/bin/env python3
"""Switch the WhatsApp number between Graph-API calling and SIP.

    # inspect only (safe)
    .venv/bin/python sip/scripts/enable-meta-sip.py

    # cut over (WAVoice/Graph calling stops working for this number)
    .venv/bin/python sip/scripts/enable-meta-sip.py \
        --apply --host sip.example.com --port 5061

    # revert to the Cloud/WAVoice path
    .venv/bin/python sip/scripts/enable-meta-sip.py --disable --apply

Meta requires the app to be in Live mode and a valid public TLS cert on the SIP
host before SIP is enabled.
"""

from __future__ import annotations

import argparse
import json
import os
import sys

import httpx
from dotenv import load_dotenv

GRAPH = "https://graph.facebook.com/v23.0"


def _settings(client: httpx.Client, phone: str, token: str) -> dict:
    r = client.get(
        f"{GRAPH}/{phone}/settings",
        headers={"Authorization": f"Bearer {token}"},
        params={"fields": "calling", "include_sip_credentials": "true"},
    )
    return {"status": r.status_code, "body": r.json()}


def _show(label: str, payload: dict) -> None:
    calling = payload.get("body", {}).get("calling", {}) or {}
    print(f"\n{label} (HTTP {payload['status']})")
    print(f"  calling.status        : {calling.get('status')}")
    print(f"  call_icon_visibility  : {calling.get('call_icon_visibility')}")
    print(f"  srtp_key_exchange     : {calling.get('srtp_key_exchange_protocol')}")
    print(f"  audio                 : {json.dumps(calling.get('audio'))}")
    print(f"  sip                   : {json.dumps(calling.get('sip'))}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="actually PATCH Meta")
    parser.add_argument("--disable", action="store_true", help="revert to Graph API calling")
    parser.add_argument("--host", help="public SIP hostname, e.g. sip.example.com")
    parser.add_argument("--port", default="5061")
    parser.add_argument(
        "--srtp",
        help="value for calling.srtp_key_exchange_protocol (e.g. SDES). Omit to leave unchanged",
    )
    parser.add_argument(
        "--codecs",
        default="PCMA,PCMU",
        help="additional_codecs; empty string to skip",
    )
    args = parser.parse_args()

    load_dotenv(".env")
    token = os.getenv("WHATSAPP_TOKEN", "")
    phone = os.getenv("WHATSAPP_PHONE_NUMBER_ID", "")
    if not token or not phone:
        print("WHATSAPP_TOKEN / WHATSAPP_PHONE_NUMBER_ID missing from .env", file=sys.stderr)
        return 2

    if args.disable:
        body = {"calling": {"sip": {"status": "DISABLED", "servers": []}}}
    else:
        if not args.host:
            print("--host is required unless --disable is used", file=sys.stderr)
            return 2
        calling: dict = {
            "status": "ENABLED",
            "sip": {
                "status": "ENABLED",
                "servers": [{"hostname": args.host, "port": str(args.port)}],
            },
        }
        if args.codecs:
            calling["audio"] = {
                "additional_codecs": [c.strip() for c in args.codecs.split(",") if c.strip()]
            }
        if args.srtp:
            calling["srtp_key_exchange_protocol"] = args.srtp
        body = {"calling": calling}

    print("request body:")
    print(json.dumps(body, indent=2))

    with httpx.Client(timeout=30) as client:
        before = _settings(client, phone, token)
        _show("current", before)

        if not args.apply:
            print("\nDry run. Re-run with --apply to send this to Meta.")
            return 0

        r = client.post(
            f"{GRAPH}/{phone}/settings",
            headers={"Authorization": f"Bearer {token}"},
            json=body,
        )
        print(f"\nPATCH -> HTTP {r.status_code}: {r.text[:600]}")
        if r.status_code != 200:
            return 1

        _show("after", _settings(client, phone, token))
    return 0


if __name__ == "__main__":
    sys.exit(main())
