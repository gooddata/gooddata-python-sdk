---
title: "Implement"
linkTitle: "Implement"
weight: 2
---

Six decisions, in order. Each section shows the minimum code.

## 1. Choose the surface

| Your users reach GoodData through | Use |
|---|---|
| Your own UI or portal | `agent.ask()` or `agent.stream()`, then `to_markdown()` or `to_vega_lite()` |
| A Teams or Slack bot | `agent.stream()`, then `to_adaptive_card()` or `to_slack_blocks()` |
| An agent that calls tools | `agent.openai_tool()`, `anthropic_tool()`, `as_langchain_tool()` or `as_langgraph_node()` |
| An MCP client | `agent.as_mcp_server()` |

A tool takes only the question. Your code passes the user; a tool call that names a user is refused.

## 2. Choose the identity

| Your situation | Use |
|---|---|
| Your application logs its users in | `PerUserJwt`: the client signs a 15-minute token per user |
| Your users log in to GoodData through your platform (OIDC) | `BearerPassthrough`: pass each user's GoodData token |
| Development or a single-user tool | An API token alone: every question runs as the token's owner |

Set up `PerUserJwt` once per organization (needs the `admin` extra and an organization admin token):

```bash
# Development: writes portal-dev.private.pem and portal-dev.cert.pem
gd-a2a setup jwk generate --kid portal-dev
# Production: a certificate of the key you keep in your secret store
gd-a2a setup jwk certificate --private-key portal.pem --out portal-dev.cert.pem

gd-a2a setup jwk register --kid portal-dev --cert portal-dev.cert.pem
```

Then ask as each user:

```python
from gooddata_a2a_client import AgentConfig, EmailUserResolver, GoodDataAgent, PerUserJwt

auth = PerUserJwt(
    kid="portal-dev",
    private_key=secrets.get("gooddata-signing-key"),
    users=EmailUserResolver(lookup_token=secrets.get("gooddata-lookup-token")),
)
agent = GoodDataAgent(AgentConfig.from_env(), auth=auth)
answer = await agent.ask("Which channel grew fastest?", user="jane@example.com", thread="portal:42")
```

Or set `GOODDATA_JWT_KID` and `GOODDATA_JWT_PRIVATE_KEY_FILE` and use `GoodDataAgent.from_env()`.
Check it with `gd-a2a doctor --as jane@example.com`.

## 3. Keep conversations

Questions with the same `thread` continue one conversation. Pick the store by how you run:

| You run | Store |
|---|---|
| One instance | Default: in memory, 24 hours |
| Several instances | `RedisStore(url=...)` (`redis` extra) or `SqlStore("postgresql+asyncpg://...")` (`sql` extra) |

```python
from gooddata_a2a_client import SqlStore

store = SqlStore("postgresql+asyncpg://...")
await store.create_tables()
agent = GoodDataAgent(config, auth=auth, store=store)
```

The store holds conversation ids only, no answers or credentials. `await agent.forget(thread, user=...)`
starts a thread afresh.

## 4. Handle the answer

| `Answer` field | Holds |
|---|---|
| `text` | The answer, with object ids replaced by titles |
| `charts` | Each chart with its columns and rows |
| `needs_input` | True when the agent asks back: send the user's reply on the same thread |
| `questions`, `suggestions` | Clarifying questions and follow-ups, for buttons |
| `trace_id` | The id to quote to GoodData support |

Show progress while the agent works:

```python
from gooddata_a2a_client import Final, Progress

async for event in agent.stream(question, user=user, thread=thread):
    if isinstance(event, Progress):
        show_typing(event.text)
    elif isinstance(event, Final):
        show_answer(event.answer)
```

A chat platform wants its event acknowledged in seconds. Run the turn with `BackgroundTurns`, keep
the chat alive with `Heartbeat`, and pace progress with `surfaces.throttle()`.

## 5. Decide on changes in GoodData

The agent can propose changes, such as creating an alert, and makes them when the user says yes.
Choose one policy:

```python
from gooddata_a2a_client import WritePolicy

agent = GoodDataAgent(config, auth=auth, write=WritePolicy(read_only=True))   # never change anything
agent = GoodDataAgent(config, auth=auth, write=WritePolicy(confirm=ask_user))  # your code confirms each change
```

Tools refuse an agent without one of these, because a model calls tools with no person checking each call.

## 6. Handle errors

```python
from gooddata_a2a_client import GoodDataAgentError

try:
    answer = await agent.ask(question, user=user, thread=thread)
except GoodDataAgentError as error:
    show(error.user_message)          # safe for the end user
    log.warning("GoodData turn failed: %s", type(error).__name__)
```

`error.detail` helps with diagnosis, but it can quote GoodData's response and so the question or
the answer. Where conversations must stay out of your logs, log the error's type, as above.

Or pass `safe=True` to get an answer with `state="failed"` instead of an exception.
`TurnTimeout`, `StreamClosed` and `TransientError` mean try again later; the other errors need a fix.

## Optional: several workspaces

When a tenant's data is in several workspaces, `FederatedAgent` asks the workspaces that hold the
data and shows each answer under its workspace title. Numbers are never combined across workspaces.
See the README section "Several workspaces".
