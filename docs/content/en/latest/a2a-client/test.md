---
title: "Try and Test"
linkTitle: "Try and Test"
weight: 1
---

Four steps: offline first, then your organization, then your own tests.

## 1. Run it offline

The package ships a fake GoodData server that replays recorded answers. No network, no credentials:

```python
import asyncio

from gooddata_a2a_client import AgentConfig, GoodDataAgent, to_markdown
from gooddata_a2a_client.testing import FakeGoodDataServer


async def main() -> None:
    server = FakeGoodDataServer(streams=["chart_follow_up"])
    config = AgentConfig(host=server.host, token="any", workspace=server.workspace, agent="demo")
    async with server.client() as http, GoodDataAgent(config, http=http) as agent:
        answer = await agent.ask("Top 5 products by revenue", thread="try-1")
        print(to_markdown(answer))


asyncio.run(main())
```

## 2. Check every surface

[`examples/smoke.py`](https://github.com/gooddata/gooddata-python-sdk/blob/master/packages/gooddata-a2a-client/examples/smoke.py)
runs one short check of each part and prints one line per check:

```bash
python smoke.py                    # fake server
python smoke.py --only core,mcp    # selected checks
```

| Check | What it proves |
|---|---|
| `core` | A question and a follow-up continue one conversation. |
| `stream` | Progress arrives, then the answer. |
| `guards` | A tool refuses a model that names a user, and an agent with no write policy. |
| `openai`, `anthropic`, `langchain`, `langgraph`, `mcp` | Each tool adapter answers. |

A check whose extra is not installed is skipped. Exit code: `0` all passed, `1` a check failed,
`2` setup error.

## 3. Connect to your organization

```bash
export GOODDATA_HOST=https://your-org.cloud.gooddata.com
export GOODDATA_TOKEN=...          # a GoodData API token
export GOODDATA_WORKSPACE=...      # the workspace id
export GOODDATA_AGENT=...          # the AI agent id

gd-a2a doctor                      # checks each step and prints the fix for the first problem
gd-a2a ask "Top products by revenue"
```

Then from Python:

```python
async with GoodDataAgent.from_env() as agent:
    answer = await agent.ask("Top products by revenue", thread="chat-42")
    follow_up = await agent.ask("Only the top 3 of those", thread="chat-42")
```

To run the smoke checks against your organization, add `--live`. Each live check is a real question
to your agent; the script waits 30 seconds between checks and stops at the first failure.

```bash
python smoke.py --live --only core
```

## 4. Test your own code

Use the fake server in your tests. Each request replays the next recorded turn:

```python
server = FakeGoodDataServer(streams=["chart_follow_up", "failed"])
```

| Recorded turn | Use it to test |
|---|---|
| `chart_follow_up` | A chart with its rows, then a follow-up (two turns). |
| `search_results` | Workspace objects the agent found (`answer.objects`). |
| `suggestions_and_unknown` | Suggestions, and content the client does not know (`answer.unhandled`). |
| `input_required_prose_only` | The agent asks back (`answer.needs_input`). |
| `alert_proposal` | The agent proposes a change (`detect_write_intent(answer)`). |
| `failed` | A failed turn (`TurnFailed`). |

## When something fails

1. Run `gd-a2a doctor` (with `--as <user>` for per-user identity). It names the failing step.
2. Every error has `user_message`, safe to show, and `detail`, for diagnosis. `detail` can quote
   the question or the answer, so keep it out of logs where conversations must not be stored.
3. Note the trace id: `answer.trace_id`, or the `[trace ...]` note in the error message.
   GoodData support finds the turn by it.
