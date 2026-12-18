# (C) 2026 GoodData Corporation
"""Ask one question and print the answer as markdown.

export GOODDATA_HOST=https://analytics.example.com GOODDATA_TOKEN=... GOODDATA_WORKSPACE=...
export GOODDATA_AGENT=a2a-client-example
python ask.py "Top products by revenue"
"""

import asyncio
import sys

from gooddata_a2a_client import GoodDataAgent, to_markdown


async def main(question: str) -> None:
    async with GoodDataAgent.from_env() as agent:
        answer = await agent.ask(question)
    print(to_markdown(answer))
    for chart in answer.charts:
        print(f"[{chart.title}] {len(chart.rows)} rows, columns: {[c.name for c in chart.columns]}")


if __name__ == "__main__":
    asyncio.run(main(" ".join(sys.argv[1:]) or "Top products by revenue"))
