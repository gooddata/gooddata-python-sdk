# (C) 2026 GoodData Corporation
"""Show the agent's progress while it works, then the answer: what a chat app shows as "typing".

python stream.py "Net Sales by month"
"""

import asyncio
import sys

from gooddata_a2a_client import Final, GoodDataAgent, Progress, to_markdown


async def main(question: str) -> None:
    async with GoodDataAgent.from_env() as agent:
        # safe=True turns errors into a final answer with state "failed" and a message you can show.
        async for event in agent.stream(question, safe=True):
            if isinstance(event, Progress):
                print(f"… {event.text}", file=sys.stderr)
            elif isinstance(event, Final):
                print(to_markdown(event.answer))


if __name__ == "__main__":
    asyncio.run(main(" ".join(sys.argv[1:]) or "Net Sales by month"))
