# (C) 2026 GoodData Corporation
import ast
from pathlib import Path
from typing import Any

import pytest
from gooddata_a2a_client import AgentConfig, ConfigError, PerUserJwt, StaticToken
from gooddata_a2a_client import config as config_module
from gooddata_a2a_client.config import normalize_host

from tests.conftest import KeyPair


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ("gd.example.com", "https://gd.example.com"),
        ("https://gd.example.com/", "https://gd.example.com"),
        ("http://localhost:3000//", "http://localhost:3000"),
        ("  https://cn.example.com/gd/  ", "https://cn.example.com/gd"),
    ],
)
def test_normalize_host(given: str, expected: str) -> None:
    assert normalize_host(given) == expected


@pytest.mark.parametrize("given", ["", "   ", "ftp://gd.example.com", "https://", "https://gd.example.com/?a=1"])
def test_normalize_host_rejects_invalid_hosts(given: str) -> None:
    with pytest.raises(ConfigError):
        normalize_host(given)


def test_from_env_reads_every_variable(rsa_keypair: KeyPair) -> None:
    config = AgentConfig.from_env(
        {
            "GOODDATA_HOST": "gd.example.com/",
            "GOODDATA_TOKEN": "tok",
            "GOODDATA_WORKSPACE": "ws",
            "GOODDATA_AGENT": "analyst",
            "GOODDATA_JWT_KID": "k1",
            "GOODDATA_JWT_PRIVATE_KEY": rsa_keypair.private_pem,
        }
    )
    assert config.host == "https://gd.example.com"
    assert config.token is not None and config.token.get_secret_value() == "tok"
    assert (config.workspace, config.agent, config.jwt_kid) == ("ws", "analyst", "k1")
    assert config.jwt_private_key is not None
    assert config.jwt_private_key.get_secret_value() == rsa_keypair.private_pem


def test_from_env_overrides_win() -> None:
    config = AgentConfig.from_env({"GOODDATA_HOST": "gd.example.com", "GOODDATA_WORKSPACE": "a"}, workspace="b")
    assert config.workspace == "b"


def test_from_env_reads_the_key_file(rsa_keypair: KeyPair, tmp_path: Path) -> None:
    key_file = tmp_path / "key.pem"
    key_file.write_text(rsa_keypair.private_pem)
    config = AgentConfig.from_env({"GOODDATA_HOST": "h.example.com", "GOODDATA_JWT_PRIVATE_KEY_FILE": str(key_file)})
    assert config.jwt_private_key is not None
    assert config.jwt_private_key.get_secret_value() == rsa_keypair.private_pem


def test_from_env_refuses_two_key_sources(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="not both"):
        AgentConfig.from_env(
            {
                "GOODDATA_HOST": "h.example.com",
                "GOODDATA_JWT_PRIVATE_KEY": "pem",
                "GOODDATA_JWT_PRIVATE_KEY_FILE": str(tmp_path / "key.pem"),
            }
        )


def test_from_env_requires_a_host() -> None:
    with pytest.raises(ConfigError, match="GOODDATA_HOST"):
        AgentConfig.from_env({"GOODDATA_TOKEN": "tok"})


def test_from_env_reports_an_unreadable_key_file(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="Cannot read"):
        AgentConfig.from_env({"GOODDATA_HOST": "h.example.com", "GOODDATA_JWT_PRIVATE_KEY_FILE": str(tmp_path / "x")})


def test_config_repr_hides_credentials(rsa_keypair: KeyPair) -> None:
    config = AgentConfig(host="h.example.com", token="tok-secret", jwt_kid="k", jwt_private_key=rsa_keypair.private_pem)
    assert "tok-secret" not in repr(config)
    assert "PRIVATE KEY" not in repr(config)


AAC_PROFILES = """
default_profile: dev
profiles:
  dev:
    host: https://dev.example.com
    token: $GD_DEV_TOKEN
    workspace_id: demo
  prod:
    host: https://prod.example.com
    token: literal-token
"""

LEGACY_PROFILES = """
default:
  host: https://legacy.example.com
  token: legacy-token
"""


def write(tmp_path: Path, content: str) -> Path:
    path = tmp_path / "profiles.yaml"
    path.write_text(content)
    return path


def test_create_from_profile_reads_the_default_profile_and_env_token(tmp_path: Path) -> None:
    config = AgentConfig.create_from_profile(
        profiles_path=write(tmp_path, AAC_PROFILES), environ={"GD_DEV_TOKEN": "from-env"}
    )
    assert config.host == "https://dev.example.com"
    assert config.workspace == "demo"
    assert config.token is not None and config.token.get_secret_value() == "from-env"


def test_create_from_profile_reads_a_named_profile_with_overrides(tmp_path: Path) -> None:
    config = AgentConfig.create_from_profile(
        "prod", profiles_path=write(tmp_path, AAC_PROFILES), environ={}, agent="analyst"
    )
    assert config.host == "https://prod.example.com"
    assert config.token is not None and config.token.get_secret_value() == "literal-token"
    assert config.agent == "analyst"


def test_create_from_profile_reads_the_legacy_format(tmp_path: Path) -> None:
    config = AgentConfig.create_from_profile(profiles_path=write(tmp_path, LEGACY_PROFILES), environ={})
    assert config.host == "https://legacy.example.com"


def test_create_from_profile_takes_what_a_profile_lacks_from_the_environment(tmp_path: Path) -> None:
    environ = {
        "GOODDATA_HOST": "https://elsewhere.example.com",
        "GOODDATA_TOKEN": "env-token",
        "GOODDATA_WORKSPACE": "env-workspace",
        "GOODDATA_AGENT": "env-agent",
        "GOODDATA_JWT_KID": "k1",
        "GOODDATA_JWT_PRIVATE_KEY": "pem",
    }
    config = AgentConfig.create_from_profile("prod", profiles_path=write(tmp_path, AAC_PROFILES), environ=environ)
    assert config.host == "https://prod.example.com"
    assert config.token is not None and config.token.get_secret_value() == "literal-token"
    assert (config.workspace, config.agent, config.jwt_kid) == ("env-workspace", "env-agent", "k1")
    assert config.jwt_private_key is not None
    dev = {**environ, "GD_DEV_TOKEN": "dev-token"}
    assert AgentConfig.create_from_profile(profiles_path=write(tmp_path, AAC_PROFILES), environ=dev).workspace == "demo"


@pytest.mark.parametrize(
    ("content", "name", "message"),
    [
        (AAC_PROFILES, "staging", "no profile"),
        (AAC_PROFILES, "default", "GD_DEV_TOKEN"),
        ("profiles: [", "default", "not valid YAML"),
        ("", "default", "empty"),
    ],
)
def test_create_from_profile_errors(tmp_path: Path, content: str, name: str, message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        AgentConfig.create_from_profile(name, profiles_path=write(tmp_path, content), environ={})


def test_create_from_profile_missing_file(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="Cannot read"):
        AgentConfig.create_from_profile(profiles_path=tmp_path / "missing.yaml")


def test_auth_provider_is_static_with_only_a_token() -> None:
    assert isinstance(AgentConfig(host="h.example.com", token="tok").auth_provider(), StaticToken)


def test_auth_provider_is_per_user_with_kid_and_key(rsa_keypair: KeyPair) -> None:
    config = AgentConfig(host="h.example.com", token="tok", jwt_kid="k1", jwt_private_key=rsa_keypair.private_pem)
    provider = config.auth_provider()
    assert isinstance(provider, PerUserJwt)
    assert provider.kid == "k1"


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"jwt_kid": "k1"},
        {"token": "tok", "jwt_kid": "k1"},
        {"jwt_kid": "k1", "jwt_private_key": "pem"},
    ],
)
def test_auth_provider_rejects_incomplete_credentials(fields: dict[str, Any]) -> None:
    with pytest.raises(ConfigError):
        AgentConfig(host="h.example.com", **fields).auth_provider()


def test_the_signature_type_checkers_read_lists_every_field_in_order() -> None:
    tree = ast.parse(Path(config_module.__file__).read_text(encoding="utf-8"))
    model = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "AgentConfig")
    init = next(
        f
        for block in model.body
        if isinstance(block, ast.If)
        for f in block.body
        if isinstance(f, ast.FunctionDef) and f.name == "__init__"
    )
    assert [a.arg for a in init.args.kwonlyargs] == list(AgentConfig.model_fields)
