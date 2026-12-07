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
- **Several workspaces.** `FederatedAgent` routes a question to the workspaces that hold the data,
  asks them in parallel and puts the answers side by side.
- **Chat and portal output.** Renderers turn an answer into Markdown, a Teams Adaptive Card,
  Slack blocks or a Vega-Lite chart; helpers pace progress updates and run turns in the
  background of a web handler.
- **A tool for your agent framework.** One call turns the agent into an OpenAI or Anthropic
  tool, a LangChain tool, a LangGraph node or an MCP server. Your code says who the user is; the
  model never does.
- **Setup and diagnosis.** The `gd-a2a` command registers your signing key once per organization
  and checks the whole chain for a given user.

## Install

```bash
pip install gooddata-a2a-client            # runtime
pip install "gooddata-a2a-client[redis]"   # conversation store shared by several instances
pip install "gooddata-a2a-client[admin]"   # gd-a2a setup jwk (uses gooddata-sdk)
pip install "gooddata-a2a-client[otel]"    # spans and measurements to OpenTelemetry
pip install "gooddata-a2a-client[sql]"     # conversation store in PostgreSQL or SQLite
pip install "gooddata-a2a-client[langchain]"  # LangChain tool
pip install "gooddata-a2a-client[langgraph]"  # LangGraph node
pip install "gooddata-a2a-client[mcp]"        # MCP server (MCP Python SDK 2.x)
```

The OpenAI and Anthropic tools need no extra.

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
`sync_script.py` and `per_user.py`. `smoke.py` runs one short check of each surface (asking,
streaming, the guards, every tool adapter and the MCP server) against the bundled fake server, or
with `--live` against your organization, and prints one line per check.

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

### Rotating the signing key

To rotate, register the new key next to the old one, move your signer to it, and delete the old
key once its last tokens have expired (15 minutes):

```bash
gd-a2a setup jwk rotate --old-kid portal-prod --new-kid portal-prod-2 --cert new.cert.pem
gd-a2a setup jwk delete --kid portal-prod
```

### A GoodData token your platform already holds

When your platform logs its users in to GoodData itself, through GoodData's OIDC or OAuth, and
keeps each user's access token, pass that token through instead of signing one:

```python
from gooddata_a2a_client import BearerPassthrough

async def gooddata_token(user):
    return await sessions.gooddata_access_token(user)   # your platform's token for this user

agent = GoodDataAgent(config, auth=BearerPassthrough(gooddata_token))
answer = await agent.ask("Which channel grew fastest?", user="jane@example.com", thread="portal:42")
```

`token_from` may be sync or async and is called on every request, so a refreshed token is used at
once; the client never stores it. When it returns None the call is refused with `IdentityMissing`.
To keep conversations per GoodData user, the client looks up the user each token belongs to
(`/api/v1/profile`) and caches the answer for 15 minutes under a hash of the token. Pass
`resolve_user=False` to skip the lookup and key conversations by the `user` you pass.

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

## Show it in Teams, Slack or a portal

Each renderer takes an `Answer` or a `FederatedAnswer`:

```python
from gooddata_a2a_client import to_adaptive_card, to_slack_blocks, to_vega_lite

card = to_adaptive_card(answer)                 # Teams: one Adaptive Card 1.5
activity_attachments = [card.to_attachment()]

message = to_slack_blocks(answer, button_data={"thread_ts": thread_ts})
try:
    await slack.chat_postMessage(channel=channel, text=message.text, blocks=list(message.blocks))
except SlackApiError:                           # Slack refused a chart or table block
    await slack.chat_postMessage(channel=channel, text=message.text, blocks=list(message.fallback_blocks))

spec = to_vega_lite(answer.charts[0])           # portal or notebook: vega-embed or Altair
```

- **Teams** charts use Teams' own `Chart.*` elements, with the rows as a table fallback for clients
  that cannot draw them. More than 60 points or 8 series is shown as a table.
- **Slack** charts are `data_visualization` blocks with the rows in a sortable `data_table`. The
  renderer applies Slack's limits (20 categories, 12 series, 2 charts per message, 200 table rows,
  and others) and says in the message what it left out.
- **Buttons.** Clarifying questions, suggestions and workspace choices become buttons. A Teams
  button posts its text back as an ordinary message; a Slack button's `value` is JSON with the
  `text` to send as the user's next question, plus your `button_data`. Its `action_id` matches
  `render.slack.ACTION_ID_PATTERN`.
- **Vega-Lite** covers bar, column, line, area, pie, donut and scatter. Any other chart comes back
  with `fallback="table"` and no spec.

The renderers import no Teams, Slack or Vega library.

## Chat surfaces

A chat platform wants its event acknowledged in seconds, and a GoodData turn takes longer. Three
helpers cover the usual pattern:

```python
from gooddata_a2a_client import BackgroundTurns, Heartbeat
from gooddata_a2a_client.surfaces import throttle

turns = BackgroundTurns()

async def handle(event):                        # your aiohttp or FastAPI handler
    turns.start(answer_in_thread(event), on_error=apologise)
    return web.Response(status=202)             # FastAPI: Response(status_code=202)

async def answer_in_thread(event):
    async with Heartbeat(send_typing, interval_s=20):
        async for item in throttle(agent.stream(event.text, user=event.user, thread=event.thread)):
            ...                                 # show Progress, then the Final answer

# on shutdown
await turns.aclose(timeout_s=10)
```

- `throttle()` passes a turn's events through and drops progress lines that come faster than one
  every 3 seconds, or repeat the last one. A federated ask is paced as a whole, since its lines
  usually edit one message, and its workspaces take turns.
  `ProgressThrottle` is the same logic for code that is not a stream.
- `Heartbeat` calls `send()` every interval while the block runs; a failing `send()` is logged,
  never raised into the turn.
- `BackgroundTurns` keeps a reference to every task, logs a failure by its type (the turn has
  logged its trace and task ids; any other exception keeps its traceback), hands the error to
  `on_error`, and on `aclose()` waits, then cancels what is still running.

## Conversations

Questions on the same `thread` continue one GoodData conversation. The default store keeps
conversations in memory for 24 hours. When several instances of your service share the load,
use Redis:

```python
from gooddata_a2a_client import RedisStore
agent = GoodDataAgent(config, auth=auth, store=RedisStore(url="redis://..."))
```

Or a PostgreSQL or SQLite database you already run, with its async driver (`asyncpg` or
`aiosqlite`):

```python
from gooddata_a2a_client import SqlStore

store = SqlStore("postgresql+asyncpg://...")
await store.create_tables()          # or create the table with your own migrations
agent = GoodDataAgent(config, auth=auth, store=store)
```

`SqlStore` keeps the same keys and JSON as `RedisStore` in one table, `gd_a2a_conversations`
(`table_prefix=` changes the prefix). Expired rows read as missing; delete them with
`await store.purge_expired()`, for example from a scheduled job. Pass `engine=` to reuse an
`AsyncEngine` you already have. Other databases are refused with `ConfigError`.

The store keeps GoodData's conversation id under a hashed key, with the count of clarifying
questions in a row when a `ClarificationPolicy` is set, and the kind and title of a proposed
change when a `WritePolicy` is set; no answer or credential is stored.
`await agent.forget(user=..., thread=...)` starts a thread afresh.

## Several workspaces

When a tenant's data lives in several workspaces with different data models, `FederatedAgent`
routes each question to the workspaces that hold the data, asks them in parallel as the user, and
puts the answers side by side, naming where each came from. Numbers are never combined across
workspaces: there is no join, sum or comparison between them.

```python
from gooddata_a2a_client import FederatedAgent, WorkspaceRef, WorkspaceSet
from gooddata_a2a_client.federation import KeywordRouter

federated = FederatedAgent(
    agent,
    WorkspaceSet.of(
        WorkspaceRef(id="sales", title="Sales", covers="Orders, revenue and discounts"),
        WorkspaceRef(id="support", title="Support", covers="Tickets and response times"),
    ),
    router=KeywordRouter({"sales": ["revenue", "orders"], "support": ["tickets", "response time"]}),
    workspace_timeout_s=120,
)
answer = await federated.ask("Revenue and open tickets last month", user=user, thread=thread)
print(answer.merged_text)                # each workspace's answer under its title
answer.answers_by_workspace["sales"]     # the full Answer of one workspace
answer.coverage                          # answered, needs_input, failed, skipped
```

- **The workspaces.** `WorkspaceSet.of(...)` lists them. `WorkspaceSet.from_directory(directory,
  name=..., where=...)` and `WorkspaceSet.children_of(directory, parent_id)` read them per user from
  a `WorkspaceDirectory`, so a user is only ever routed to workspaces they can open. The directory
  also writes each workspace's routing description from its datasets and metrics.
- **Routing.** `RuleRouter` (regular expressions), `KeywordRouter` (words per workspace, or
  `KeywordRouter.from_profiles(...)`) and `LlmRouter(llm)`, which calls your own LLM: the package
  ships none. When no workspace fits, the answer has `state="input-required"` and asks the user to
  choose; their reply is answered with the original question.
- **Combining.** `TemplateSynthesizer`, the default, lists each answer under its workspace title.
  `LlmSynthesizer(llm)` writes one text with your LLM; its text is checked, and if it names a number
  that no workspace gave or leaves out a workspace, the template text is used.
- **Follow-ups.** On the same thread, the next question goes to the workspaces that answered last,
  each continuing its own GoodData conversation; pass `reroute=True` to route again. A workspace
  that asked a clarifying question receives the reply alone. Failed workspaces drop out.
- **Limits.** At most four workspaces are asked at once (`max_concurrency`). A workspace that
  exceeds `workspace_timeout_s` is reported as failed and the others still answer
  (`state="partial"`). A workspace is never asked twice for one question.

Every workspace turn of one question joins one trace, `answer.trace_id`. `FederatedAgentSync`
and `WorkspaceDirectorySync` are the blocking versions.

## Policies

```python
from gooddata_a2a_client import ClarificationPolicy, GuardrailBlocked, Hooks

def no_salaries(question, context):
    if "salary" in question.lower():
        raise GuardrailBlocked("I can't answer questions about salaries.")
    return question

agent = GoodDataAgent(
    config,
    clarification=ClarificationPolicy(max_rounds=2),
    hooks=Hooks(before_send=no_salaries),
)
```

- `ClarificationPolicy(max_rounds=2)` stops a third clarifying question in a row with
  `ClarificationLimit` and forgets the conversation. `auto_answer=single_option` answers a question
  that has only one option for the user, within the same `ask()`.
- `Hooks(before_send=..., after_receive=...)`: `before_send` may rewrite the question or raise
  `GuardrailBlocked` before anything is sent; `after_receive` changes the answer your caller gets.

### Changes in GoodData

The agent can create alerts, and with the matching skills metrics and dashboards. It proposes
first: the answer carries the proposal (an `alert-proposal` artifact, with text such as "Should I
create this alert?") and the next "yes" on that conversation makes the change. `WritePolicy`
checks that follow-up before anything is sent:

```python
from gooddata_a2a_client import WritePolicy, detect_write_intent

agent = GoodDataAgent(config, write=WritePolicy(read_only=True))   # never make changes

async def confirm(intent):                                           # or decide each time
    return await ask_user_in_chat(f"Create {intent.kind} '{intent.summary}' in GoodData?")

agent = GoodDataAgent(config, write=WritePolicy(confirm=confirm))
```

- `detect_write_intent(answer)` returns the proposed change (`kind`, `artifact`, `summary`), for
  showing a confirmation of your own.
- GoodData's agent reads the follow-up with a language model, so any wording can carry the change
  out. Every follow-up while a proposal is pending is checked: with `read_only=True` the change is
  never allowed, with `confirm` your function is asked each time.
- When the change is not allowed, nothing is sent on that conversation. A follow-up that plainly
  asks to go ahead ("yes", "OK, create it", "go ahead") raises `WriteRefused`, or with `safe=True`
  returns a failed answer, and the proposal stays pending. Any other follow-up ("what does it
  watch?", "Yes please create the alert for me now") is sent as the first message of a new
  conversation, where there is no proposal to carry out. Pass `is_execution=` to decide which
  follow-ups are refused, for buttons or other languages.
- A clarification `auto_answer` never answers a proposal.

## Use it as a tool in your agent framework

If your orchestrator is an agent that calls tools, give it GoodData as one tool. Every builder
works on `GoodDataAgent` and `FederatedAgent` and returns a tool named `ask_analytics` that takes
only the question.

**Your code says who the user is, never the model.** The user, and the thread to continue, come
from your session or the framework's run config. A tool call that passes `user`, `email`, `token`
or a similar argument is refused and nothing is sent to GoodData. The model chooses only the
question; with `spec=tool_spec(workspace_arg=True)` (from `gooddata_a2a_client.adapters`), it
may also name a workspace.

Tool calls do not raise for GoodData's failures: the model gets the error's `user_message` as the
tool's text and can tell the user. When GoodData asks back, the text carries its question, and the
tool's description tells the model to call again with the user's reply.

### OpenAI

```python
tool = agent.openai_tool()                   # flavor="responses" for the Responses API
response = await openai.chat.completions.create(model=MODEL, messages=messages, tools=[tool.definition])
message = response.choices[0].message
messages.append(message)
for call in message.tool_calls or []:
    content = await tool.dispatch(call, user=session.user, thread=chat_id)
    messages.append({"role": "tool", "tool_call_id": call.id, "content": content})
```

### Anthropic

```python
tool = agent.anthropic_tool()
response = await anthropic.messages.create(model=MODEL, max_tokens=1024, messages=messages, tools=[tool.definition])
results = [
    await tool.dispatch(block, user=session.user, thread=chat_id)
    for block in response.content
    if block.type == "tool_use"
]
messages += [{"role": "assistant", "content": response.content}, {"role": "user", "content": results}]
```

`dispatch()` returns what goes back to the model: the tool message content for OpenAI, the
`tool_result` block for Anthropic. `run()` returns the full `ToolOutput` instead, with the charts,
the clarifying questions and the `Answer`, for rendering them in your own UI.
`GoodDataAgentSync` has the same two builders without `await`.

### LangChain

```python
tool = agent.as_langchain_tool()
# give `tool` to your LangChain agent, then run it with the user in the config
await graph.ainvoke(inputs, config={"configurable": {"user": session.user, "thread_id": chat_id}})
```

The user comes from `configurable["user"]` and the thread from `configurable["thread_id"]`; pass
`user_from=` or `thread_from=` to read them elsewhere in the config. When the graph runs behind a
server that fills `configurable` from the request, such as LangGraph Server, whoever calls that API
can set `user`: pass a `user_from=` that reads the user your server authenticated instead. The model reads the answer's
text; the `ToolMessage` artifact holds `ToolOutput.to_json()`. A failure becomes a `ToolMessage`
with `status="error"`.

### LangGraph

```python
from langgraph.graph import END, START, StateGraph
from gooddata_a2a_client.adapters.langgraph import GoodDataGraphState, route_on_clarification

class State(GoodDataGraphState):
    question: str

builder = StateGraph(State)
builder.add_node("gooddata", agent.as_langgraph_node())
builder.add_node("ask_user", ask_user)
builder.add_edge(START, "gooddata")
builder.add_conditional_edges("gooddata", route_on_clarification, {"ask_user": "ask_user", "done": END})
graph = builder.compile(checkpointer=checkpointer)

config = {"configurable": {"user": session.user, "thread_id": chat_id}}
result = await graph.ainvoke({"question": "Top products by revenue"}, config)
```

The node asks `state["question"]` and writes `gd_text`, `gd_charts`, `gd_pending` (what GoodData
asked back, if anything), `gd_error` and `gd_conversations`. Progress goes to LangGraph's custom
stream. The agent's store stays the source of truth; `gd_conversations` keeps a copy of each
conversation in the checkpoint, under its conversation key, so after a restart with an in-memory
store a conversation continues where the checkpoint left it, a pending change included. A copy
goes back only to the same user, workspace and agent, and only within the agent's
`conversation_ttl_s`. After `agent.forget()`, also clear `gd_conversations` in the thread's state
(for example with `graph.update_state()`), or the next turn puts the conversation back. A
`FederatedAgent` node does not put its conversation back after a restart yet.

### MCP

```python
from gooddata_a2a_client.adapters.mcp_server import verified_subject

server = agent.as_mcp_server(identity_from=verified_subject, token_verifier=verifier, auth=auth_settings)
app.mount("/", server.streamable_http_app())  # your ASGI app; or: await agent.serve_mcp(identity_from=...)
```

The server offers two tools: `ask_analytics`, which like the other builders takes only the
question unless you pass `spec=tool_spec(workspace_arg=True)`, and `list_workspaces`, which lists
the workspaces the caller can open, with their titles and descriptions. The user comes from
`identity_from(ctx)`, which reads the verified request context: `verified_subject` returns the
subject of the access token your `token_verifier` accepted (it assumes one token issuer). A call
with any argument the tool does not declare is refused before anything is sent, including a
`user`. Progress lines go to the client as MCP progress notifications, at most one every
`progress_interval_s` seconds (3 by default).

Follow-ups continue a conversation within one MCP session that the transport created and checks
(`Mcp-Session-Id` on the session-based protocol). On the sessionless protocol (`2026-07-28`) and
on stdio there is no such session, so each question stands alone unless you pass `thread_from=`
reading a conversation id from the request. Claude Code, for one, speaks `2026-07-28` on both
transports. So the default description tells the model to make each question stand on its own,
and to repeat the original question with the user's reply when GoodData asks back
(`adapters.mcp_server.ASK_DESCRIPTION`); pass your own `spec` to change it.

`serve_mcp()` is for a single process: Streamable HTTP with `identity_from`, or stdio, which has
no verified caller and so runs only with a fixed `user=`, for one person on their own machine.
Anywhere else, mount `streamable_http_app()` in your own app as above.

### Changes from a tool

A model calls tools without a person reading each call, so a builder refuses an agent whose
`WritePolicy` would let a proposed change through unchecked: it raises `ConfigError` unless the
agent has `WritePolicy(read_only=True)` or `WritePolicy(confirm=...)`, and an agent with no
`WritePolicy` counts as unchecked. Pass `allow_writes=True`
to accept that the model may carry out changes GoodData proposes, such as creating an alert.

The agent runs one turn of a conversation at a time, but only within its own process. If writes
are on and several instances share a Redis or SQL store, run one instance, or route each
conversation to the same instance (sticky sessions). Otherwise two turns of one conversation can
run at once on two instances, and a confirmed change can be carried out twice.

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
| `ClarificationLimit`, `GuardrailBlocked`, `WriteRefused` | A policy stopped the turn; see [Policies](#policies) |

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

With the `otel` extra, pass `OtelInstrumentation()` to send spans and measurements to the
OpenTelemetry SDK you configured:

```python
from gooddata_a2a_client import GoodDataAgent, OtelInstrumentation

agent = GoodDataAgent(config, auth=auth, instrumentation=OtelInstrumentation())
```

A turn is a `gooddata.a2a.turn` span with `auth`, `resolve`, `stream` and `enrich` children, and a
federated ask is one trace with a turn span per workspace. The trace id is the one in
`traceparent` and `provenance.trace_id`, so your traces and GoodData's name the same turn. Spans
carry the workspace, the agent, the A2A context and task ids and a hash of the user; the question
text only with `OtelInstrumentation(record_prompts=True)`. Errors are recorded by type and
redacted message, without stack traces.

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
- **The model never names the user.** Tools built for agent frameworks take the user from your
  code and refuse a tool call that tries to pass one, so a prompt cannot make GoodData answer as
  someone else. They refuse an unguarded write policy unless you pass `allow_writes=True`.
- **Passed-through tokens are not kept.** `BearerPassthrough` asks your code for the token on
  every request. The user lookup caches only the GoodData user id, under a hash of the token.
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
