# gooddata-a2a-client

Put GoodData's AI agent into your own orchestrator — a portal copilot, a central assistant, a
Teams or Slack bot, an agent platform — as each of your users, over [A2A](https://a2a-protocol.org/).

> **Status: alpha.** The API may still change before 1.0.

## Who it is for

Teams that build their orchestrator in code. Adding GoodData's A2A or MCP endpoint to a low-code
host is configuration and gives you a demo: one identity, one workspace, raw output. A real
integration needs the end user's own identity, conversations that survive restarts and answers
you can render. That client code is what this package provides.

## What it does

- **Identity per end user.** Your orchestrator has already logged its user in. The client maps
  that user to a GoodData user and signs a short-lived JWT for them on every call, so GoodData
  applies that user's permissions and data filters. It never logs anyone in and never creates users.
- **One call, a typed answer.** `ask()` runs one streamed A2A turn and returns the answer text,
  the charts with their rows, clarifying questions, suggestions and found workspace objects.
  Metric and attribute ids in the text are replaced by their titles.
- **Conversations.** Follow-ups on the same thread continue GoodData's conversation; the store
  can be shared by several instances of your service.
- **Setup and diagnosis.** The `gd-a2a` command registers your signing key once per organization
  and checks the whole chain for a given user.

## Install

```bash
pip install gooddata-a2a-client            # runtime
pip install "gooddata-a2a-client[redis]"   # conversation store shared by several instances
pip install "gooddata-a2a-client[admin]"   # gd-a2a setup jwk (uses gooddata-sdk)
```

Requires Python 3.11 or later. A2A must be enabled in the workspace.

## Quickstart

```bash
export GOODDATA_HOST=https://analytics.example.com
export GOODDATA_TOKEN=...                 # a GoodData API token
export GOODDATA_WORKSPACE=ecommerce
export GOODDATA_AGENT=data-analyst        # the agent id; see "Pin the agent" below

gd-a2a doctor                              # checks host, token, workspace, A2A, agent, one question
gd-a2a ask "Top products by revenue"       # progress on stderr, the answer as markdown on stdout
```

```python
import asyncio
from gooddata_a2a_client import GoodDataAgent, to_markdown

async def main() -> None:
    async with GoodDataAgent.from_env() as agent:
        answer = await agent.ask("Top products by revenue", thread="chat-42")
        print(to_markdown(answer))
        follow_up = await agent.ask("Show only the top 3 of those", thread="chat-42")

asyncio.run(main())
```

Scripts and notebooks can use `GoodDataAgentSync`, which has the same methods without `await`.
[`examples/`](examples/) has runnable versions of each pattern: `ask.py`, `stream.py`,
`sync_script.py` and `per_user.py`.

### Try it with the example agent

[`examples/example_agent.json`](examples/example_agent.json) defines an ecommerce analyst agent
with short, chat-style answers, a few instructions and read-only skills only. Create it in your
organization with an organization admin token, then point the examples at it:

```bash
python examples/create_example_agent.py
export GOODDATA_AGENT=a2a-client-example
```

## Identity: ask as each of your users

With a static API token every question runs as the token's owner. That is fine for development
and for single-user tools; for an orchestrator that serves many people, use per-user JWTs so each
user sees only what GoodData allows them.

1. **Make a key pair.** In production, keep the private key in your KMS or secret store. For
   development, `gd-a2a setup jwk generate --kid portal-dev` writes one.
2. **Register the public key once per organization**, with an organization admin token. GoodData
   expects an X.509 certificate of the key; a self-signed one is enough:

   ```bash
   gd-a2a setup jwk certificate --private-key portal.pem --out portal.cert.pem
   gd-a2a setup jwk register --kid portal-prod --cert portal.cert.pem
   ```

3. **Sign per user.** Give the client the key id and the private key:

   ```python
   from gooddata_a2a_client import AgentConfig, EmailUserResolver, GoodDataAgent, PerUserJwt

   config = AgentConfig.from_env()
   auth = PerUserJwt(
       kid="portal-prod",
       private_key=vault.get("gooddata-signing-key"),
       users=EmailUserResolver(lookup_token=vault.get("gooddata-user-lookup-token")),
   )
   agent = GoodDataAgent(config, auth=auth)
   answer = await agent.ask("Which channel grew fastest?", user="jane@example.com", thread="portal:42")
   ```

   Or set `GOODDATA_JWT_KID` and `GOODDATA_JWT_PRIVATE_KEY_FILE`; `GoodDataAgent.from_env()` then
   signs per user and uses `GOODDATA_TOKEN` only to look users up by email.

4. **Check it:** `gd-a2a doctor --as jane@example.com`.

How users are found is up to you: `EmailUserResolver` looks the email up in GoodData,
`MappingUserResolver` takes a dict or a function, and any object with an async
`resolve(user, context)` method works. A key held in a KMS that never leaves it can sign through
`PerUserJwt(signer=...)`.

To rotate, register the new key next to the old one, move your signer to it, and delete the old
key once its last tokens have expired (15 minutes):

```bash
gd-a2a setup jwk rotate --old-kid portal-prod --new-kid portal-prod-2 --cert new.cert.pem
gd-a2a setup jwk delete --kid portal-prod
```

## Answers

`ask()` returns an `Answer`:

| Field | What it holds |
|---|---|
| `text` | The written answer, with object ids replaced by titles |
| `state` | `completed`, `input-required` (the agent asks something back), `failed`, ... |
| `needs_input` | True when the agent waits for the user's reply; send it on the same thread |
| `charts` | Each chart with its columns, rows, formatted rows and row labels |
| `questions`, `suggestions` | Structured clarifying questions and follow-up suggestions |
| `objects` | Workspace objects the agent found |
| `extras`, `unhandled` | Artifacts read by your own readers, and artifacts nothing read |
| `provenance` | Protocol version, endpoint, agent, auth mode, latency, retries |
| `error` | Set when the turn failed and `safe=True` was passed |

`to_markdown(answer)` renders it for chat surfaces that show markdown. `stream()` yields progress
events while the agent works (what a chat app shows as "typing"), then the answer.

GoodData may add artifacts the client does not know yet; they are kept in `unhandled`, never
dropped. Read them with your own reader:

```python
agent.register_reader("my-artifact", lambda parts: MyModel.model_validate(parts[0]))
answer.extra("my-artifact")
```

## Conversations

Questions on the same `thread` continue one GoodData conversation. The default store keeps
conversations in memory for 24 hours. When several instances of your service share the load,
use Redis:

```python
from gooddata_a2a_client import RedisStore
agent = GoodDataAgent(config, auth=auth, store=RedisStore(url="redis://..."))
```

The store keeps only GoodData's conversation and task ids under a hashed key; no question, answer
or credential is stored. `await agent.forget(user=..., thread=...)` starts a thread afresh.

## Errors

Every error is a `GoodDataAgentError` with `user_message`, safe to show the end user, and
`detail` for diagnosis. `detail`, and so `str(error)`, can hold GoodData's response, which can
quote the question or the answer: where conversations must stay out of your logs, log the error's
type and `answer.provenance.trace_id` instead. The subclasses tell you what to do:

| Error | Meaning |
|---|---|
| `ConfigError` | The client is configured wrongly |
| `IdentityMissing`, `UserNotFound`, `AuthRejected` | No user given, no matching GoodData user, or the credential was refused |
| `A2ANotEnabled`, `AgentNotFound` | A2A is off for the workspace, or the agent is not available to this user |
| `TurnFailed` | The agent's task failed; `error.answer` holds what arrived before |
| `TurnTimeout`, `StreamClosed`, `TransientError` | Try again later |
| `ProtocolError` | GoodData sent something the client could not read |

Pass `safe=True` to get an `Answer` with `state="failed"` and `error` set instead of an exception.
The client retries only failures where the turn cannot have started, such as a refused connection.

## Know what your calls did

Every request carries `User-Agent: gooddata-python-sdk/<version> gooddata-a2a-client/<version>`,
so GoodData can tell this client's traffic apart. Each turn starts its own W3C trace
(`traceparent` header); its id is in `answer.provenance.trace_id`. The client logs one line per
turn on the `gooddata_a2a_client.turn` logger, at `INFO` when it completes and at `WARNING` when
it fails. The line holds ids, timings and the error's type, never the question, the answer or
GoodData's response:

```text
A2A turn: trace=13aee8e6... endpoint=... protocol=1.0 context=f152c061-... task=847123a2-... state=completed events=9 first_event_ms=3131 latency_ms=20609 retries=0
```

A failed turn also names its trace and task in the error's `detail`. Quote those ids when you
report a problem to GoodData. `gd-a2a ask --verbose` prints the line to stderr.

## Pin the agent

Without an agent id, GoodData answers with the most recently modified agent each user can access,
so two users may talk to different agents. Set `GOODDATA_AGENT` (or `AgentConfig(agent=...)`) in
production; the client logs a warning when it is missing.

## The gd-a2a command

| Command | What it does |
|---|---|
| `gd-a2a ask "question" [--as USER] [--json]` | Ask once; progress on stderr, markdown or `Answer` JSON on stdout |
| `gd-a2a card` | The agent card and the protocol version that will be used |
| `gd-a2a whoami --as USER` | Who GoodData sees for a user |
| `gd-a2a token --as USER` | A per-user JWT, for debugging |
| `gd-a2a doctor [--as USER]` | Check the setup step by step; print the fix for the first problem |
| `gd-a2a setup jwk generate\|certificate\|register\|list\|rotate\|delete` | Manage the signing key |

Every command reads the `GOODDATA_*` variables. With `--profile`, the host and token come from
that GoodData SDK profile, and the variables fill what it lacks, such as the agent and the JWT key.
`--workspace`, `--agent` and `--protocol` override both.

Exit codes: `0` answered (also when the agent asks a question back), `1` the task failed, `2` usage
or configuration error, `3` authentication, `4` A2A not enabled or agent not found, `5` timeout,
closed stream, transient or protocol error, `6` a doctor check failed.

## Security

- **Your private key stays with you.** The client reads it into memory to sign, or calls your
  `signer`, and never logs, prints or sends it. GoodData only ever receives the certificate.
  `setup jwk register` and `rotate` read a certificate and refuse a file holding a private key.
- **The key can act as anyone.** A registered key signs a valid token for any user of the
  organization, admins included. Guard it like an admin credential: keep it in a vault or KMS, and
  give it only to the service that signs.
- **Short-lived tokens.** Each JWT names one GoodData user (`sub`), lives 15 minutes, carries a
  unique `jti`, and is cached per user until shortly before it expires. GoodData checks it against
  your registered key and applies that user's permissions and data filters.
- **One credential per request.** A credential travels only in its own request's headers; no
  token is set on the shared HTTP client, so one client can serve many users safely.
- **No secrets in output.** Tokens, JWTs and private keys are scrubbed from log records, error
  messages and reprs. `gd-a2a token` prints a JWT on purpose; treat it like a password.
- **Separate the lookup token.** In per-user mode the API token is used only to find users by
  email. Give it the least access that allows listing users, and never use it for questions.
- **Keep clocks right.** GoodData checks the JWT's issue and expiry times; a skewed clock on your
  servers causes refused tokens.
- **Choose what the agent may do.** The agent's skills decide what it can change in the
  workspace. For a chat surface that only answers questions, give the agent read-only skills, as
  the example agent does.
- **Revoke by deleting the key.** After `gd-a2a setup jwk delete`, GoodData no longer has the key
  to check tokens against and refuses tokens signed with it. If a key leaks, delete it and rotate.

## Development

Tests run offline against recorded streams: `make test` in this directory. The live tests in
`tests/live/` talk to a real organization and are skipped unless you opt in:

```bash
GOODDATA_A2A_LIVE=1 GOODDATA_HOST=... GOODDATA_TOKEN=... GOODDATA_WORKSPACE=... \
    uv run pytest tests/live -v
```

They use the example agent unless `GOODDATA_AGENT` names another, and need a workspace with a
Net Sales metric and products, like GoodData's ecommerce demo. The per-user test also needs
`GOODDATA_JWT_KID`, `GOODDATA_JWT_PRIVATE_KEY_FILE` and `GOODDATA_A2A_LIVE_USER`.
