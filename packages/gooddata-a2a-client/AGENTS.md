# gooddata-a2a-client

A client for GoodData's AI agent over A2A, for customers who put GoodData into their own
orchestrator. It propagates the end user's identity per call (static token or per-user JWT),
runs one streamed A2A turn on the official `a2a-sdk`, reads GoodData's artifacts into a typed
`Answer`, and keeps conversation state per thread. The `gd-a2a` CLI covers one-time setup and
diagnosis.

## Owns

- Identity propagation: auth providers and user resolvers (never logging users in)
- A2A transport on `a2a-sdk` 1.x (protocol 1.0, falling back to 0.3)
- The `Answer` model and the readers for GoodData's artifacts
- Conversation stores
- The `gd-a2a` CLI

## Does NOT Own

- The agent and the A2A server — those live in GoodData's backend
- Creating GoodData users, groups or data filters → `gooddata-sdk`, Terraform, SCIM
- Platform access beyond the A2A turn and the few entity lookups it needs → `gooddata-sdk`

## Rules

- **Token per call.** A credential is resolved for every request and travels in that request's
  headers only; one client serves many end users. Never set a token on a shared HTTP client.
- **No secrets in output.** Tokens, JWTs and private keys never appear in logs, reprs or exception
  text. Build errors through `errors.py`, which scrubs them.
- **Runtime path stays light.** `gooddata-sdk` is the `admin` extra and only admin helpers import
  it; `redis` is the `redis` extra. `import gooddata_a2a_client` must import neither, and must not
  start an event loop (a test checks both).
- **Async core, sync facade.** Network code is `async` on `httpx`; the sync wrapper runs it on a
  private loop.
- **Unknown artifacts are kept, never dropped.** Readers tolerate missing fields; branch on the task
  state, never on whether questions were found.
- Tests run offline on recorded JSON streams and `httpx.MockTransport`. Async tests use the anyio
  pytest plugin (`pytest.mark.anyio`). Live tests are opt-in through environment variables.

**Depends on**: `a2a-sdk`, `httpx`, `pydantic`, `pyjwt[crypto]`. Optional: `redis`, `gooddata-sdk`.
