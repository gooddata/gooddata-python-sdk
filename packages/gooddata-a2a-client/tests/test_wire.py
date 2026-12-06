# (C) 2026 GoodData Corporation
from typing import Literal

import pytest
from a2a.types import StreamResponse
from gooddata_a2a_client import ProtocolError
from gooddata_a2a_client._wire import TaskFolder, WireEvent, from_json, from_stream_response
from gooddata_a2a_client.config import AgentConfig
from gooddata_a2a_client.discovery import Discovery, endpoint_url
from gooddata_a2a_client.enrich import normalize_rows
from gooddata_a2a_client.identity import StaticToken
from gooddata_a2a_client.identity.base import IdentityContext
from gooddata_a2a_client.testing import FakeGoodDataServer, load_stream, stream_names
from gooddata_a2a_client.transport import A2ATransport
from google.protobuf.json_format import ParseDict

pytestmark = pytest.mark.anyio

Protocol = Literal["1.0", "0.3"]
PROTOCOLS: tuple[Protocol, ...] = ("1.0", "0.3")


def fold_raw(name: str, protocol: Protocol, turn: int = 0) -> TaskFolder:
    folder = TaskFolder()
    for event in load_stream(name, protocol)[turn].events:
        folder.apply(from_json(event))
    return folder


async def fold_sdk(name: str, protocol: Protocol) -> TaskFolder:
    server = FakeGoodDataServer(streams=[name], card="dual" if protocol == "1.0" else "v03")
    config = AgentConfig(host=server.host, token="t")
    async with server.client() as http:
        credential = await StaticToken("t").credential_for(None, IdentityContext(http=http, host=config.host))
        agent = await Discovery(http).resolve(endpoint_url(config.host, server.workspace, "a"), credential)
        assert agent.protocol_version == protocol
        folder = TaskFolder()
        async for event in A2ATransport(http).stream(agent, question="q", credential=credential):
            folder.apply(event)
    return folder


@pytest.mark.parametrize("protocol", PROTOCOLS)
@pytest.mark.parametrize("name", stream_names())
async def test_sdk_and_raw_paths_fold_to_the_same_task(name: str, protocol: Protocol) -> None:
    raw = fold_raw(name, protocol)
    sdk = await fold_sdk(name, protocol)
    assert sdk.state == raw.state
    assert sdk.context_id == raw.context_id
    assert sdk.task.get("status") == raw.task.get("status")
    assert sdk.task.get("artifacts") == raw.task.get("artifacts")


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_states_and_roles_are_normalized(protocol: Protocol) -> None:
    chart = fold_raw("chart_follow_up", protocol)
    assert chart.state == "completed"
    assert chart.is_terminal
    assert chart.task["status"]["message"]["role"] == "agent"
    assert [a["name"] for a in chart.task["artifacts"]] == ["visualization", "visualization-data"]
    assert "kind" not in chart.task["status"]["message"]["parts"][0]

    assert fold_raw("input_required_prose_only", protocol).state == "input-required"
    assert fold_raw("failed", protocol).state == "failed"
    closed = fold_raw("closed_before_terminal", protocol)
    assert closed.state == "working"
    assert not closed.is_terminal


def test_part_content_is_kept_as_sent() -> None:
    event = from_json(
        {
            "kind": "artifact-update",
            "taskId": "t",
            "contextId": "c",
            "artifact": {
                "artifactId": "a",
                "name": "x",
                "parts": [{"kind": "data", "data": {"kind": "keep", "state": "TASK_STATE_X"}}],
            },
        }
    )
    assert event.payload["artifact"]["parts"] == [{"data": {"kind": "keep", "state": "TASK_STATE_X"}}]


def test_1_0_file_part_becomes_a_file_object() -> None:
    event = from_json({"message": {"role": "ROLE_AGENT", "parts": [{"url": "https://x/a.pdf", "filename": "a.pdf"}]}})
    assert event.payload["parts"] == [{"file": {"url": "https://x/a.pdf", "filename": "a.pdf"}}]


def test_artifact_updates_replace_or_append_by_id() -> None:
    folder = TaskFolder()

    def artifact(parts: list[str], *, append: bool) -> WireEvent:
        return from_json(
            {
                "artifactUpdate": {
                    "taskId": "t",
                    "contextId": "c",
                    "append": append,
                    "artifact": {"artifactId": "a1", "name": "doc", "parts": [{"text": p} for p in parts]},
                }
            }
        )

    folder.apply(artifact(["one"], append=False))
    folder.apply(artifact(["two"], append=True))
    assert folder.task["artifacts"][0]["parts"] == [{"text": "one"}, {"text": "two"}]
    folder.apply(artifact(["fresh"], append=False))
    assert folder.task["artifacts"] == [{"artifactId": "a1", "name": "doc", "parts": [{"text": "fresh"}]}]
    assert (folder.task_id, folder.context_id) == ("t", "c")


def test_a_bare_message_completes_the_task() -> None:
    folder = TaskFolder()
    folder.apply(
        from_json({"kind": "message", "role": "agent", "parts": [{"kind": "text", "text": "hi"}], "contextId": "c"})
    )
    assert folder.state == "completed"
    assert folder.task["status"]["message"]["parts"] == [{"text": "hi"}]
    assert folder.context_id == "c"


def test_a_task_event_keeps_artifacts_seen_before_it() -> None:
    folder = TaskFolder()
    folder.apply(
        from_json({"artifactUpdate": {"taskId": "t", "artifact": {"artifactId": "a", "name": "x", "parts": []}}})
    )
    folder.apply(from_json({"task": {"id": "t", "contextId": "c", "status": {"state": "TASK_STATE_WORKING"}}}))
    assert [a["name"] for a in folder.task["artifacts"]] == ["x"]
    assert folder.state == "working"


@pytest.mark.parametrize("result", [[], {"unexpected": {}}, {"kind": "mystery"}, {"statusUpdate": "nope"}])
def test_unknown_events_raise_protocol_error(result: object) -> None:
    with pytest.raises(ProtocolError):
        from_json(result)


def test_numbers_in_a_protobuf_data_part_keep_their_json_type() -> None:
    # a2a-sdk carries a data part as a protobuf Value, which stores every number as a double.
    data = {
        "columns": [{"name": "p", "type": "attribute"}, {"name": "v", "type": "metric"}],
        "rowCount": 1000,
        "truncated": True,
        "rows": [{"p": "A", "v": 3}, {"p": "B", "v": 12.5}],
    }
    response = ParseDict(
        {
            "artifactUpdate": {
                "taskId": "t",
                "contextId": "c",
                "artifact": {"artifactId": "a", "name": "visualization-data", "parts": [{"data": data}]},
            }
        },
        StreamResponse(),
    )
    sent = from_stream_response(response).payload["artifact"]["parts"][0]["data"]
    assert sent["rowCount"] == 1000
    assert isinstance(sent["rowCount"], int)
    assert [row["v"] for row in sent["rows"]] == [3, 12.5]
    assert isinstance(sent["rows"][0]["v"], int)
    normalized = normalize_rows(sent)
    assert (normalized["row_count"], normalized["truncated"], len(normalized["rows"])) == (1000, True, 2)
