# (C) 2026 GoodData Corporation
"""Use the client from plain scripts and notebooks, without managing an event loop.

python sync_script.py
"""

from gooddata_a2a_client import GoodDataAgentSync

with GoodDataAgentSync.from_env() as agent:
    thread = "notebook:demo"
    first = agent.ask("Top products by revenue", thread=thread)
    print(first.text)
    # The same thread continues GoodData's conversation, so "those" refers to the products above.
    follow_up = agent.ask("Show only the top 3 of those", thread=thread)
    print(follow_up.text)
    for chart in follow_up.charts:
        for label, row in zip(chart.row_labels, chart.formatted_rows, strict=False):
            print(label, row)
