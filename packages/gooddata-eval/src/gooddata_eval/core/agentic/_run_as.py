# (C) 2026 GoodData Corporation. All rights reserved.
"""Chat as another user of the organization: an item's ``run_as`` user id."""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Generator
from contextlib import contextmanager
from typing import Any

from gooddata_api_client import exceptions
from gooddata_sdk import GoodDataSdk

logger = logging.getLogger(__name__)

# The token's id names the harness and, after it, its mint time in epoch seconds (the API returns no time for a
# token), so a token a killed run leaves behind can be told apart, aged and deleted.
_TOKEN_ID_PREFIX = "gd-eval-run-as-"
# A new token can be refused (401) for a moment until the gateway knows it; it is asked again until accepted
# on consecutive reads, as one read may hit a replica that already knows it.
_GRANT_ATTEMPTS = 10
_GRANT_CONSECUTIVE = 2
_GRANT_WAIT_S = 1.0


def validate_run_as(value: Any) -> None:
    """Reject a ``run_as`` that names no user: a blank or padded id matches no user, so every run would error.

    Raises:
        ValueError: ``value`` is not a non-empty user id without surrounding spaces.
    """
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(f"run_as must be the id of an organization user, without surrounding spaces, got {value!r}")


@contextmanager
def run_as_token(host: str, admin_token: str, user_id: str | None) -> Generator[str]:
    """The token the chat sends: ``admin_token`` itself, or a new API token of ``user_id`` minted with it.

    The minted token lives only as long as the block and is deleted on the way out, so the user's
    tokens are left as they were; a mint that fails after the server stored the token deletes it too,
    and names it when that fails. The token is used only once the platform accepts it. Only the chat,
    the reads of its conversation and the editor's takeaway requests use it: the harness's own lookups
    (the workspace's active model, seed checks, the open document's values) need the admin and stay on
    ``admin_token``.

    Raises:
        RuntimeError: the token could not be minted (no such user, a token that is not an
            organization admin's) or was not accepted in time: a harness precondition, not a result of
            the agent.
    """
    if user_id is None:
        yield admin_token
        return
    users = GoodDataSdk.create(host, admin_token).catalog_user
    token_id = f"{_TOKEN_ID_PREFIX}{int(time.time())}-{uuid.uuid4().hex[:12]}"
    try:
        bearer = users.create_user_api_token(user_id, token_id).bearer_token
    except Exception as exc:
        # A timeout or a 5xx may come after the server stored the token: it is deleted, or named.
        _delete(users, user_id, token_id, may_be_missing=True)
        raise RuntimeError(
            f"run_as {user_id!r}: minting API token {token_id!r} failed: {type(exc).__name__}: {exc}"
        ) from exc
    try:
        if not bearer:
            raise RuntimeError(f"run_as {user_id!r}: the minted API token {token_id!r} carries no bearer token")
        _wait_until_accepted(host, user_id, token_id, bearer)
        yield bearer
    finally:
        _delete(users, user_id, token_id)


def _delete(users: Any, user_id: str, token_id: str, *, may_be_missing: bool = False) -> None:
    try:
        users.delete_user_api_token(user_id, token_id)
    except Exception as exc:
        if may_be_missing and isinstance(exc, exceptions.NotFoundException):
            # The failed mint never stored it: nothing is left behind.
            logger.debug("run_as %r: API token %r was not stored", user_id, token_id)
            return
        # The run's own result stands; the leftover token is named so it can be deleted by hand.
        logger.warning("run_as %r: deleting API token %r failed: %s: %s", user_id, token_id, type(exc).__name__, exc)


def _wait_until_accepted(host: str, user_id: str, token_id: str, bearer: str) -> None:
    """Return once the platform accepts the new token on consecutive reads; a 403 also proves it authenticates.

    A 401 and an unavailable platform (the probe returns False) are asked again; any other failure of the
    probe ends it.

    Raises:
        RuntimeError: the token was not accepted ``_GRANT_CONSECUTIVE`` times in a row within
            ``_GRANT_ATTEMPTS`` reads, or the probe failed for another reason.
    """
    support = GoodDataSdk.create(host, bearer).support
    accepted, last = 0, "no read"
    for attempt in range(_GRANT_ATTEMPTS):
        try:
            ok = support.is_available
            last = "accepted" if ok else "the platform was unavailable"
        except exceptions.ForbiddenException:
            ok, last = True, "403: authenticated, not permitted"
        except exceptions.UnauthorizedException:
            ok, last = False, "401"
        except Exception as exc:
            raise RuntimeError(
                f"run_as {user_id!r}: probing API token {token_id!r} failed: {type(exc).__name__}: {exc}"
            ) from exc
        accepted = accepted + 1 if ok else 0
        if accepted >= _GRANT_CONSECUTIVE:
            return
        if attempt + 1 < _GRANT_ATTEMPTS:
            time.sleep(_GRANT_WAIT_S)
    raise RuntimeError(
        f"run_as {user_id!r}: API token {token_id!r} was not accepted {_GRANT_CONSECUTIVE} times in a row within "
        f"{_GRANT_ATTEMPTS} reads after it was minted (last: {last})"
    )
