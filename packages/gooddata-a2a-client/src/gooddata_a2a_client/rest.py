# (C) 2026 GoodData Corporation
"""Read GoodData's entities API as one of your users, with the agent's HTTP pool and credentials."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

import httpx

from gooddata_a2a_client._http import headers as request_headers
from gooddata_a2a_client.errors import AuthRejected, ConfigError, ProtocolError, TransientError
from gooddata_a2a_client.identity import AuthProvider, Credential, IdentityContext

if TYPE_CHECKING:
    from gooddata_a2a_client.agent import GoodDataAgent

JSON_API = "application/vnd.gooddata.api+json"
DEFAULT_PAGE_SIZE = 100
_TIMEOUT_S = 30.0
_MAX_PAGES = 100


class EntityClient:
    """GET requests to `/api/v1/entities/...`, each signed with the end user's own credential.

    GoodData answers with what that user may see, so a listing is already filtered to the user's access.
    """

    def __init__(self, http: httpx.AsyncClient, host: str, auth: AuthProvider) -> None:
        """Create the client.

        Args:
            http: The agent's shared HTTP pool.
            host: The normalized GoodData host.
            auth: Makes each user's credential.
        """
        self._http = http
        self._host = host
        self._auth = auth

    async def credential(self, user: str | None) -> Credential:
        """Return the credential requests for `user` are signed with."""
        return await self._auth.credential_for(user, IdentityContext(http=self._http, host=self._host))

    async def get(
        self,
        path: str,
        *,
        user: str | None = None,
        credential: Credential | None = None,
        params: Mapping[str, str | int] | None = None,
    ) -> dict[str, Any]:
        """GET one JSON:API document.

        Args:
            path: The path under the host, such as `/api/v1/entities/workspaces/sales`.
            user: Whose credential signs the request; ignored when `credential` is given.
            credential: A credential already made for the user, to sign several requests with one.
            params: Query parameters.

        Returns:
            The JSON document.

        Raises:
            AuthRejected: GoodData refused the credential (401 or 403).
            ConfigError: The object does not exist, or GoodData refused the request as malformed.
            TransientError: GoodData could not be reached, or answered 429 or 5xx.
            ProtocolError: The answer was not a JSON object.
        """
        credential = credential or await self.credential(user)
        return await self._get(f"{self._host}{path}", credential, params)

    async def list_all(
        self,
        path: str,
        *,
        user: str | None = None,
        credential: Credential | None = None,
        params: Mapping[str, str | int] | None = None,
        page_size: int = DEFAULT_PAGE_SIZE,
        max_items: int | None = None,
    ) -> list[dict[str, Any]]:
        """GET every page of a collection and return its `data` items.

        Pages are followed through `links.next`, only while it stays on the GoodData host, until a
        page comes back shorter than `page_size`.

        Args:
            path: The collection path, such as `/api/v1/entities/workspaces`.
            user: Whose credential signs the requests; ignored when `credential` is given.
            credential: A credential already made for the user.
            params: Query parameters besides paging.
            page_size: Items per page.
            max_items: Stop after this many items; every page when None.

        Returns:
            The items, in GoodData's order.

        Raises:
            AuthRejected, ConfigError, TransientError, ProtocolError: As `get()`.
        """
        credential = credential or await self.credential(user)
        url: str | None = f"{self._host}{path}"
        query: Mapping[str, str | int] | None = {**(params or {}), "page": 0, "size": page_size}
        items: list[dict[str, Any]] = []
        for _ in range(_MAX_PAGES):
            if url is None:
                break
            document = await self._get(url, credential, query)
            data = document.get("data")
            if not isinstance(data, list):
                raise ProtocolError(detail=f"GoodData's listing of {path} has no data list.")
            items.extend(item for item in data if isinstance(item, dict))
            if max_items is not None and len(items) >= max_items:
                return items[:max_items]
            # GoodData links a next page even from the last one; a short page is the last.
            if len(data) < page_size:
                break
            links = document.get("links")
            following = links.get("next") if isinstance(links, dict) else None
            # The credential goes only to GoodData's host, whatever a response links to.
            url = following if isinstance(following, str) and following.startswith(f"{self._host}/") else None
            query = None
        return items

    async def _get(self, url: str, credential: Credential, params: Mapping[str, str | int] | None) -> dict[str, Any]:
        try:
            response = await self._http.get(
                url,
                params=params,
                headers=request_headers(credential.authorization(), accept=JSON_API),
                timeout=_TIMEOUT_S,
            )
        except httpx.TransportError as error:
            raise TransientError(detail=f"GoodData could not be reached ({type(error).__name__}).") from error
        status = response.status_code
        if status in (401, 403):
            raise AuthRejected(detail=f"GoodData refused the credential (HTTP {status}) for {response.url.path}.")
        if status == 429 or status >= 500:
            raise TransientError(detail=f"GoodData answered HTTP {status} for {response.url.path}.")
        if status >= 400:
            raise ConfigError(detail=f"GoodData refused {response.url.path} (HTTP {status}).")
        try:
            document = response.json()
        except ValueError as error:
            raise ProtocolError(detail=f"GoodData's answer for {response.url.path} is not JSON.") from error
        if not isinstance(document, dict):
            raise ProtocolError(detail=f"GoodData's answer for {response.url.path} is not a JSON object.")
        return document


def entity_client(agent: GoodDataAgent) -> EntityClient:
    """Return the agent's reader of the entities API, for this package's own modules.

    Not public: platform access beyond what a turn needs belongs in `gooddata-sdk`.
    """
    return agent._entities
