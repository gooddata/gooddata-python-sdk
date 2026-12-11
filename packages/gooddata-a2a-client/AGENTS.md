# gooddata-a2a-client

A client for GoodData's AI agent over A2A, for customers who put GoodData into their own
orchestrator. It propagates the end user's identity per call (static token or per-user JWT),
runs one streamed A2A turn on the official `a2a-sdk`, reads GoodData's artifacts into a typed
`Answer`, and keeps conversation state per thread. On top of the turn it asks several workspaces
at once, renders answers for chat surfaces and portals, and applies the caller's policies. It
also hands the agent to agent frameworks as one tool or node. The `gd-a2a` CLI covers one-time
setup and diagnosis.

## Owns

- Identity propagation: auth providers and user resolvers (never logging users in), including
  passing through a GoodData token the caller's platform already holds
- A2A transport on `a2a-sdk` 1.x (protocol 1.0, falling back to 0.3)
- The `Answer` model and the readers for GoodData's artifacts
- Conversation stores (in memory, Redis, SQL), including the state of federated threads
- Federation: routing a question to a user's workspaces, asking them in parallel, and putting
  their answers side by side; the workspace directory those routers read
- Rendering answers as Markdown, Vega-Lite specs, Teams Adaptive Cards and Slack Block Kit, as
  plain JSON
- Chat-surface helpers: progress pacing, heartbeats, acknowledge-then-answer background turns
- Policies around a turn: clarification limits, guardrail hooks, the write policy for changes the
  agent proposes
- Adapters for agent frameworks (`adapters/`): the shared `ask_analytics` tool core, OpenAI and
  Anthropic tool definitions, a LangChain tool, a LangGraph node and an MCP server, built through
  `agent.openai_tool()`, `anthropic_tool()`, `as_langchain_tool()`, `as_langgraph_node()` and
  `as_mcp_server()` / `serve_mcp()`
- The `Instrumentation` protocol and its OpenTelemetry adapter
- The `gd-a2a` CLI

## Does NOT Own

- The agent and the A2A server — those live in GoodData's backend
- Whether a user may change something in GoodData — GoodData's permissions decide; `WritePolicy`
  only checks, on this side, a follow-up to a change the agent proposed
- Creating GoodData users, groups or data filters → `gooddata-sdk`, Terraform, SCIM
- Platform access beyond the A2A turn → `gooddata-sdk`. The exceptions are the reads this
  package needs around a turn: object titles (`enrich.py`), users (`identity/users.py`), the
  workspace directory with its datasets, metrics and agents (through the internal
  `rest.EntityClient`), the user id behind a passed-through token (`/api/v1/profile`, in
  `identity/profile.py`), and the checks of `gd-a2a doctor` (`diagnostics.py`). They call the
  entities API on `httpx` directly: the reads around a turn are signed with the end user's own
  credential, which the SDK's client does not do per call, and the doctor runs without the
  `admin` extra. Anything that writes, or reads other
  metadata (dashboards, permissions, layouts), belongs in `gooddata-sdk`. `EntityClient` has no
  public accessor.
- Joining or computing numbers across workspaces — each workspace answers for itself
- An LLM provider — routers and synthesizers take the caller's own callable; the adapters return
  tool definitions and results, and the caller makes the model calls
- Running the caller's agent loop or hosting its agent — the caller's framework does that.
  `serve_mcp()` only runs the package's own MCP server in one process; anything larger mounts
  `as_mcp_server().streamable_http_app()` in the caller's app
- Posting to Teams or Slack, or hosting a bot endpoint — the caller's app does that with the JSON
  the renderers return

## Rules

- **Token per call.** A credential is resolved for every request and travels in that request's
  headers only; one client serves many end users. Never set a token on a shared HTTP client.
- **No secrets in output.** Tokens, JWTs and private keys never appear in logs, reprs or exception
  text. Build errors through `errors.py`, which scrubs them.
- **Runtime path stays light.** `gooddata-sdk` is the `admin` extra and only admin helpers import
  it; `redis` is the `redis` extra; `opentelemetry-api` is the `otel` extra and only
  `OtelInstrumentation` imports it; `sqlalchemy` is the `sql` extra and only `store/sql.py`
  imports it; `langchain-core`, `langgraph` and `mcp` are the `langchain`, `langgraph` and `mcp`
  extras and only their adapter modules import them. `import gooddata_a2a_client` must import none
  of them, nor `gooddata_api_client`, `openai` or `anthropic`, and must not start an event loop (a test checks
  this, and that no adapter module is loaded). Builders import their adapter module when called
  (`_tool_methods.load_adapter`); the sync tool wrappers live in `sync.py` and import no adapter
  module. `SqlStore` is exported lazily and kept out of `__all__`. A missing adapter or store
  extra raises `ConfigError` through `_extras.requires_extra`, worded like the older extras'
  errors.
- **The model never chooses the user.** Adapters take the end user from the caller's code or the
  framework's run config. A tool call carrying a user-like argument (`adapters._core.RESERVED_ARGS`)
  is refused before anything is sent. Builders refuse an agent whose `WritePolicy` is unguarded
  unless `allow_writes=True`. Every tool adapter runs the shared contract tests in
  `tests/adapter_contract.py`; the LangGraph node takes no model arguments and covers the same rules
  in its own tests. The MCP server reads the user from the verified request context
  (`identity_from`), refuses any undeclared argument in a middleware because MCP's validation would
  silently drop it, continues a conversation only on a session the transport checks, and serves
  stdio only with a fixed `user=`.
- **Renderers return JSON.** They import no Teams, Slack or Vega library; their tests validate the
  output against vendored schemas or Slack's documented limits.
- **Async core, sync facade.** Network code is `async` on `httpx`; the sync wrapper runs it on a
  private loop. A turn and a federated ask run in a task of their own, so nothing they hold open
  outlives a caller that stops reading early.
- **Unknown artifacts are kept, never dropped.** Readers tolerate missing fields; branch on the task
  state, never on whether questions were found.
- **Prompts stay out of telemetry.** Question text is recorded only with `record_prompts=True`;
  errors are recorded by type and redacted message.
- Tests run offline on recorded JSON streams and `httpx.MockTransport`. Async tests use the anyio
  pytest plugin (`pytest.mark.anyio`). Live tests are opt-in through environment variables.

**Depends on**: `a2a-sdk`, `httpx`, `pydantic`, `pyjwt[crypto]`. Optional: `redis`, `gooddata-sdk`,
`opentelemetry-api`, `sqlalchemy[asyncio]`, `langchain-core`, `langgraph`, `mcp`.
