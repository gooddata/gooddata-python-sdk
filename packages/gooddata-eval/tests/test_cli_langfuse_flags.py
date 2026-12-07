# (C) 2026 GoodData Corporation
"""--langfuse-item-id / --langfuse-item-metadata / --run-metadata-json.

The three flags that let a caller run part of a Langfuse dataset and say what the run was,
plus a regression guard that a run using none of them is dispatched exactly as before.
"""

import json
from unittest.mock import patch

import pytest
from gooddata_eval.cli import main as cli_main
from gooddata_eval.core.config import RunConfig
from gooddata_eval.core.dataset.langfuse_source import DatasetItemNotFoundError

_BASE = ["run", "--host", "h", "--workspace", "w", "--langfuse-dataset", "search_tool_dataset"]


def test_item_id_is_repeatable():
    args = cli_main.parse_args([*_BASE, "--langfuse-item-id", "q1-en", "--langfuse-item-id", "q2-en"])
    assert args.langfuse_item_ids == ["q1-en", "q2-en"]


def test_item_metadata_parses_key_value_pairs():
    args = cli_main.parse_args(
        [*_BASE, "--langfuse-item-metadata", "language=es", "--langfuse-item-metadata", "complexity=Basic"]
    )
    assert args.langfuse_item_metadata == [("language", "es"), ("complexity", "Basic")]


@pytest.mark.parametrize("bad", ["language", "=es", "  =es"])
def test_item_metadata_rejects_a_pair_without_a_key(bad):
    with pytest.raises(SystemExit):
        cli_main.parse_args([*_BASE, "--langfuse-item-metadata", bad])


def test_item_metadata_keeps_an_empty_value():
    """`key=` is a real filter -- an item whose metadata holds "" for that key."""
    args = cli_main.parse_args([*_BASE, "--langfuse-item-metadata", "language="])
    assert args.langfuse_item_metadata == [("language", "")]


def test_item_metadata_keeps_edge_whitespace_in_the_value():
    """The value is matched exactly; stripping it would make " padded " unmatchable."""
    args = cli_main.parse_args([*_BASE, "--langfuse-item-metadata", " label = padded "])
    assert args.langfuse_item_metadata == [("label", " padded ")]


def test_first_duplicate_metadata_key_finds_a_repeat():
    assert cli_main._first_duplicate_metadata_key([("language", "en"), ("complexity", "Basic")]) is None
    assert cli_main._first_duplicate_metadata_key([("language", "en"), ("language", "fr")]) == "language"


def test_cli_rejects_repeated_item_metadata_keys(capsys):
    """dict(pairs) would silently keep only 'fr', reading as the filter the run asked for."""
    exit_code = cli_main.main(
        [*_BASE, "--langfuse-item-metadata", "language=en", "--langfuse-item-metadata", "language=fr"]
    )
    assert exit_code == 2
    assert "language" in capsys.readouterr().err


def test_all_three_flags_default_to_empty():
    args = cli_main.parse_args([*_BASE])
    assert args.langfuse_item_ids == []
    assert args.langfuse_item_metadata == []
    assert args.run_metadata_json is None


def test_run_metadata_json_is_read_from_the_file(tmp_path):
    path = tmp_path / "run.json"
    path.write_text(json.dumps({"agent_id": "a-1", "child_workspace_id": "ws-1"}), encoding="utf-8")
    assert cli_main._load_run_metadata(str(path)) == {"agent_id": "a-1", "child_workspace_id": "ws-1"}


@pytest.mark.parametrize("payload", ["[1, 2]", '"a string"', "42"])
def test_run_metadata_json_rejects_a_non_object(tmp_path, payload):
    """Dataset-run metadata is merged key by key, so a list has nowhere to go."""
    path = tmp_path / "run.json"
    path.write_text(payload, encoding="utf-8")
    with pytest.raises(ValueError, match="expected a JSON object"):
        cli_main._load_run_metadata(str(path))


def test_run_metadata_json_rejects_malformed_json(tmp_path):
    path = tmp_path / "run.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError, match="not valid JSON"):
        cli_main._load_run_metadata(str(path))


def test_run_metadata_json_that_cannot_be_read_is_an_operational_error(tmp_path, capsys):
    """An unreadable --run-metadata-json path (here a directory) exits 2 with an error, not a traceback."""
    with patch.object(cli_main, "resolve_connection", return_value=("h", "t")):
        exit_code = cli_main.main([*_BASE, "--run-metadata-json", str(tmp_path)])
    assert exit_code == 2
    assert "cannot read" in capsys.readouterr().err


@pytest.mark.parametrize("key", ["tags", "testing_framework", "model_version"])
def test_run_metadata_json_refuses_the_trace_control_keys(tmp_path, key):
    """They would change the traces on the agentic path; refused before any agent call."""
    path = tmp_path / "run.json"
    path.write_text(json.dumps({"agent_id": "a-1", key: "x"}), encoding="utf-8")
    with pytest.raises(ValueError, match=f"{key} cannot be set from the file"):
        cli_main._load_run_metadata(str(path))


def test_run_metadata_json_accepts_the_labels_a_caller_records(tmp_path):
    """Plain labels such as model and reasoning_effort pass through; gd-eval overwrites its own."""
    path = tmp_path / "run.json"
    labels = {"agent_id": "a-1", "model": "gpt-5.2", "reasoning_effort": "low", "provider_type": "openai"}
    path.write_text(json.dumps(labels), encoding="utf-8")
    assert cli_main._load_run_metadata(str(path)) == labels


class _StopAfterChecks(Exception):
    pass


def test_run_metadata_json_without_langfuse_warns_and_the_run_goes_on(monkeypatch, capsys):
    """A dry run may pass the same arguments as the real one, so this warns rather than refuses."""

    def _stop(config):
        raise _StopAfterChecks

    monkeypatch.setattr(cli_main, "_load_dataset", _stop)
    config = RunConfig(host="h", token="t", workspace_id="w", langfuse_dataset="ds", run_metadata={"agent_id": "a-1"})
    with pytest.raises(_StopAfterChecks):
        cli_main._run(config)
    assert "--run-metadata-json is ignored without --langfuse" in capsys.readouterr().err


def test_item_filters_reach_load_langfuse_dataset():
    config = RunConfig(
        host="h",
        token="t",
        workspace_id="w",
        langfuse_dataset="search_tool_dataset",
        kind="search_tool",
        item_ids=("q1-en",),
        item_metadata_filter={"language": "en"},
    )
    with patch("gooddata_eval.core.dataset.langfuse_source.load_langfuse_dataset") as load:
        cli_main._load_dataset(config)
    load.assert_called_once_with(
        "search_tool_dataset",
        default_test_kind="search_tool",
        item_ids=("q1-en",),
        metadata_filter={"language": "en"},
    )


def test_without_the_flags_the_loader_is_called_as_before():
    """Regression guard: an unfiltered Langfuse run must pass None, not an empty container.

    An empty tuple reaching `item_ids` would select zero items and raise, turning every
    existing unfiltered run into an error.
    """
    config = RunConfig(host="h", token="t", workspace_id="w", langfuse_dataset="ds", kind="search_tool")
    with patch("gooddata_eval.core.dataset.langfuse_source.load_langfuse_dataset") as load:
        cli_main._load_dataset(config)
    load.assert_called_once_with("ds", default_test_kind="search_tool", item_ids=None, metadata_filter=None)


@pytest.mark.parametrize(
    "extra",
    [{"item_ids": ("q1-en",)}, {"item_metadata_filter": {"language": "es"}}],
)
def test_item_filters_with_a_local_dataset_are_refused(tmp_path, capsys, extra):
    """Ignoring them would run the whole local folder and report it as that language."""
    config = RunConfig(host="h", token="t", workspace_id="w", dataset_folder=tmp_path, **extra)
    assert cli_main._run(config) != 0
    assert "require --langfuse-dataset" in capsys.readouterr().err


def test_an_unknown_item_id_is_an_operational_error_not_a_traceback(capsys):
    """An unknown --langfuse-item-id exits 2 with an error, not a traceback."""
    missing = DatasetItemNotFoundError("search_tool_dataset", ["q1-zz"])
    with (
        patch.object(cli_main, "resolve_connection", return_value=("h", "t")),
        patch("gooddata_eval.core.dataset.langfuse_source.load_langfuse_dataset", side_effect=missing),
    ):
        exit_code = cli_main.main([*_BASE, "--langfuse-item-id", "q1-zz"])
    assert exit_code == 2
    assert "q1-zz" in capsys.readouterr().err


# run_metadata's journey into the dataset-run metadata is covered behaviourally in
# test_agentic_runner.py, next to the --tag case it merges with.
