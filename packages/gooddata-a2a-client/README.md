# gooddata-a2a-client

Put GoodData's AI agent into your own orchestrator — a portal copilot, a central assistant, an
agent platform — as each of your users, over [A2A](https://a2a-protocol.org/).

> **Status: alpha, under development.** The public API below is the target for v0.1 and is not
> available yet.

## Who it is for

Teams that build their orchestrator in code. Adding GoodData's A2A or MCP endpoint to a low-code
host is configuration and gives you a demo: one identity, one workspace, raw output. A real
integration needs a custom tool, the end user's own identity, conversations that survive restarts
and answers you can render. That client code is what this package provides.

## What it does

- **Identity per end user.** Your orchestrator has already logged its user in. The client maps that
  user to a GoodData user and signs a short-lived JWT for them on every call, so GoodData applies
  that user's permissions and data filters. It never logs anyone in and never creates users.
- **One call, a typed answer.** `ask()` runs one streamed A2A turn and returns the answer text, the
  charts with their rows, clarifying questions, suggestions and found workspace objects.
- **Conversations.** Follow-ups on the same thread keep GoodData's memory; the store can be shared
  by several instances of your service.
- **Setup and diagnosis.** The `gd-a2a` command registers your public key once per environment and
  checks the whole chain for a given user.

## Target usage (v0.1)

```python
from gooddata_a2a_client import GoodDataAgent, PerUserJwt, EmailUserResolver

agent = GoodDataAgent(
    host="https://analytics.example.com",
    agent_id="data-analyst",
    auth=PerUserJwt(kid="portal-prod", private_key=vault.get("gooddata-key"), users=EmailUserResolver()),
)

answer = await agent.ask(
    "Which channel had the best response rate last month?",
    workspace="acme_conversations",
    user="jane@acme.com",
    thread="portal:acme:session-42",
)
```

```bash
gd-a2a setup jwk --public-key portal-prod.pub.pem --kid portal-prod   # once per environment
gd-a2a doctor --workspace acme_conversations --as jane@acme.com
```

## Install

```bash
pip install gooddata-a2a-client            # runtime
pip install "gooddata-a2a-client[redis]"   # shared conversation store
pip install "gooddata-a2a-client[admin]"   # JWK registration and doctor (uses gooddata-sdk)
```

Requires Python 3.11 or later.
