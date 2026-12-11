---
title: "A2A Client Overview"
linkTitle: "A2A Client Overview"
weight: 15
---

GoodData A2A Client (`gooddata-a2a-client`) puts GoodData's AI agent into your own application:
a portal copilot, an assistant, a Teams or Slack bot, or an agent framework. It talks to the agent
over [A2A](https://a2a-protocol.org/) as each of your users, so GoodData applies that user's
permissions and data filters.

Status: **alpha**. The API may change before 1.0.

## What you get

| Feature | What it does |
|---|---|
| Identity per user | Signs a short-lived token for each of your users. |
| Typed answers | Text, charts with their rows, clarifying questions and suggestions. |
| Conversations | Follow-ups continue the same conversation, also across restarts. |
| Chat output | Markdown, Teams Adaptive Cards, Slack blocks and Vega-Lite charts. |
| Agent framework tools | OpenAI, Anthropic, LangChain, LangGraph and MCP. |
| Several workspaces | Asks the workspaces that hold the data and shows the answers side by side. |
| `gd-a2a` command | Registers your signing key and checks the setup. |

## Requirements

- Python 3.11 or later.
- A GoodData Cloud organization with A2A enabled in the workspaces you want to ask.
- An AI agent in that organization, and its id.

## Installation

```bash
pip install gooddata-a2a-client
```

Add the extras your stack needs, comma-separated, for example `"gooddata-a2a-client[langgraph,redis]"`:

| Extra | Adds |
|---|---|
| `langchain` | LangChain tool |
| `langgraph` | LangGraph node |
| `mcp` | MCP server |
| `redis` | Conversation store in Redis |
| `sql` | Conversation store in PostgreSQL or SQLite |
| `otel` | OpenTelemetry spans and measurements |
| `admin` | `gd-a2a setup jwk`, to register your signing key |

The OpenAI and Anthropic tools need no extra.

## From first try to production

1. [Try and Test](../a2a-client/test/): run it offline, then against your organization.
2. [Implement](../a2a-client/implement/): identity, conversations, answers, writes and errors.
3. [Go to Production](../a2a-client/production/): the checklist before your users get it.

The package [README](https://github.com/gooddata/gooddata-python-sdk/tree/master/packages/gooddata-a2a-client)
is the full reference, and [`examples/`](https://github.com/gooddata/gooddata-python-sdk/tree/master/packages/gooddata-a2a-client/examples)
has runnable scripts.
