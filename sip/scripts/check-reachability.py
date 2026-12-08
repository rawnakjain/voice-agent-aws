#!/usr/bin/env python3
"""Check whether Meta would be able to reach your SIP port from the internet.

    .venv/bin/python sip/scripts/check-reachability.py 157.48.240.116 5061

Uses check-host.net probe nodes (TCP only). UDP media ports cannot be checked
this way; if TCP 5061 works, forwarding the UDP range is the remaining step.
"""

from __future__ import annotations

import sys
import time

import httpx

BASE = "https://check-host.net"


def main() -> int:
    host = sys.argv[1] if len(sys.argv) > 1 else ""
    port = sys.argv[2] if len(sys.argv) > 2 else "5061"
    if not host:
        print("usage: check-reachability.py <public-ip-or-host> [port]", file=sys.stderr)
        return 2

    with httpx.Client(timeout=20, headers={"Accept": "application/json"}) as client:
        try:
            start = client.get(
                f"{BASE}/check-tcp",
                params={"host": f"{host}:{port}", "max_nodes": 4},
            )
            start.raise_for_status()
            data = start.json()
        except Exception as exc:  # noqa: BLE001
            print(f"probe request failed: {exc}", file=sys.stderr)
            return 1

        request_id = data.get("request_id")
        print(f"probing {host}:{port} from {len(data.get('nodes', {}))} nodes")
        print(f"details: {data.get('permanent_link', '<none>')}")

        for _ in range(20):
            time.sleep(2)
            result = client.get(f"{BASE}/check-result/{request_id}")
            payload = result.json()
            pending = [node for node, value in payload.items() if value is None]
            if pending:
                continue
            ok = 0
            for node, value in payload.items():
                entry = value[0] if isinstance(value, list) and value else value
                if isinstance(entry, dict) and entry.get("time") is not None:
                    print(f"  OK    {node} ({entry['time']:.3f}s)")
                    ok += 1
                else:
                    err = entry.get("error") if isinstance(entry, dict) else entry
                    print(f"  FAIL  {node}: {err}")
            print(f"\n{ok}/{len(payload)} nodes reached the port")
            return 0 if ok else 1

        print("timed out waiting for probe results", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
