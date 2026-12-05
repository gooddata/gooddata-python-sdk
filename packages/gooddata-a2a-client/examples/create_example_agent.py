# (C) 2026 GoodData Corporation
"""Create or update the example agent the other examples talk to.

The agent is defined in `example_agent.json`: an ecommerce analyst with short chat-style
answers, four instructions, and read-only skills only. Agents belong to the organization, so
this needs an organization admin token; every workspace with A2A enabled then serves it at
`/api/v1/ai/workspaces/<workspace>/a2a/agents/a2a-client-example`.

    GOODDATA_HOST=... GOODDATA_TOKEN=<org admin token> python create_example_agent.py
    export GOODDATA_AGENT=a2a-client-example

Pass `--delete` to remove it again.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

import httpx
from gooddata_a2a_client import normalize_host

DEFINITION = Path(__file__).with_name("example_agent.json")
MEDIA_TYPE = "application/vnd.gooddata.api+json"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--delete", action="store_true", help="delete the example agent instead")
    args = parser.parse_args()
    host, token = os.environ.get("GOODDATA_HOST"), os.environ.get("GOODDATA_TOKEN")
    if not host or not token:
        print("Set GOODDATA_HOST and GOODDATA_TOKEN (an organization admin token).", file=sys.stderr)
        return 2

    definition = json.loads(DEFINITION.read_text())
    agent_id = definition["id"]
    url = f"{normalize_host(host)}/api/v1/entities/agents"
    headers = {"Authorization": f"Bearer {token}", "Content-Type": MEDIA_TYPE, "Accept": MEDIA_TYPE}
    document = {"data": {"type": "agent", **definition}}

    with httpx.Client(headers=headers, timeout=30) as http:
        if args.delete:
            response = http.delete(f"{url}/{agent_id}")
            if response.status_code not in (204, 404):
                return _failed(response)
            print(f"Deleted agent {agent_id}." if response.status_code == 204 else f"No agent {agent_id}.")
            return 0
        response = http.put(f"{url}/{agent_id}", json=document)
        if response.status_code == 404:
            response = http.post(url, json=document)
        if response.status_code not in (200, 201):
            return _failed(response)
    print(f"Agent {agent_id} is ready: export GOODDATA_AGENT={agent_id}")
    return 0


def _failed(response: httpx.Response) -> int:
    print(f"GoodData answered HTTP {response.status_code}: {response.text[:500]}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
