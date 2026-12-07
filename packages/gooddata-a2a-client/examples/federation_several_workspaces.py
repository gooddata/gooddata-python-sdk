# (C) 2026 GoodData Corporation
"""Ask one question across a tenant's workspaces and print the answers side by side.

Runs offline against the package's fake GoodData server, with four workspaces of a tenant:

python federation_several_workspaces.py "Revenue and open tickets last month"

Against your own organization, build the agent with `GoodDataAgent.from_env()` instead, and list
your workspaces in `WorkspaceSet.of(...)`, or read them per user with `WorkspaceDirectory`.
"""

import asyncio
import sys

from gooddata_a2a_client import AgentConfig, FederatedAgent, GoodDataAgent, WorkspaceRef, WorkspaceSet
from gooddata_a2a_client.federation import FederatedFinal, KeywordRouter, RouteDecided, WorkspaceEvent
from gooddata_a2a_client.testing import FakeGoodDataServer, WorkspaceScenario
from gooddata_a2a_client.turn import Progress

WORKSPACES = (
    WorkspaceRef(id="sales", title="Sales", covers="Orders, revenue and discounts"),
    WorkspaceRef(id="support", title="Support", covers="Tickets and response times"),
    WorkspaceRef(id="marketing", title="Marketing", covers="Campaigns and leads"),
    WorkspaceRef(id="finance", title="Finance", covers="Invoices and costs"),
)
ROUTER = KeywordRouter(
    {
        "sales": ["revenue", "orders", "products"],
        "support": ["tickets", "response time"],
        "marketing": ["campaign", "campaigns", "leads"],
        "finance": ["invoices", "costs"],
    }
)


async def main(question: str) -> None:
    server = FakeGoodDataServer(
        scenarios={ref.id: WorkspaceScenario(streams=["chart_follow_up"], title=ref.title) for ref in WORKSPACES},
        titles={"metric/net_sales": "Net Sales"},
    )
    async with server.client() as http:
        agent = GoodDataAgent(AgentConfig(host=server.host, token="demo", workspace="sales", agent="demo"), http=http)
        federated = FederatedAgent(agent, WorkspaceSet.of(*WORKSPACES), router=ROUTER, workspace_timeout_s=120)
        async for event in federated.stream(question, user="jane@example.com", thread="demo-thread"):
            if isinstance(event, RouteDecided):
                print("Asking:", ", ".join(d.workspace_id for d in event.decisions), file=sys.stderr)
            elif isinstance(event, WorkspaceEvent) and isinstance(event.event, Progress):
                print(f"  [{event.workspace_id}] {event.event.text}", file=sys.stderr)
            elif isinstance(event, FederatedFinal):
                answer = event.answer
                print(answer.merged_text)
                print(f"\nstate={answer.state} answered={answer.coverage.answered} skipped={answer.coverage.skipped}")


if __name__ == "__main__":
    asyncio.run(main(" ".join(sys.argv[1:]) or "Revenue and open tickets last month"))
