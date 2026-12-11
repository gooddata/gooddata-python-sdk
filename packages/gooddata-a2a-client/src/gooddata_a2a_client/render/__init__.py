# (C) 2026 GoodData Corporation
"""Render an `Answer` for the surface that shows it: Markdown, Vega-Lite, Teams or Slack."""

from gooddata_a2a_client.render._shared import DESCRIPTION_CHARS, NO_TEXT
from gooddata_a2a_client.render.markdown import to_markdown
from gooddata_a2a_client.render.slack import SlackMessage, to_slack_blocks, to_slack_mrkdwn
from gooddata_a2a_client.render.teams import AdaptiveCard, to_adaptive_card
from gooddata_a2a_client.render.vega import VegaLiteSpec, to_vega_lite

__all__ = [
    "DESCRIPTION_CHARS",
    "NO_TEXT",
    "AdaptiveCard",
    "SlackMessage",
    "VegaLiteSpec",
    "to_adaptive_card",
    "to_markdown",
    "to_slack_blocks",
    "to_slack_mrkdwn",
    "to_vega_lite",
]
