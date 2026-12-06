# (C) 2026 GoodData Corporation
"""Ask one question across several workspaces of a tenant and combine the answers side by side."""

from gooddata_a2a_client.federation.agent import FederatedAgent, NewTopic, match_choice
from gooddata_a2a_client.federation.fanout import FanOut, WorkspaceTurn
from gooddata_a2a_client.federation.llm import LlmCallable, LlmPrompt, call_llm, extract_json
from gooddata_a2a_client.federation.models import (
    AttributedChart,
    Coverage,
    FederatedAnswer,
    FederatedEvent,
    FederatedFinal,
    RouteDecided,
    RouteDecision,
    Synthesis,
    WorkspaceAnswer,
    WorkspaceEvent,
)
from gooddata_a2a_client.federation.routing import KeywordRouter, LlmRouter, Router, Rule, RuleRouter
from gooddata_a2a_client.federation.synthesis import (
    LlmSynthesizer,
    Synthesizer,
    TemplateSynthesizer,
    template_synthesis,
)
from gooddata_a2a_client.federation.workspaces import WorkspaceSet
from gooddata_a2a_client.store.federation import FederationState, PendingInput, WorkspaceRef

__all__ = [
    "AttributedChart",
    "Coverage",
    "FanOut",
    "FederatedAgent",
    "FederatedAnswer",
    "FederatedEvent",
    "FederatedFinal",
    "FederationState",
    "KeywordRouter",
    "LlmCallable",
    "LlmPrompt",
    "LlmRouter",
    "LlmSynthesizer",
    "NewTopic",
    "PendingInput",
    "RouteDecided",
    "RouteDecision",
    "Router",
    "Rule",
    "RuleRouter",
    "Synthesis",
    "Synthesizer",
    "TemplateSynthesizer",
    "WorkspaceAnswer",
    "WorkspaceEvent",
    "WorkspaceRef",
    "WorkspaceSet",
    "WorkspaceTurn",
    "call_llm",
    "extract_json",
    "match_choice",
    "template_synthesis",
]
