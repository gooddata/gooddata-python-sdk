# (C) 2026 GoodData Corporation. All rights reserved.
# SPDX-License-Identifier: LicenseRef-GoodData-Enterprise
import contextlib
import io
import json
import time
from datetime import UTC, datetime
from unittest.mock import MagicMock, call, patch

import pytest
from gooddata_eval.core.agentic.general_question import (
    _CHART_EVALUATION_STEPS,
    _CONTRADICTION_OUTPUT_FORMAT,
    _CONTRADICTION_STEPS,
    _GENERAL_QUESTION_EVALUATION_STEPS,
    _SECOND_LOOK_OUTPUT_FORMAT,
    _SECOND_LOOK_STEPS,
    GeneralQuestionAssertionError,
    GeneralQuestionJudges,
    GeneralQuestionResult,
    evaluate_agentic_general_question,
    general_question_judges,
    grade_general_question,
    render_for_judge,
    run_agentic_general_question,
)
from gooddata_eval.core.chat.chart_reading import ChartReading, ChartValue
from gooddata_eval.core.chat.sse_client import ADHOC_VIZ_ID
from gooddata_eval.core.evaluators._llm_judge import JudgeResponseError, JudgeVerdict, LLMJudge
from gooddata_eval.core.models import ChatResult
from gooddata_eval.core.timing import TIMERS_ENV_VAR

# --- time.monotonic() side effects ---------------------------------------------------
#
# One run reads the clock six times, in this order: item start, agent start, agent stop,
# judge start, judge stop, item stop. A K-run test therefore needs six values per run.
# Named rather than inlined because a single new clock read on the production path breaks
# every one of these at once with StopIteration -- and repairing a bare literal means
# hand-counting clock reads at each call site.

# one run: agent 2.50s, judge 1.50s, item total 4.50s
_CLOCK_AGENT_2_5_JUDGE_1_5 = [10.0, 10.5, 13.0, 13.0, 14.5, 14.5]
# one run: agent 2.0s, judge 1.0s
_CLOCK_AGENT_2_JUDGE_1 = [0.0, 0.0, 2.0, 2.0, 3.0, 3.0]
# one run: agent 4.0s, judge 2.0s
_CLOCK_AGENT_4_JUDGE_2 = [0.0, 0.0, 4.0, 4.0, 6.0, 6.0]
# one run: agent 2.0s, 5.0s reading the charts for the judge, judge 1.0s
_CLOCK_AGENT_2_CHARTS_5_JUDGE_1 = [0.0, 0.0, 2.0, 7.0, 8.0, 8.0]
# two runs: agent 2.0s + 3.0s, judge 1.0s + 0.5s
_CLOCK_TWO_RUNS_AGENT_5_JUDGE_1_5 = [0.0, 0.0, 2.0, 2.0, 3.0, 3.0, 10.0, 10.0, 13.0, 13.0, 13.5, 13.5]
# two runs: agent 4.0s + 3.0s, judge 1.0s each
_CLOCK_TWO_RUNS_AGENT_7_JUDGE_2 = [0.0, 0.0, 4.0, 4.0, 5.0, 5.0, 10.0, 10.0, 13.0, 13.0, 14.0, 14.0]


def _pass_client_and_judge(
    *, text_response: str = "42", reasoning_steps: list[str] | None = None, response_id: str = "resp-1"
):
    """A chat client on conversation ``conv-1`` and a gpt-4o judge that passes every run.

    Callers override only the one field they vary -- ``client.create_conversation``,
    ``judge.score.return_value`` and so on are ordinary mock attributes.
    """
    client = MagicMock()
    client.create_conversation.return_value = "conv-1"
    client.send_message.return_value = ChatResult.model_validate(
        {
            "textResponse": text_response,
            "toolCallEvents": [],
            "reasoningSteps": reasoning_steps or [],
            "responseId": response_id,
        }
    )
    judge = MagicMock()
    judge.model = "gpt-4o"
    judge.score.return_value = (True, "Correct answer")
    return client, judge


@contextlib.contextmanager
def _patched(client, judge, *, monotonic=None):
    """Patch general_question's ChatClient and LLMJudge, and optionally the clock.

    ``monotonic`` is the ``time.monotonic()`` side-effect list (one of the ``_CLOCK_*``
    constants above) for tests that assert on timings.
    """
    with (
        patch("gooddata_eval.core.agentic.general_question.ChatClient", return_value=client),
        patch("gooddata_eval.core.agentic.general_question.LLMJudge", return_value=judge),
    ):
        if monotonic is None:
            yield
        else:
            with patch("time.monotonic", side_effect=monotonic):
                yield


def _no_traces(*_args, **_kwargs):
    return {}


@contextlib.contextmanager
def _patched_langfuse(client, judge, *, find=_no_traces):
    """Patch the chat/judge pair plus the two _langfuse helpers the linker calls.

    ``find`` stands in for ``find_traces_per_conversation`` (default: finds nothing).
    Yields ``(mock_find_traces_per_conversation, mock_build_run_context)``.
    """
    with (
        _patched(client, judge),
        patch("gooddata_eval.core.agentic._langfuse.find_traces_per_conversation", side_effect=find) as mock_find,
        patch("gooddata_eval.core.agentic._langfuse.build_run_context", return_value=("run", {})) as mock_ctx,
    ):
        yield mock_find, mock_ctx


def test_general_question_result_fields():
    r = GeneralQuestionResult(
        conversation_id="c1",
        actual_output="42",
        passed=True,
        llm_judge_score=1.0,
        reasoning="Correct",
    )
    assert r.passed is True
    assert r.llm_judge_score == 1.0


def test_run_agentic_general_question_pass():
    client, judge = _pass_client_and_judge(text_response="The answer is 42")

    with _patched(client, judge):
        summary = run_agentic_general_question(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            question="What is 6 times 7?",
            expected_output="42",
        )

    assert summary.pass_at_k is True
    assert summary.best.passed is True
    client.close.assert_called_once()


def test_run_agentic_general_question_logs_agent_and_judge_timing(monkeypatch, capsys):
    monkeypatch.setenv(TIMERS_ENV_VAR, "1")
    client, judge = _pass_client_and_judge(text_response="The answer is 42")

    with _patched(client, judge, monotonic=_CLOCK_AGENT_2_5_JUDGE_1_5):
        run_agentic_general_question(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            question="What is 6 times 7?",
            expected_output="42",
        )

    output = capsys.readouterr().out
    assert "[timer] general_question conv-1 GoodData response complete after 2.50s; waiting for gpt-4o judge" in output
    assert "[timer] general_question conv-1 gpt-4o judge complete after 1.50s; item total 4.50s" in output


def test_run_agentic_general_question_uses_initial_conversation_for_run_0():
    client, judge = _pass_client_and_judge()

    with _patched(client, judge):
        run_agentic_general_question(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            question="What is 6 times 7?",
            expected_output="42",
            k=1,
            initial_conversation_id="existing-conv",
        )
    client.create_conversation.assert_not_called()
    client.delete_conversation.assert_not_called()


def test_run_agentic_general_question_creates_fresh_conversations_for_remaining_runs():
    client, judge = _pass_client_and_judge()
    client.create_conversation.side_effect = ["fresh-1", "fresh-2"]

    with _patched(client, judge):
        run_agentic_general_question(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            question="What is 6 times 7?",
            expected_output="42",
            k=3,
            initial_conversation_id="existing-conv",
        )
    assert client.create_conversation.call_count == 2
    assert client.delete_conversation.call_count == 2


def test_run_agentic_general_question_captures_reasoning_steps():
    client, judge = _pass_client_and_judge(reasoning_steps=["recalling the answer"])

    with _patched(client, judge):
        summary = run_agentic_general_question(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            question="What is the answer?",
            expected_output="42",
            k=1,
        )

    assert summary.best.reasoning_steps == ["recalling the answer"]
    assert summary.best.response_id == "resp-1"


def test_run_agentic_general_question_captures_tool_call_events_on_every_run():
    """Every run must carry its own tool_call_events, not just the first.

    All K runs are built in one place now, so a per-run gap can't arise the way it did
    when run 0 and the k>1 loop each constructed their own result -- this guards the
    field being populated at all, and that a future re-split doesn't silently drop it
    for later runs (which would leave them with an empty latency_breakdown).
    """
    client, judge = _pass_client_and_judge()
    client.create_conversation.side_effect = ["conv-1", "conv-2"]
    # A fresh object per run: one shared object would let a double-mutation bug pass,
    # since both runs would point at the same already-shifted events.
    client.send_message.side_effect = [
        ChatResult.model_validate(
            {
                "textResponse": "42",
                "toolCallEvents": [{"functionName": "search_objects", "functionArguments": "{}"}],
                "reasoningSteps": ["recalling the answer"],
                "responseId": response_id,
            }
        )
        for response_id in ("resp-1", "resp-2")
    ]

    with _patched(client, judge):
        summary = run_agentic_general_question(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            question="What is the answer?",
            expected_output="42",
            k=2,
        )

    assert len(summary.run_results) == 2
    for run in summary.run_results:
        assert len(run.tool_call_events) == 1


def test_evaluate_agentic_general_question_returns_reasoning_steps_on_pass():
    client, judge = _pass_client_and_judge(reasoning_steps=["recalling the answer"])

    with _patched(client, judge):
        outcome = evaluate_agentic_general_question(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            question="What is the answer?",
            expected_output="42",
            k=1,
        )

    assert outcome.reasoning_steps == ["recalling the answer"]
    assert outcome.conversation_id == "conv-1"
    assert outcome.response_id == "resp-1"
    assert outcome.detail == {
        "judge_passed": True,
        "judge_reasoning": "Correct answer",
        "actual_output": "42",
        "latency_breakdown": [],
        "tool_calls": [],
    }
    # One wall-clock sample per run, passing runs included -- the latency distribution is over
    # these, and a kind that forgot to report them would silently drop out of it.
    assert len(outcome.run_latencies_s) == outcome.runs_effective == 1
    assert all(latency >= 0 for latency in outcome.run_latencies_s)


def test_evaluate_agentic_general_question_attaches_reasoning_steps_to_exception_on_fail():
    client, judge = _pass_client_and_judge(
        text_response="I don't know", reasoning_steps=["unable to find the answer"], response_id="resp-2"
    )
    judge.score.return_value = (False, "Wrong answer")

    with _patched(client, judge), pytest.raises(GeneralQuestionAssertionError) as exc_info:
        evaluate_agentic_general_question(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            question="What is the answer?",
            expected_output="42",
            k=1,
        )

    assert exc_info.value.reasoning_steps == ["unable to find the answer"]
    assert exc_info.value.conversation_id == "conv-1"
    assert exc_info.value.response_id == "resp-2"
    assert exc_info.value.detail == {
        "judge_passed": False,
        "judge_reasoning": "Wrong answer",
        "actual_output": "I don't know",
        "latency_breakdown": [],
        "tool_calls": [],
    }
    assert len(exc_info.value.run_latencies_s) == exc_info.value.runs_effective == 1


def test_evaluate_general_question_defers_langfuse_work_to_the_injected_linker():
    # The verdict is already decided once the judge returns; finding the gen-ai trace only
    # publishes it. Handing that work to the linker is what takes the poll (and the SDK
    # round-trip inside build_run_context) off the item's critical path.
    client, judge = _pass_client_and_judge()
    submitted = []

    with _patched_langfuse(client, judge) as (mock_find, mock_ctx):
        outcome = evaluate_agentic_general_question(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            question="What is the answer?",
            expected_output="42",
            k=1,
            langfuse=MagicMock(),
            dataset_item_id="ds-item-1",
            submit_trace_link=lambda task, item_id="": submitted.append(task),
        )

        assert outcome.detail["judge_passed"] is True
        mock_find.assert_not_called()
        mock_ctx.assert_not_called()
        assert len(submitted) == 1

        submitted[0]()
        mock_find.assert_called_once()
        mock_ctx.assert_called_once()


def test_evaluate_general_question_links_traces_inline_by_default():
    # Backward compatibility: a caller that injects no linker (pytest suites calling
    # evaluate_agentic_* directly) must still get fully-synchronous trace linking.
    client, judge = _pass_client_and_judge()

    with _patched_langfuse(client, judge) as (mock_find, _):
        evaluate_agentic_general_question(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            question="What is the answer?",
            expected_output="42",
            k=1,
            langfuse=MagicMock(),
            dataset_item_id="ds-item-1",
        )

    mock_find.assert_called_once()


def test_evaluate_general_question_submits_trace_link_even_when_the_item_fails():
    # A failing item's scores matter more than a passing one's. The submit has to happen
    # before the assertion is raised, or every failure would drop out of Langfuse.
    client, judge = _pass_client_and_judge()
    judge.score.return_value = (False, "Wrong answer")
    submitted = []

    with _patched_langfuse(client, judge), pytest.raises(GeneralQuestionAssertionError):
        evaluate_agentic_general_question(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            question="What is the answer?",
            expected_output="42",
            k=1,
            langfuse=MagicMock(),
            dataset_item_id="ds-item-1",
            submit_trace_link=lambda task, item_id="": submitted.append(task),
        )

    assert len(submitted) == 1


def test_the_time_spent_reading_charts_is_not_counted_in_the_run_latency():
    client, judge = _pass_client_and_judge(text_response="The answer is 42")

    with _patched(client, judge, monotonic=_CLOCK_AGENT_2_CHARTS_5_JUDGE_1):
        summary = run_agentic_general_question(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            question="What is 6 times 7?",
            expected_output="42",
        )

    assert summary.run_results[0].run_latency_s == 3.0


def test_records_agent_and_judge_latency_separately():
    # Deliberately distinct durations: if the two were ever swapped or summed, this fails.
    # Agent latency is the number that describes GoodData; judge latency is the cost of
    # OUR grading of it, and a report that conflates them cannot answer either question.
    client, judge = _pass_client_and_judge(text_response="The answer is 42")

    with _patched(client, judge, monotonic=_CLOCK_AGENT_2_5_JUDGE_1_5):
        summary = run_agentic_general_question(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            question="What is 6 times 7?",
            expected_output="42",
        )

    timings = summary.run_results[0].timings
    assert timings.agent_s == 2.5
    assert timings.judge_s == 1.5
    # general_question drives no simulated user and does its trace linking elsewhere.
    assert timings.simulated_user_s == 0.0
    assert timings.langfuse_s == 0.0


def test_evaluate_general_question_aggregates_timings_across_k_runs():
    # pass@K runs K conversations; the item's agent cost is all of them, and so is its
    # judge cost. Reporting only the last run's would understate both.
    client, judge = _pass_client_and_judge()

    with _patched(client, judge, monotonic=_CLOCK_TWO_RUNS_AGENT_5_JUDGE_1_5):
        outcome = evaluate_agentic_general_question(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            question="What is the answer?",
            expected_output="42",
            k=2,
        )

    assert outcome.timings.agent_s == 5.0  # 2.0 + 3.0
    assert outcome.timings.judge_s == 1.5  # 1.0 + 0.5
    # Each run's own span, agent and judge both inside it -- not their sum across runs.
    assert outcome.run_latencies_s == [3.0, 3.5]
    # best_run_latency_s is the rank-selected run's own time (agent_s=2.0 + judge_s=1.0
    # from the first, tied-best run), not the item total above (both runs summed).
    assert outcome.best_run_latency_s == 3.0


def test_evaluate_general_question_attaches_timings_to_the_failure_exception():
    # A slow item that also fails is the one worth diagnosing, so the breakdown has to
    # survive the raise -- same contract the reasoning_steps/conversation_id already have.
    client, judge = _pass_client_and_judge()
    judge.score.return_value = (False, "Wrong answer")

    with (
        _patched(client, judge, monotonic=_CLOCK_AGENT_4_JUDGE_2),
        pytest.raises(GeneralQuestionAssertionError) as exc_info,
    ):
        evaluate_agentic_general_question(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            question="What is the answer?",
            expected_output="42",
            k=1,
        )

    assert exc_info.value.timings.agent_s == 4.0
    assert exc_info.value.timings.judge_s == 2.0
    assert exc_info.value.best_run_latency_s == 6.0


def test_trace_link_window_is_pinned_at_submit_time_not_when_the_task_runs():
    # The deferred task must query the same window the old inline code would have. If
    # window_end drifted to whenever a worker dequeued the task, a backed-up pool would
    # silently widen every later item's window (see the _FETCH_LIMIT paging note in
    # test_agentic_langfuse_trace.py).
    client, judge = _pass_client_and_judge()
    submitted = []
    captured = {}

    def _find(langfuse, conversation_ids, window_start, window_end=None):
        captured["end"] = window_end
        return {}

    with _patched_langfuse(client, judge, find=_find):
        evaluate_agentic_general_question(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            question="What is the answer?",
            expected_output="42",
            k=1,
            langfuse=MagicMock(),
            dataset_item_id="ds-item-1",
            submit_trace_link=lambda task, item_id="": submitted.append(task),
        )
        returned_at = datetime.now(UTC)
        time.sleep(0.05)  # the task sits in the queue behind other items
        submitted[0]()

    assert captured["end"] is not None, "window_end was left to drift to the task's run time"
    assert captured["end"] <= returned_at


def test_k_runs_submit_one_trace_link_covering_every_conversation():
    # Characterization guard for the --runs K path: K conversations produce ONE deferred
    # task that looks up all of them together, exactly as the old inline block did. Per-run
    # submission would multiply the queue depth and re-order the _run0/_run1 naming.
    client, judge = _pass_client_and_judge()
    client.create_conversation.side_effect = ["conv-a", "conv-b"]
    submitted = []

    def _find(langfuse, conversation_ids, window_start, window_end=None):
        _find.seen = list(conversation_ids)
        return {}

    with _patched_langfuse(client, judge, find=_find):
        evaluate_agentic_general_question(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            question="What is the answer?",
            expected_output="42",
            k=2,
            langfuse=MagicMock(),
            dataset_item_id="ds-item-1",
            submit_trace_link=lambda task, item_id="": submitted.append(task),
        )
        assert len(submitted) == 1
        submitted[0]()

    assert _find.seen == ["conv-a", "conv-b"]


def _run_gq_capturing_output(monotonic_values):
    client, judge = _pass_client_and_judge()
    with _patched(client, judge, monotonic=monotonic_values):
        run_agentic_general_question(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            question="q",
            expected_output="42",
        )


def test_no_timer_output_by_default(monkeypatch, capsys):
    # 72 [timer] lines on an 18-item --runs 2 run buried the progress output. The numbers
    # live on in latency_breakdown_s, so silence costs nothing.
    monkeypatch.delenv(TIMERS_ENV_VAR, raising=False)
    _run_gq_capturing_output(_CLOCK_AGENT_2_5_JUDGE_1_5)

    assert "[timer]" not in capsys.readouterr().out


def test_timings_are_still_recorded_when_timer_output_is_off(monkeypatch, capsys):
    # The gate must silence the printing only -- never the measuring.
    monkeypatch.setenv(TIMERS_ENV_VAR, "0")
    client, judge = _pass_client_and_judge()
    with _patched(client, judge, monotonic=_CLOCK_AGENT_2_5_JUDGE_1_5):
        summary = run_agentic_general_question(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            question="q",
            expected_output="42",
        )

    assert "[timer]" not in capsys.readouterr().out
    assert summary.run_results[0].timings.agent_s == 2.5
    assert summary.run_results[0].timings.judge_s == 1.5


def test_timer_lines_name_the_configured_judge_model(monkeypatch):
    # The model name used to be a literal in the message, so --judge-model gpt-5.6-luna
    # still logged "waiting for gpt-4o judge" -- actively misleading in the one output
    # a developer reads to see what the judge cost.
    monkeypatch.setenv(TIMERS_ENV_VAR, "1")
    client, judge = _pass_client_and_judge()
    judge.model = "gpt-5.6-luna"

    with _patched(client, judge, monotonic=_CLOCK_AGENT_2_JUDGE_1):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            run_agentic_general_question(
                host="http://host/api/v1/actions/workspaces/ws1/ai",
                token="tok",
                workspace_id="ws1",
                question="q",
                expected_output="42",
            )
        out = buf.getvalue()

    assert "waiting for gpt-5.6-luna judge" in out
    assert "gpt-5.6-luna judge complete" in out
    assert "gpt-4o" not in out


# --- a judge fault on one run must not cost the whole item (H1) ---


def _client_and_flaky_judge(verdicts):
    """A client that answers every turn, and a judge that returns `verdicts` in order.

    A JudgeResponseError in the list is raised for that run instead of returning.
    """
    client, judge = _pass_client_and_judge()
    client.create_conversation.side_effect = [f"conv-{i}" for i in range(1, 9)]
    it = iter(verdicts)

    def score(**_kw):
        v = next(it)
        if isinstance(v, Exception):
            raise v
        return v

    judge.score.side_effect = score
    return client, judge


def test_a_judge_fault_on_the_last_run_keeps_the_pass_that_run_one_earned():
    """pass@2 is satisfied the moment run 0 passes.

    Letting the error out of the K-run loop discarded run 0 entirely, so an item that had
    already passed was reported as an error -- and `EvalReport` counts an errored item
    against the pass rate, which is the "parse bug reads as a pass-rate drop" that
    JudgeResponseError was introduced to end.
    """
    client, judge = _client_and_flaky_judge([(True, "run 0 is correct"), JudgeResponseError("empty body twice")])

    with _patched(client, judge):
        summary = run_agentic_general_question(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            question="What is the answer?",
            expected_output="42",
            k=2,
        )

    assert summary.pass_at_k is True
    assert len(summary.run_results) == 2, "the ungraded run is still recorded"
    assert len(summary.scored_run_results) == 1, "but only the graded one counts"
    assert summary.judge_errors == ["empty body twice"]
    # pass^K cannot be claimed over a run nobody graded.
    assert summary.pass_power_k is False
    assert summary.best.passed is True, "best must be a run that actually has a verdict"


def test_an_ungraded_run_is_not_counted_as_a_failure():
    # The other half of the same rule: with run 0 failing and run 1 ungraded the item
    # fails on run 0's verdict alone -- not because two runs "failed".
    client, judge = _client_and_flaky_judge(
        [(False, "strict: wrong"), (False, "second look: wrong"), JudgeResponseError("unparseable JSON")]
    )

    with _patched(client, judge):
        summary = run_agentic_general_question(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            question="What is the answer?",
            expected_output="42",
            k=2,
        )

    assert summary.pass_at_k is False
    assert [r.judge_error is None for r in summary.run_results] == [True, False]


def test_the_agent_timing_of_an_ungraded_run_is_still_recorded():
    # The agent answered. That measurement is independent of whether our judge could read
    # its own reply, and it is the number the report is actually for.
    client, judge = _client_and_flaky_judge([JudgeResponseError("empty body twice"), (True, "ok")])

    with _patched(client, judge, monotonic=_CLOCK_TWO_RUNS_AGENT_7_JUDGE_2):
        summary = run_agentic_general_question(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            question="What is the answer?",
            expected_output="42",
            k=2,
        )

    assert summary.run_results[0].judge_error is not None
    assert summary.run_results[0].timings.agent_s == 4.0


def test_an_ungraded_run_is_never_published_to_langfuse_as_a_zero():
    """Writing float(run.passed) for an ungraded run moves the silent FAIL into Langfuse.

    Scores are what the dashboards read, so a 0 the judge never returned there is worse
    than no score at all.
    """
    client, judge = _client_and_flaky_judge([(True, "run 0 is correct"), JudgeResponseError("empty body twice")])
    submitted = []
    scored_conversations = []
    polled = {}

    def _find(langfuse, conversation_ids, window_start, window_end=None):
        polled["ids"] = list(conversation_ids)
        return dict.fromkeys(conversation_ids)

    with (
        _patched_langfuse(client, judge, find=_find),
        patch(
            "gooddata_eval.core.agentic._langfuse.score_safe",
            side_effect=lambda lf, tid, **kw: scored_conversations.append(kw["name"]),
        ),
    ):
        outcome = evaluate_agentic_general_question(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            question="What is the answer?",
            expected_output="42",
            k=2,
            langfuse=MagicMock(),
            dataset_item_id="ds-item-1",
            submit_trace_link=lambda task, item_id="": submitted.append(task),
        )
        submitted[0]()

    # Exactly one run's worth of scores, from the run that had a verdict.
    assert scored_conversations.count("general_question_pass") == 1
    # And the ungraded conversation is not even polled for -- that would spend the item's
    # shared retry budget on a score that is never written.
    assert polled["ids"] == ["conv-1"]
    # The weaker pass is visible in the report rather than passed off as a clean pass@2.
    assert outcome.detail["unscored_runs"] == 1


def test_an_item_with_no_gradeable_run_raises_instead_of_reporting_failures():
    # Nothing was graded, so there is no verdict for this item at all: an error, not K
    # failures. This is the case JudgeResponseError is genuinely for.
    client, judge = _client_and_flaky_judge(
        [JudgeResponseError("empty body twice"), JudgeResponseError("no 'score' key")]
    )

    with (
        _patched(client, judge, monotonic=_CLOCK_TWO_RUNS_AGENT_7_JUDGE_2),
        pytest.raises(JudgeResponseError) as err,
    ):
        evaluate_agentic_general_question(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            question="What is the answer?",
            expected_output="42",
            k=2,
        )

    assert "no readable verdict for any of the 2 run(s)" in str(err.value)
    assert "no 'score' key" in str(err.value), "both causes are quoted"
    # Carried so the runner can still report what the item cost before it became
    # unevaluable.
    assert err.value.timings.agent_s == 7.0  # 4.0 + 3.0
    # And the per-run records, for the same reason. The judge breaking says nothing about
    # what the agent did, so an item with no verdict at all is still worth reading -- these
    # carry each run's own output and conversation id. Asserted behaviourally because the
    # cross-kind source check cannot see whether this branch attaches them: its
    # `_attach_diagnostics(` match is also satisfied by the helper's own definition.
    assert [r["run_index"] for r in err.value.failed_runs] == [1, 2]
    assert [r["error"] for r in err.value.failed_runs] == ["empty body twice", "no 'score' key"]
    assert (err.value.runs_passed, err.value.runs_effective) == (0, 2)
    assert len(err.value.run_latencies_s) == err.value.runs_effective


# --- document format -------------------------------------------------------------------


def test_the_document_format_reaches_the_chat_client():
    client, judge = _pass_client_and_judge()
    with (
        patch("gooddata_eval.core.agentic.general_question.ChatClient", return_value=client) as chat_client,
        patch("gooddata_eval.core.agentic.general_question.LLMJudge", return_value=judge),
    ):
        run_agentic_general_question(
            "https://h", "tok", "ws", "What period does it cover?", "2025", document_format="aac-v2"
        )
    assert chat_client.call_args.kwargs["document_format"] == "aac-v2"


def test_no_document_format_leaves_it_to_the_server():
    client, judge = _pass_client_and_judge()
    with (
        patch("gooddata_eval.core.agentic.general_question.ChatClient", return_value=client) as chat_client,
        patch("gooddata_eval.core.agentic.general_question.LLMJudge", return_value=judge),
    ):
        run_agentic_general_question("https://h", "tok", "ws", "What is ETL?", "Extract, Transform, Load")
    assert chat_client.call_args.kwargs["document_format"] is None


def test_an_unknown_document_format_fails_before_any_request():
    client, judge = _pass_client_and_judge()
    with _patched(client, judge), pytest.raises(ValueError, match="aac-v3"):
        evaluate_agentic_general_question("https://h", "tok", "ws", "What period?", "2025", document_format="aac-v3")
    client.create_conversation.assert_not_called()
    client.send_message.assert_not_called()


@pytest.mark.parametrize(
    ("document_format", "extra", "expected"),
    [
        ("aac-v2", None, {"document_format": "aac-v2"}),
        ("aac-v2", {"leg": "luna"}, {"leg": "luna", "document_format": "aac-v2"}),
        (None, {"leg": "luna"}, {"leg": "luna"}),
        (None, None, None),
    ],
)
def test_the_document_format_is_recorded_in_the_run_metadata(document_format, extra, expected):
    client, judge = _pass_client_and_judge()
    identities = []
    with (
        _patched(client, judge),
        patch(
            "gooddata_eval.core.agentic.general_question.submit_trace_scoring",
            side_effect=lambda _link, identity, **_kw: identities.append(identity),
        ),
    ):
        evaluate_agentic_general_question(
            "https://h",
            "tok",
            "ws",
            "What period?",
            "2025",
            langfuse=object(),
            dataset_item_id="item-1",
            run_metadata_extra=extra,
            document_format=document_format,
        )
    assert [identity.run_metadata_extra for identity in identities] == [expected]


# --- what the judge reads of a chart ------------------------------------------------------

_HEADLINE = {
    "id": "viz-1",
    "title": "Current Discount Rate",
    "type": "headline_chart",
    "query": {"fields": {"m0": {"using": "metric/discount_rate"}}},
    "metrics": ["m0"],
}
_DISCOUNT_READING = ChartReading(rows=[[ChartValue(title="Discount Rate", value=0.00912, format="#,##0.0%")]])


def _chart_turn(text: str, *charts: dict) -> ChatResult:
    return ChatResult.model_validate(
        {"textResponse": text, "createdVisualizations": {"objects": list(charts)} if charts else None}
    )


def _readers(reading: ChartReading = _DISCOUNT_READING) -> tuple[MagicMock, MagicMock]:
    charts = MagicMock()
    charts.read.return_value = reading
    titles = MagicMock()
    titles.resolve.side_effect = lambda text: text.replace(
        "{metric/discount_rate}", "Discount Rate (metric/discount_rate)"
    )
    return charts, titles


def test_the_judge_reads_the_value_of_a_headline_shown_under_the_reply():
    charts, titles = _readers()
    rendered = render_for_judge(
        _chart_turn(
            "{metric/discount_rate} is the share of list price given as discount. See the chart below.", _HEADLINE
        ),
        charts,
        titles,
    )
    assert rendered == (
        "Discount Rate (metric/discount_rate) is the share of list price given as discount. See the chart below.\n\n"
        '[Chart shown to the user: headline_chart "Current Discount Rate"; '
        "metrics: Discount Rate (metric/discount_rate); filters: none; "
        'values: Discount Rate = 0.00912 (number format "#,##0.0%")]'
    )
    charts.read.assert_called_once()


def test_every_chart_is_executed_by_the_eval_when_the_agent_did_not_execute_it():
    charts, titles = _readers()
    bar = {**_HEADLINE, "type": "bar_chart"}
    render_for_judge(_chart_turn("Here it is.", bar), charts, titles)
    charts.read.assert_called_once()


def _tool_call(name: str, arguments: dict, result: dict) -> dict:
    return {"functionName": name, "functionArguments": json.dumps(arguments), "result": json.dumps(result)}


def test_the_rows_the_agent_read_are_used_instead_of_executing_again():
    charts, titles = _readers()
    turn = ChatResult.model_validate(
        {
            "textResponse": "The rate is 0.9%.",
            "createdVisualizations": {"objects": [_HEADLINE]},
            "toolCallEvents": [
                _tool_call(
                    "create_adhoc_visualization",
                    {"visualization": {k: v for k, v in _HEADLINE.items() if k != "id"}, "show_to_user": True},
                    {"status": "success", "ref": "viz_1"},
                ),
                _tool_call(
                    "execute_visualization",
                    {"visualization_ref": "viz_1", "max_rows": 10},
                    {
                        "success": True,
                        "data": {
                            "rows": [{"Discount Rate": 0.00912}],
                            "formatted_rows": [{"Discount Rate": "0.9%"}],
                            "row_count": 1,
                            "truncated": False,
                        },
                    },
                ),
            ],
        }
    )
    rendered = render_for_judge(turn, charts, titles)
    assert rendered.endswith("values (as the agent read them): Discount Rate = 0.9%]")
    charts.read.assert_not_called()


def test_a_chart_the_user_never_saw_is_left_out():
    charts, titles = _readers()
    rendered = render_for_judge(_chart_turn("Done.", {**_HEADLINE, "id": ADHOC_VIZ_ID}), charts, titles)
    assert rendered == "Done."
    charts.read.assert_not_called()


def test_a_reply_that_is_only_a_chart_is_not_empty():
    charts, titles = _readers()
    assert render_for_judge(_chart_turn("", _HEADLINE), charts, titles).startswith("[Chart shown to the user:")


def test_the_judge_is_given_the_chart_line_and_the_readers_are_closed():
    client, judge = _pass_client_and_judge()
    client.send_message.return_value = _chart_turn("The value is shown in the chart below.", _HEADLINE)
    charts, titles = _readers()

    with (
        _patched(client, judge),
        patch("gooddata_eval.core.agentic.general_question.ChartValues", return_value=charts) as built_charts,
        patch("gooddata_eval.core.agentic.general_question.ObjectTitles", return_value=titles) as built_titles,
    ):
        summary = run_agentic_general_question(
            host="http://host",
            token="tok",
            workspace_id="ws1",
            question="What is the current value of Discount Rate?",
            expected_output="The current Discount Rate is about 0.9%.",
        )

    built_charts.assert_called_once_with("http://host", "tok", "ws1")
    built_titles.assert_called_once_with("http://host", "tok", "ws1")
    graded = judge.score.call_args.kwargs["actual_output"]
    assert "values: Discount Rate = 0.00912" in graded
    assert summary.best.actual_output == graded
    charts.close.assert_called_once()
    titles.close.assert_called_once()


# --- The judge prompt: examples in the expected output are optional ---------------------
#
# These pin the wiring only. The verdict is an LLM's: ``make calibrate-general-question`` checks it.


def _system_prompt(**judge_kwargs: str) -> str:
    """The system prompt a judge built with these arguments sends."""
    with patch.dict("os.environ", {"OPENAI_API_KEY": "test-key"}), patch("openai.OpenAI") as openai_client:
        judge = LLMJudge(["step one"], **judge_kwargs)
        openai_client.return_value.chat.completions.create.return_value.choices = [
            MagicMock(message=MagicMock(content='{"reasoning": "ok", "score": 1}'))
        ]
        assert judge.score(input="q", expected_output="e", actual_output="a") == (True, "ok")
        return openai_client.return_value.chat.completions.create.call_args.kwargs["messages"][0]["content"]


def test_the_second_look_gives_its_reasoning_before_the_score() -> None:
    assert _system_prompt(output_format=_SECOND_LOOK_OUTPUT_FORMAT) == (
        "You are an impartial evaluator. Score whether the actual output satisfies the criteria.\n\n"
        "Evaluation steps:\n1. step one\n\n"
        "Return a JSON object with exactly three keys, in this order:\n"
        '  "asked": the parts of the INPUT, one per thing it asks for: ["what it is"] for \'What is a bicycle?\', '
        '["what it is", "what it is used for"] for \'What is a bicycle and what is it used for?\'\n'
        '  "reasoning": one or two sentences explaining your decision\n'
        '  "score": 1 if the actual output satisfies all criteria, 0 otherwise\n'
    )


def test_the_contradiction_judge_gives_its_reasoning_before_the_score() -> None:
    assert _system_prompt(output_format=_CONTRADICTION_OUTPUT_FORMAT) == (
        "You are an impartial evaluator. Score whether the actual output satisfies the criteria.\n\n"
        "Evaluation steps:\n1. step one\n\n"
        "Return a JSON object with exactly two keys, in this order:\n"
        '  "reasoning": one or two sentences explaining your decision\n'
        '  "score": 1 if the actual output satisfies all criteria, 0 otherwise\n'
    )


def test_each_judge_is_built_from_its_own_prompt() -> None:
    with patch(
        "gooddata_eval.core.agentic.general_question.LLMJudge",
        side_effect=lambda steps, output_format=None: (steps, output_format),
    ):
        judges = general_question_judges()
    assert judges._asdict() == {
        "strict": (_GENERAL_QUESTION_EVALUATION_STEPS, None),
        "with_chart": (_CHART_EVALUATION_STEPS, None),
        "second_look": (_SECOND_LOOK_STEPS, _SECOND_LOOK_OUTPUT_FORMAT),
        "contradictions": (_CONTRADICTION_STEPS, _CONTRADICTION_OUTPUT_FORMAT),
    }


def test_the_chart_steps_differ_only_in_the_figure_an_unread_chart_leaves_out() -> None:
    changed = [
        chart
        for plain, chart in zip(_GENERAL_QUESTION_EVALUATION_STEPS, _CHART_EVALUATION_STEPS, strict=True)
        if plain != chart
    ]
    assert len(changed) == 1
    assert "judge it as important information that is missing" in changed[0]


_CHART_REPLY = (
    'See the chart.\n\n[Chart shown to the user: bar_chart "Net Sales"; values: not listed (the chart has 90 rows)]'
)
_UNREADABLE = JudgeResponseError("unreadable")


@pytest.mark.parametrize(
    ("actual_output", "answers", "expected"),
    [
        ("a", {"strict": (True, "ok")}, JudgeVerdict(True, "ok")),
        ("a", {"strict": _UNREADABLE}, JudgeVerdict(False, "", "unreadable")),
        ("a", {"strict": (False, "no"), "second_look": (False, "a fact")}, JudgeVerdict(False, "a fact")),
        ("a", {"strict": (False, "no"), "second_look": _UNREADABLE}, JudgeVerdict(False, "", "unreadable")),
        (
            "a",
            {"strict": (False, "no"), "second_look": (True, "only an example"), "contradictions": (True, "none")},
            JudgeVerdict(True, "only an example"),
        ),
        (
            "a",
            {"strict": (False, "no"), "second_look": (True, "only an example"), "contradictions": (False, "wrong use")},
            JudgeVerdict(False, "wrong use"),
        ),
        (
            "a",
            {"strict": (False, "no"), "second_look": (True, "only an example"), "contradictions": _UNREADABLE},
            JudgeVerdict(False, "", "unreadable"),
        ),
        (_CHART_REPLY, {"with_chart": (False, "no figure")}, JudgeVerdict(False, "no figure")),
        (_CHART_REPLY, {"with_chart": (True, "ok")}, JudgeVerdict(True, "ok")),
    ],
)
def test_which_judges_grade_an_answer_and_whose_verdict_counts(
    actual_output: str, answers: dict[str, tuple[bool, str] | JudgeResponseError], expected: JudgeVerdict
) -> None:
    judges = GeneralQuestionJudges(*(MagicMock() for _ in GeneralQuestionJudges._fields))
    for name, answer in answers.items():
        getattr(judges, name).score.side_effect = [answer]
    graded = {"input": "q", "expected_output": "e", "actual_output": actual_output}
    assert grade_general_question(judges, **graded) == expected
    for name in GeneralQuestionJudges._fields:
        assert getattr(judges, name).score.call_args_list == ([call(**graded)] if name in answers else [])


def test_a_judge_without_an_output_format_keeps_the_score_first() -> None:
    """The other judges use this prompt, so the parameter must not change it."""
    assert _system_prompt() == (
        "You are an impartial evaluator. Score whether the actual output satisfies the criteria.\n\n"
        "Evaluation steps:\n1. step one\n\n"
        "Return a JSON object with exactly two keys:\n"
        '  "score": 1 if the actual output satisfies all criteria, 0 otherwise\n'
        '  "reasoning": one sentence explaining your decision\n'
    )
