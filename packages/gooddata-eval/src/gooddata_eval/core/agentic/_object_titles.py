# (C) 2026 GoodData Corporation. All rights reserved.
"""Object references in an answer, written out with their titles for an LLM judge.

The agent writes a workspace object as ``{metric/<id>}`` and the UI shows the object's title in its
place. A judge reading the raw token cannot tell a real metric from a made-up one, so each token is
replaced with ``<title> (<type>/<id>)`` from the workspace metadata. An id the workspace does not have
becomes ``[unknown <type>: <id>]``. When the metadata cannot be read, the token stays as it is: the
judge then grades what the user would have seen without the lookup.
"""

from __future__ import annotations

import logging
import re

import httpx

_log = logging.getLogger(__name__)

# The reference types gen-ai writes (its ObjectType) that have an entity collection to read the title from.
# A date dataset is a dataset and a date attribute an attribute there.
_COLLECTIONS = {
    "metric": "metrics",
    "fact": "facts",
    "attribute": "attributes",
    "date_attribute": "attributes",
    "label": "labels",
    "dataset": "datasets",
    "date": "datasets",
    "visualization": "visualizationObjects",
    "dashboard": "analyticalDashboards",
    "filter_context": "filterContexts",
}
# Ids follow the entity API's id pattern, so a malformed one never becomes a different request.
_TOKEN = re.compile(r"\{(" + "|".join(_COLLECTIONS) + r")/((?!\.)[.A-Za-z0-9_-]{1,255})\}")
# Sentinel for an id the workspace does not have.
_MISSING = ""


class ObjectTitles:
    """Looks up the titles of one workspace's objects.

    A title and an id the workspace does not have are kept for later runs; a lookup that failed is tried again.
    """

    def __init__(
        self,
        host: str,
        token: str,
        workspace_id: str,
        *,
        timeout: float = 30.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._transport = transport
        self._base = f"{host.rstrip('/')}/api/v1/entities/workspaces/{workspace_id}"
        self._auth = {"Authorization": f"Bearer {token}"}
        self._timeout = timeout
        self._client: httpx.Client | None = None
        self._titles: dict[tuple[str, str], str] = {}

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None

    def _title(self, kind: str, object_id: str) -> str | None:
        """The object's title, ``_MISSING`` when the workspace has no such object, None when it cannot be read."""
        key = (kind, object_id)
        if key in self._titles:
            return self._titles[key]
        title = self._fetch(kind, object_id)
        if title is not None:
            self._titles[key] = title
        return title

    def _fetch(self, kind: str, object_id: str) -> str | None:
        if self._client is None:
            self._client = httpx.Client(timeout=self._timeout, transport=self._transport)
        url = f"{self._base}/{_COLLECTIONS[kind]}/{object_id}"
        try:
            resp = self._client.get(url, headers=self._auth)
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            _log.warning("Could not read the title of %s/%s: %s", kind, object_id, exc)
            return None
        if resp.status_code == 404:
            return _MISSING
        if resp.status_code != 200:
            _log.warning("Could not read the title of %s/%s: HTTP %s", kind, object_id, resp.status_code)
            return None
        try:
            body = resp.json()
        except ValueError:
            return None
        data = body.get("data") if isinstance(body, dict) else None
        attributes = data.get("attributes") if isinstance(data, dict) else None
        title = attributes.get("title") if isinstance(attributes, dict) else None
        return title.strip() if isinstance(title, str) and title.strip() else None

    def resolve(self, text: str) -> str:
        """``text`` with every object reference written out as its title."""

        def _replace(match: re.Match[str]) -> str:
            kind, object_id = match.group(1), match.group(2)
            title = self._title(kind, object_id)
            if title is None:
                return match.group(0)
            if title == _MISSING:
                return f"[unknown {kind}: {object_id}]"
            return f"{title} ({kind}/{object_id})"

        return _TOKEN.sub(_replace, text)
