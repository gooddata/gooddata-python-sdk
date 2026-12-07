---
title: "Go to Production"
linkTitle: "Go to Production"
weight: 3
---

Go through this list before your users get the integration.

## Identity and keys

- [ ] Each question runs as its end user (`PerUserJwt` or `BearerPassthrough`), not as a shared token.
- [ ] The private key is in your vault or KMS. It can sign for any user, admins included: guard it
      like an admin credential. A key that never leaves the KMS signs through `PerUserJwt(signer=...)`.
- [ ] The lookup token can list users and nothing more. It is never used for questions.
- [ ] Your servers' clocks are synchronized. A skewed clock gets tokens refused.
- [ ] You know how to rotate: `gd-a2a setup jwk rotate`, then `gd-a2a setup jwk delete` for the old
      key after 15 minutes. If a key leaks, delete it at once and rotate.

## Agent

- [ ] `GOODDATA_AGENT` is set. Without it, two users may get different agents.
- [ ] The agent has read-only skills, unless your users should make changes.
- [ ] A `WritePolicy` is set: `read_only=True`, or `confirm=` with a real confirmation step.
- [ ] `gd-a2a doctor --as <user>` passes for a user of each role you serve.

## Running several instances

- [ ] Conversations are in a shared store (`RedisStore` or `SqlStore`).
- [ ] With `SqlStore`, a scheduled job runs `await store.purge_expired()`.
- [ ] If changes are allowed, one instance runs, or each conversation goes to the same instance
      (sticky sessions). Otherwise a confirmed change can run twice.

## Surfaces

- [ ] **Chat bots** acknowledge the event at once, run the turn in `BackgroundTurns`, and call
      `await turns.aclose(timeout_s=10)` on shutdown.
- [ ] **MCP** runs as `as_mcp_server(...).streamable_http_app()` in your ASGI app, with a
      `token_verifier` and `identity_from`. stdio is for one person on their own machine.
- [ ] **LangGraph Server**, or any server that fills `configurable` from the request: pass
      `user_from=` that reads the user your server authenticated.

## Observability

- [ ] You collect the `gooddata_a2a_client.turn` logger: one line per turn, `INFO` when it
      completes, `WARNING` when it fails.
- [ ] With OpenTelemetry, pass `instrumentation=OtelInstrumentation()` (`otel` extra). Question text
      is recorded only with `record_prompts=True`.
- [ ] You keep the trace id with each answer and error you show.

## Upgrades

- [ ] Pin the exact version while the package is alpha.
- [ ] Before upgrading, read the release notes and run `smoke.py` and your own tests.
- [ ] Content GoodData adds later is kept in `answer.unhandled`, never dropped. Read it with
      `agent.register_reader()` when you need it.

## Reporting a problem

Send GoodData support:

- the package version (`pip show gooddata-a2a-client`);
- the output of `gd-a2a doctor --as <user>`;
- the trace id, and the time of the question.

Never send tokens, private keys or the output of `gd-a2a token`.
