# (C) 2026 GoodData Corporation
"""Ask as each of your end users, the way an orchestrator does.

Your orchestrator has already logged its user in and knows their email. The client finds that
user in GoodData, signs a 15-minute JWT for them with your registered key, and GoodData answers
with that user's permissions and data filters. Setup, once per GoodData organization:

    gd-a2a setup jwk generate --kid portal-dev          # development only; production keys live in your KMS
    gd-a2a setup jwk register --kid portal-dev --cert portal-dev.cert.pem
    export GOODDATA_JWT_KID=portal-dev GOODDATA_JWT_PRIVATE_KEY_FILE=portal-dev.private.pem
    gd-a2a doctor --as jane@example.com

    python per_user.py jane@example.com "Top products by revenue"

GOODDATA_TOKEN is then used only to look users up by email. Set REDIS_URL to keep conversations
in Redis, shared by every instance of your service; without it they live in this process.
"""

import asyncio
import os
import sys

from gooddata_a2a_client import (
    AgentConfig,
    ConversationStore,
    EmailUserResolver,
    GoodDataAgent,
    InMemoryStore,
    PerUserJwt,
    RedisStore,
    to_markdown,
)


def store() -> ConversationStore:
    url = os.environ.get("REDIS_URL")
    return RedisStore(url=url) if url else InMemoryStore()


async def handle_message(agent: GoodDataAgent, user_email: str, chat_thread: str, text: str) -> str:
    """What your chat handler does for each incoming message."""
    # safe=True: never raises; a failure comes back as an answer whose text you can show the user.
    answer = await agent.ask(text, user=user_email, thread=chat_thread, safe=True)
    if answer.error is not None:
        print(f"GoodData failed: {answer.error.code}", file=sys.stderr)
    return to_markdown(answer)


async def main(user_email: str, question: str) -> None:
    config = AgentConfig.from_env()
    if config.token is None or config.jwt_kid is None or config.jwt_private_key is None:
        sys.exit("Set GOODDATA_TOKEN, GOODDATA_JWT_KID and GOODDATA_JWT_PRIVATE_KEY_FILE.")
    auth = PerUserJwt(kid=config.jwt_kid, private_key=config.jwt_private_key, users=EmailUserResolver(config.token))
    async with GoodDataAgent(config, auth=auth, store=store()) as agent:
        print(await handle_message(agent, user_email, f"chat:{user_email}", question))


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit("usage: per_user.py EMAIL [QUESTION]")
    asyncio.run(main(sys.argv[1], " ".join(sys.argv[2:]) or "Top products by revenue"))
