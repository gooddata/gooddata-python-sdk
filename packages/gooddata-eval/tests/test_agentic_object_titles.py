# (C) 2026 GoodData Corporation. All rights reserved.
# SPDX-License-Identifier: LicenseRef-GoodData-Enterprise
from collections.abc import Callable

import httpx
from gooddata_eval.core.agentic._object_titles import ObjectTitles

# Shapes trimmed from the globalmart fixture's entity API.
_TITLES = {
    "/api/v1/entities/workspaces/ws1/metrics/total_sales_amount_daily_store": "Total Sales Amount (Daily Store Sales)",
    "/api/v1/entities/workspaces/ws1/labels/dim_store.store_format": "Store Format",
    "/api/v1/entities/workspaces/ws1/datasets/transaction_date": "Transaction Date",
    "/api/v1/entities/workspaces/ws1/attributes/transaction_date.quarter": "Transaction Date - Quarter/Year",
}


def _titles(
    handler: Callable[[httpx.Request], httpx.Response] | None = None,
) -> tuple[ObjectTitles, list[str]]:
    requested: list[str] = []

    def _default(request: httpx.Request) -> httpx.Response:
        requested.append(request.url.path)
        assert request.headers["Authorization"] == "Bearer tok"
        title = _TITLES.get(request.url.path)
        if title is None:
            return httpx.Response(404, json={"title": "Not Found"})
        return httpx.Response(200, json={"data": {"id": "x", "attributes": {"title": title}}})

    transport = httpx.MockTransport(handler or _default)
    return ObjectTitles("http://host/", "tok", "ws1", transport=transport), requested


def test_a_reference_is_written_out_with_its_title() -> None:
    titles, _ = _titles()
    text = "{metric/total_sales_amount_daily_store} fell, led by {label/dim_store.store_format} Outlet."
    assert titles.resolve(text) == (
        "Total Sales Amount (Daily Store Sales) (metric/total_sales_amount_daily_store) fell, "
        "led by Store Format (label/dim_store.store_format) Outlet."
    )


def test_an_id_the_workspace_does_not_have_is_marked_unknown() -> None:
    titles, _ = _titles()
    assert titles.resolve("See {metric/made_up}.") == "See [unknown metric: made_up]."


def test_each_object_is_looked_up_once() -> None:
    titles, requested = _titles()
    titles.resolve("{metric/total_sales_amount_daily_store} and {metric/total_sales_amount_daily_store}")
    titles.resolve("{metric/total_sales_amount_daily_store}")
    assert requested == ["/api/v1/entities/workspaces/ws1/metrics/total_sales_amount_daily_store"]


def test_a_reference_stays_as_it_is_when_the_metadata_cannot_be_read() -> None:
    titles, _ = _titles(lambda _request: httpx.Response(503))
    assert titles.resolve("{metric/a} fell.") == "{metric/a} fell."

    def _down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    titles, _ = _titles(_down)
    assert titles.resolve("{fact/rating} fell.") == "{fact/rating} fell."


def test_an_object_without_a_title_keeps_its_reference() -> None:
    titles, _ = _titles(lambda _request: httpx.Response(200, json={"data": {"attributes": {}}}))
    assert titles.resolve("{dashboard/d1}") == "{dashboard/d1}"


def test_text_without_references_needs_no_request() -> None:
    titles, requested = _titles()
    assert titles.resolve("Sales fell {by} 20% in metric/x.") == "Sales fell {by} 20% in metric/x."
    assert requested == []
    titles.close()


def test_date_references_are_read_as_datasets_and_attributes() -> None:
    titles, _ = _titles()
    text = "By {date/transaction_date}, per {date_attribute/transaction_date.quarter}."
    assert titles.resolve(text) == (
        "By Transaction Date (date/transaction_date), per "
        "Transaction Date - Quarter/Year (date_attribute/transaction_date.quarter)."
    )


def test_an_id_may_start_with_a_hyphen() -> None:
    titles, requested = _titles()
    assert titles.resolve("{metric/-sales}") == "[unknown metric: -sales]"
    assert requested == ["/api/v1/entities/workspaces/ws1/metrics/-sales"]


def test_a_body_that_is_not_json_keeps_the_reference() -> None:
    titles, _ = _titles(lambda _request: httpx.Response(200, text="<html>"))
    assert titles.resolve("{metric/a}") == "{metric/a}"


def test_a_malformed_id_is_left_alone_without_a_request() -> None:
    titles, requested = _titles()
    text = "{metric/../../users} {metric/.hidden} {metric/a?b} {metric/a:b} {metric/rev\x01} {parameter/p1}"
    assert titles.resolve(text) == text
    assert requested == []


def test_a_closed_lookup_can_resolve_again() -> None:
    titles, requested = _titles()
    titles.resolve("{metric/made_up}")
    titles.close()
    assert titles.resolve("{fact/rating}") == "[unknown fact: rating]"
    assert len(requested) == 2


def test_a_failed_lookup_is_tried_again() -> None:
    answers = [httpx.Response(503), httpx.Response(200, json={"data": {"attributes": {"title": "Revenue"}}})]
    titles, _ = _titles(lambda _request: answers.pop(0))
    assert titles.resolve("{metric/revenue}") == "{metric/revenue}"
    assert titles.resolve("{metric/revenue}") == "Revenue (metric/revenue)"
