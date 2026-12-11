# (C) 2026 GoodData Corporation
import asyncio
import logging
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from gooddata_a2a_client import (
    AuthRejected,
    ConfigError,
    Credential,
    EmailUserResolver,
    IdentityContext,
    IdentityMissing,
    MappingUserResolver,
    PerUserJwt,
    ProtocolError,
    StaticToken,
    TransientError,
    UserNotFound,
)
from gooddata_a2a_client._redact import get_logger

from tests.conftest import KeyPair

pytestmark = pytest.mark.anyio

HOST = "https://gd.example.com"
LOOKUP_TOKEN = "lookup-token-0123456789"


class Clock:
    """A settable clock for token expiry tests."""

    def __init__(self, now: float = 1_800_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def context(handler: Callable[[httpx.Request], httpx.Response] | None = None) -> IdentityContext:
    transport = httpx.MockTransport(handler or (lambda request: httpx.Response(500)))
    return IdentityContext(http=httpx.AsyncClient(transport=transport), host=HOST)


def decode(token: Credential, keys: KeyPair) -> tuple[dict[str, Any], dict[str, Any]]:
    raw = token.token.get_secret_value()
    # Signature checked; time claims not, because the test clock is not the real one.
    claims = jwt.decode(raw, keys.public_key, algorithms=["RS256"], options={"verify_exp": False, "verify_iat": False})
    return jwt.get_unverified_header(raw), claims


# --- StaticToken -------------------------------------------------------------------------------


async def test_static_token_sends_the_exact_bearer_for_every_user() -> None:
    provider = StaticToken("abc123")
    first = await provider.credential_for(None, context())
    second = await provider.credential_for("jane@acme.com", context())
    assert first.authorization() == "Bearer abc123"
    assert second == first
    assert first.user_id is None


async def test_static_token_warns_once_that_it_ignores_the_user(caplog: pytest.LogCaptureFixture) -> None:
    provider = StaticToken("abc123")
    with caplog.at_level(logging.WARNING):
        await provider.credential_for("jane@acme.com", context())
        await provider.credential_for("joe@acme.com", context())
    assert len([r for r in caplog.records if "StaticToken ignores the end user" in r.getMessage()]) == 1


def test_static_token_hides_the_token() -> None:
    provider = StaticToken("abc123")
    assert "abc123" not in repr(provider)
    assert "abc123" not in provider.describe()


def test_static_token_rejects_an_empty_token() -> None:
    with pytest.raises(ConfigError):
        StaticToken("  ")


# --- PerUserJwt --------------------------------------------------------------------------------


def jwt_provider(keys: KeyPair, clock: Clock | None = None, **kwargs: Any) -> PerUserJwt:
    users = kwargs.pop("users", MappingUserResolver({"jane@acme.com": "jane", "joe@acme.com": "joe"}))
    return PerUserJwt(kid="portal-1", users=users, private_key=keys.private_pem, clock=clock or Clock(), **kwargs)


async def test_each_user_gets_their_own_signed_token(rsa_keypair: KeyPair) -> None:
    provider = jwt_provider(rsa_keypair)
    jane = await provider.credential_for("jane@acme.com", context())
    joe = await provider.credential_for("joe@acme.com", context())

    jane_header, jane_claims = decode(jane, rsa_keypair)
    joe_header, joe_claims = decode(joe, rsa_keypair)
    assert (jane.user_id, joe.user_id) == ("jane", "joe")
    assert (jane_claims["sub"], joe_claims["sub"]) == ("jane", "joe")
    assert jane_header["kid"] == joe_header["kid"] == "portal-1"
    assert jane_header["alg"] == "RS256"
    assert jane_claims["exp"] - jane_claims["iat"] == 900
    assert jane_claims["jti"] != joe_claims["jti"]


async def test_cached_token_is_reused_until_five_minutes_before_expiry(rsa_keypair: KeyPair) -> None:
    clock = Clock()
    provider = jwt_provider(rsa_keypair, clock)
    first = await provider.credential_for("jane@acme.com", context())

    clock.now += 900 - 301
    assert await provider.credential_for("jane@acme.com", context()) == first

    clock.now += 2
    renewed = await provider.credential_for("jane@acme.com", context())
    assert renewed.token.get_secret_value() != first.token.get_secret_value()
    assert decode(renewed, rsa_keypair)[1]["iat"] == int(clock.now)


async def test_concurrent_first_calls_for_one_user_sign_once() -> None:
    calls: list[Mapping[str, Any]] = []

    async def signer(claims: Mapping[str, Any], headers: Mapping[str, Any]) -> str:
        calls.append(claims)
        await asyncio.sleep(0.01)
        return f"signed-{len(calls)}"

    provider = PerUserJwt(kid="kms-1", users=MappingUserResolver({"jane": "jane"}), signer=signer, clock=Clock())
    results = await asyncio.gather(*(provider.credential_for("jane", context()) for _ in range(10)))
    assert len(calls) == 1
    assert {r.token.get_secret_value() for r in results} == {"signed-1"}


async def test_signer_callback_receives_claims_and_header() -> None:
    seen: dict[str, Mapping[str, Any]] = {}

    def signer(claims: Mapping[str, Any], headers: Mapping[str, Any]) -> str:
        seen["claims"], seen["headers"] = claims, headers
        return "from-kms"

    provider = PerUserJwt(kid="kms-1", users=MappingUserResolver({"t42": "tech_t42"}), signer=signer, clock=Clock())
    credential = await provider.credential_for("t42", context())
    assert credential.token.get_secret_value() == "from-kms"
    assert seen["claims"]["sub"] == "tech_t42"
    assert seen["headers"] == {"kid": "kms-1", "alg": "RS256", "typ": "JWT"}


async def test_private_key_file_is_read(rsa_keypair: KeyPair, tmp_path: Path) -> None:
    key_file = tmp_path / "key.pem"
    key_file.write_text(rsa_keypair.private_pem)
    provider = PerUserJwt(kid="k", users=MappingUserResolver({"a": "a"}), private_key_file=key_file)
    _, claims = decode(await provider.credential_for("a", context()), rsa_keypair)
    assert claims["sub"] == "a"


@pytest.mark.parametrize("user", [None, "", "   "])
async def test_missing_end_user_raises_identity_missing(rsa_keypair: KeyPair, user: str | None) -> None:
    with pytest.raises(IdentityMissing):
        await jwt_provider(rsa_keypair).credential_for(user, context())


async def test_unknown_user_raises_user_not_found(rsa_keypair: KeyPair) -> None:
    with pytest.raises(UserNotFound):
        await jwt_provider(rsa_keypair).credential_for("stranger@acme.com", context())


def test_key_source_must_be_exactly_one(rsa_keypair: KeyPair) -> None:
    users = MappingUserResolver({})
    with pytest.raises(ConfigError):
        PerUserJwt(kid="k", users=users)
    with pytest.raises(ConfigError):
        PerUserJwt(kid="k", users=users, private_key=rsa_keypair.private_pem, signer=lambda c, h: "x")


def test_invalid_keys_are_rejected_without_echoing_them() -> None:
    users = MappingUserResolver({})
    with pytest.raises(ConfigError) as bad_pem:
        PerUserJwt(kid="k", users=users, private_key="not a key")
    assert "not a key" not in str(bad_pem.value)

    ec_pem = (
        ec.generate_private_key(ec.SECP256R1())
        .private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        .decode()
    )
    with pytest.raises(ConfigError, match="RSA"):
        PerUserJwt(kid="k", users=users, private_key=ec_pem)


def test_renew_margin_must_be_shorter_than_lifetime(rsa_keypair: KeyPair) -> None:
    with pytest.raises(ConfigError):
        jwt_provider(rsa_keypair, lifetime_s=300, renew_margin_s=300)


def test_repr_and_describe_hide_key_material(rsa_keypair: KeyPair) -> None:
    provider = jwt_provider(rsa_keypair)
    assert provider.describe() == "per-user JWT (kid=portal-1)"
    assert "PRIVATE KEY" not in repr(provider)


# --- MappingUserResolver -----------------------------------------------------------------------


async def test_mapping_resolver_accepts_a_dict_a_function_and_a_coroutine() -> None:
    async def lookup(user: str) -> str | None:
        return {"t42": "tech_t42"}.get(user)

    for mapping in ({"t42": "tech_t42"}, lambda user: {"t42": "tech_t42"}.get(user), lookup):
        resolver = MappingUserResolver(mapping)
        assert await resolver.resolve("t42", context()) == "tech_t42"
        with pytest.raises(UserNotFound):
            await resolver.resolve("t43", context())


# --- EmailUserResolver -------------------------------------------------------------------------


class UsersApi:
    """Stand-in for GET /api/v1/entities/users that records each request."""

    def __init__(self, users: Mapping[str, str], status: int = 200) -> None:
        self.users = users
        self.status = status
        self.requests: list[httpx.Request] = []
        self.extra: list[dict[str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.status != 200:
            return httpx.Response(self.status, text="nope")
        email = request.url.params["filter"].removeprefix("email=='").removesuffix("'").replace("\\'", "'")
        found = [{"id": i, "type": "user", "attributes": {"email": e}} for e, i in self.users.items() if e == email]
        return httpx.Response(200, json={"data": found + self.extra})

    @property
    def filters(self) -> list[str]:
        return [r.url.params["filter"] for r in self.requests]


async def test_email_lookup_tries_as_given_then_lowercase_with_the_lookup_token() -> None:
    api = UsersApi({"jane.doe@acme.com": "jane"})
    resolver = EmailUserResolver(LOOKUP_TOKEN)
    assert await resolver.resolve(" Jane.Doe@Acme.com ", context(api)) == "jane"
    assert api.filters == ["email=='Jane.Doe@Acme.com'", "email=='jane.doe@acme.com'"]
    assert {r.headers["Authorization"] for r in api.requests} == {f"Bearer {LOOKUP_TOKEN}"}
    assert api.requests[0].url.path == "/api/v1/entities/users"


async def test_found_users_are_cached_and_misses_are_not() -> None:
    api = UsersApi({"jane@acme.com": "jane"})
    clock = Clock(0.0)
    resolver = EmailUserResolver(LOOKUP_TOKEN, ttl_s=60, clock=clock)
    ctx = context(api)

    await resolver.resolve("jane@acme.com", ctx)
    await resolver.resolve("JANE@acme.com", ctx)
    assert len(api.requests) == 1

    clock.now = 61
    await resolver.resolve("jane@acme.com", ctx)
    assert len(api.requests) == 2

    for _ in range(2):
        with pytest.raises(UserNotFound):
            await resolver.resolve("new@acme.com", ctx)
    assert len(api.requests) == 4

    api.users = {**api.users, "new@acme.com": "new"}
    assert await resolver.resolve("new@acme.com", ctx) == "new"


async def test_unknown_email_raises_user_not_found_without_the_address() -> None:
    with pytest.raises(UserNotFound) as error:
        await EmailUserResolver(LOOKUP_TOKEN).resolve("ghost@acme.com", context(UsersApi({})))
    assert "ghost" not in str(error.value)
    assert error.value.user_message


async def test_a_user_id_is_refused_before_any_lookup() -> None:
    api = UsersApi({"jane@acme.com": "jane"})
    with pytest.raises(UserNotFound) as error:
        await EmailUserResolver(LOOKUP_TOKEN).resolve("jane", context(api))
    assert "not an email address" in (error.value.detail or "")
    assert api.requests == []


async def test_email_with_a_quote_is_escaped_in_the_filter() -> None:
    api = UsersApi({"o'brien@acme.com": "obrien"})
    assert await EmailUserResolver(LOOKUP_TOKEN).resolve("o'brien@acme.com", context(api)) == "obrien"
    assert api.filters == ["email=='o\\'brien@acme.com'"]


async def test_only_one_exact_email_match_signs_anyone_in() -> None:
    # A broader match, such as a wildcard, never picks someone else.
    api = UsersApi({})
    api.extra = [{"id": "other", "type": "user", "attributes": {"email": "other@acme.com"}}]
    with pytest.raises(UserNotFound):
        await EmailUserResolver(LOOKUP_TOKEN).resolve("*@acme.com", context(api))
    # Two users with the same address: refused rather than guessed.
    twins = UsersApi({"jane@acme.com": "jane"})
    twins.extra = [{"id": "jane-2", "type": "user", "attributes": {"email": "Jane@Acme.com"}}]
    with pytest.raises(UserNotFound) as error:
        await EmailUserResolver(LOOKUP_TOKEN).resolve("jane@acme.com", context(twins))
    assert "More than one" in (error.value.detail or "")


async def test_a_lookup_answer_that_is_not_json_is_a_protocol_error() -> None:
    def html(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>login</html>")

    with pytest.raises(ProtocolError):
        await EmailUserResolver(LOOKUP_TOKEN).resolve("jane@acme.com", context(html))


@pytest.mark.parametrize(("status", "error"), [(401, AuthRejected), (403, AuthRejected), (503, TransientError)])
async def test_lookup_http_errors_map_to_typed_errors(status: int, error: type[Exception]) -> None:
    with pytest.raises(error) as raised:
        await EmailUserResolver(LOOKUP_TOKEN).resolve("jane@acme.com", context(UsersApi({}, status=status)))
    assert LOOKUP_TOKEN not in str(raised.value)


async def test_lookup_connection_error_is_transient() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    with pytest.raises(TransientError):
        await EmailUserResolver(LOOKUP_TOKEN).resolve("jane@acme.com", context(refuse))


def test_email_resolver_hides_the_lookup_token() -> None:
    assert LOOKUP_TOKEN not in repr(EmailUserResolver(LOOKUP_TOKEN))


# --- Nothing secret reaches the logs -----------------------------------------------------------


@pytest.fixture
def debug_logs(caplog: pytest.LogCaptureFixture) -> Iterator[pytest.LogCaptureFixture]:
    with caplog.at_level(logging.DEBUG):
        yield caplog


async def test_no_token_or_key_in_logs(rsa_keypair: KeyPair, debug_logs: pytest.LogCaptureFixture) -> None:
    provider = PerUserJwt(kid="k", users=EmailUserResolver(LOOKUP_TOKEN), private_key=rsa_keypair.private_pem)
    credential = await provider.credential_for("jane@acme.com", context(UsersApi({"jane@acme.com": "jane"})))
    token = credential.token.get_secret_value()
    get_logger("gooddata_a2a_client.test").info("sending %s", credential.authorization())

    text = debug_logs.text
    assert token not in text
    assert LOOKUP_TOKEN not in text
    assert "PRIVATE KEY" not in text
    assert "sending Bearer [REDACTED]" in text
