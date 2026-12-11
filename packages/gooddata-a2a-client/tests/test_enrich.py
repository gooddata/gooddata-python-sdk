# (C) 2026 GoodData Corporation
import logging
from typing import Any

import httpx
import pytest
from gooddata_a2a_client import Answer, ClarifyingQuestion, Credential, Suggestion
from gooddata_a2a_client.enrich import (
    TitleResolver,
    drop_repeated_metrics,
    normalize_rows,
    references,
    replace_references,
)
from gooddata_a2a_client.testing import FakeGoodDataServer
from pydantic import SecretStr

pytestmark = pytest.mark.anyio

JANE = Credential(token=SecretStr("jane-token"))
TITLES = {"metric/net_sales": "Net Sales", "label/product_id": "Product ID"}


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def lookups(server: FakeGoodDataServer) -> list[str]:
    return [r.path.split("/workspaces/", 1)[1] for r in server.requests if "/entities/workspaces/" in r.path]


def data(metrics: list[str], rows: list[list[Any]], formatted: list[list[Any]] | None = None) -> dict[str, Any]:
    names = ["Product", *metrics]
    return {
        "columns": [{"name": "Product", "type": "attribute"}] + [{"name": m, "type": "metric"} for m in metrics],
        "rows": [dict(zip(names, row, strict=True)) for row in rows],
        "formattedRows": [dict(zip(names, row, strict=True)) for row in formatted or []],
        "rowCount": len(rows),
    }


def test_repeated_metric_is_dropped_only_when_every_row_agrees() -> None:
    same = [{"Revenue": 1, "Revenue (2)": 1}, {"Revenue": 2, "Revenue (2)": 2}]
    differs = [{"Revenue": 1, "Revenue (2)": 1}, {"Revenue": 2, "Revenue (2)": 3}]
    assert drop_repeated_metrics(same, ["Revenue", "Revenue (2)"]) == ["Revenue"]
    assert drop_repeated_metrics(differs, ["Revenue", "Revenue (2)"]) == ["Revenue", "Revenue (2)"]
    assert drop_repeated_metrics(same, ["Revenue (2)"]) == ["Revenue (2)"]
    assert drop_repeated_metrics([{"A": 1, "B": 1}], ["A", "B"]) == ["A", "B"]


def test_normalize_rows_keeps_columns_in_step_and_prefers_formatted_values() -> None:
    normalized = normalize_rows(
        data(["Revenue", "Revenue (2)"], [["A", 10, 10], ["B", 20, 20]], formatted=[["A", "$10", "$10"]])
    )
    assert [c["name"] for c in normalized["columns"]] == ["Product", "Revenue"]
    assert normalized["row_labels"] == [("A",), ("B",)]
    assert normalized["rows"] == [(10,), (20,)]
    # The second row has no formatted values, so its raw value stands in.
    assert normalized["formatted_rows"] == [("$10",), (20,)]
    assert (normalized["row_count"], normalized["truncated"]) == (2, False)


def test_normalize_rows_skips_bad_rows_without_shifting_formatted_values() -> None:
    raw = data(["Revenue"], [["A", 1], ["B", 2]], formatted=[["A", "one"], ["B", "two"]])
    raw["rows"].insert(0, "garbage")
    raw["formattedRows"].insert(0, {})
    del raw["rowCount"]
    raw["truncated"] = True
    normalized = normalize_rows(raw)
    assert normalized["formatted_rows"] == [("one",), ("two",)]
    assert (normalized["row_count"], normalized["truncated"]) == (2, True)


def test_references_are_found_once_and_unresolved_ones_show_their_id() -> None:
    text = "{metric/net_sales} by {label/product_id}, then {metric/net_sales} and {widget/x}"
    assert references(text) == [("metric", "net_sales"), ("label", "product_id")]
    assert replace_references(text, {("metric", "net_sales"): "Net Sales"}) == (
        "Net Sales by product_id, then Net Sales and {widget/x}"
    )


async def test_dashboards_and_visualizations_resolve_to_their_titles() -> None:
    # The alert skill lists dashboards as references and asks the user to pick one.
    titles = {"dashboard/bf43": "Sales overview", "visualization/v1": "Revenue trend"}
    server = FakeGoodDataServer(titles=titles)
    async with server.client() as http:
        resolver = TitleResolver(http, server.host)
        text = "1) {dashboard/bf43}\n2) {dashboard/gone}\nSee {visualization/v1}."
        resolved = await resolver.resolve(text, workspace=server.workspace, credential=JANE)
    assert resolved == "1) Sales overview\n2) gone\nSee Revenue trend."
    assert sorted(lookups(server)) == [
        "demo/analyticalDashboards/bf43",
        "demo/analyticalDashboards/gone",
        "demo/visualizationObjects/v1",
    ]


async def test_titles_are_looked_up_once_per_object_with_the_users_token() -> None:
    server = FakeGoodDataServer(titles=TITLES)
    async with server.client() as http:
        resolver = TitleResolver(http, server.host)
        text = "{metric/net_sales} for {label/product_id}; {metric/net_sales} again"
        first = await resolver.resolve(text, workspace=server.workspace, credential=JANE)
        second = await resolver.resolve(text, workspace=server.workspace, credential=JANE)
    assert first == second == "Net Sales for Product ID; Net Sales again"
    assert sorted(lookups(server)) == ["demo/labels/product_id", "demo/metrics/net_sales"]
    assert {r.authorization for r in server.requests} == {"Bearer jane-token"}


async def test_unresolved_titles_stay_bare_and_are_tried_again() -> None:
    server = FakeGoodDataServer(titles=TITLES)
    async with server.client() as http:
        resolver = TitleResolver(http, server.host)
        for _ in range(2):
            text = await resolver.resolve("{metric/secret}", workspace=server.workspace, credential=JANE)
            assert text == "secret"
    assert lookups(server) == ["demo/metrics/secret", "demo/metrics/secret"]


async def test_titles_are_cached_per_workspace_until_the_ttl() -> None:
    server = FakeGoodDataServer(titles=TITLES)
    clock = Clock()
    async with server.client() as http:
        resolver = TitleResolver(http, server.host, ttl_s=60, clock=clock)
        refs = [("metric", "net_sales")]
        await resolver.titles(refs, workspace=server.workspace, credential=JANE)
        await resolver.titles(refs, workspace=server.workspace, credential=JANE)
        await resolver.titles(refs, workspace="other", credential=JANE)
        clock.now = 61
        await resolver.titles(refs, workspace=server.workspace, credential=JANE)
    assert lookups(server) == ["demo/metrics/net_sales", "other/metrics/net_sales", "demo/metrics/net_sales"]


async def test_the_title_cache_stays_within_its_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("gooddata_a2a_client.enrich._MAX_CACHED", 2)
    server = FakeGoodDataServer(titles={"metric/a": "A", "metric/b": "B", "metric/c": "C"})
    async with server.client() as http:
        resolver = TitleResolver(http, server.host, ttl_s=60, clock=Clock())
        for name in ("a", "b", "c"):
            await resolver.titles([("metric", name)], workspace=server.workspace, credential=JANE)
        assert len(resolver._cache) == 2
        await resolver.titles([("metric", "c")], workspace=server.workspace, credential=JANE)
        await resolver.titles([("metric", "a")], workspace=server.workspace, credential=JANE)
    assert lookups(server) == ["demo/metrics/a", "demo/metrics/b", "demo/metrics/c", "demo/metrics/a"]


@pytest.mark.parametrize("failure", [500, httpx.ConnectError])
async def test_a_failed_lookup_leaves_the_id_and_logs_no_token(
    failure: int | type[httpx.TransportError], caplog: pytest.LogCaptureFixture
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if isinstance(failure, int):
            return httpx.Response(failure, text=f"boom {request.headers['authorization']}")
        raise failure("down", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        with caplog.at_level(logging.WARNING):
            text = await TitleResolver(http, "https://h").resolve("{fact/price}", workspace="w", credential=JANE)
    assert text == "price"
    assert "fact/price" in caplog.text
    assert "jane-token" not in caplog.text


async def test_apply_resolves_text_questions_and_suggestions_and_keeps_raw_text() -> None:
    server = FakeGoodDataServer(titles=TITLES)
    answer = Answer(
        text="Use {metric/net_sales}?",
        raw_text="Use {metric/net_sales}?",
        state="input-required",
        questions=(ClarifyingQuestion(text="Which?", control_type="radio", options=("{metric/net_sales}", "Other")),),
        suggestions=(Suggestion(text="By {label/product_id}", query="q", kind="action"),),
    )
    async with server.client() as http:
        resolver = TitleResolver(http, server.host)
        titled = await resolver.apply(answer, workspace=server.workspace, credential=JANE)
        untouched = await resolver.apply(Answer(text="plain"), workspace=server.workspace, credential=JANE)
    assert titled.text == "Use Net Sales?"
    assert titled.raw_text == "Use {metric/net_sales}?"
    assert titled.questions[0].options == ("Net Sales", "Other")
    assert titled.questions[0].control_type == "radio"
    assert titled.suggestions[0] == Suggestion(text="By Product ID", query="q", kind="action")
    assert untouched.text == "plain"
    assert len(lookups(server)) == 2
