# (C) 2026 GoodData Corporation. All rights reserved.
"""The agentic test kinds and the module that evaluates each one."""

# Adding a kind here also needs a branch in `cli/agentic_runner.py`'s `_dispatch_agentic`, and a
# `validate_item(item)` in the named module (see `core/validation.py`).
AGENTIC_KIND_MODULES: dict[str, str] = {
    "vis_agentic": "visualization",  # production: expected_output.visualization (single/multi CreatedVisualization)
    "agentic_visualization": "visualization",  # experimental: expected_output.expected_outputs (multi-candidate)
    "agentic_metric_skill": "metric_skill",
    "agentic_alert_skill": "alert_skill",
    "agentic_dashboard_skill": "dashboard_skill",
    "agentic_document_skill": "document_skill",
    "agentic_search": "search_tool",
    "agentic_general_question": "general_question",
    "agentic_guardrail": "guardrail",
    "agentic_conversation": "conversation",
    "agentic_kda_skill": "kda_skill",
    "agentic_forecasting": "forecasting",
    "agentic_dashboard_summary": "dashboard_summary",
    "agentic_anomaly_detection": "anomaly_detection",
    "agentic_clustering": "clustering",
    "agentic_what_if": "what_if",
    "agentic_agent_switcher": "agent_switcher",
    "agentic_knowledge": "knowledge",
    "agentic_memory": "memory",
    "agentic_summary": "chat_summary",
    "agentic_describe_object": "describe_object",
}

AGENTIC_TEST_KINDS = frozenset(AGENTIC_KIND_MODULES)
