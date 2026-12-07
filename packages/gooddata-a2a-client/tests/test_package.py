# (C) 2026 GoodData Corporation
import hashlib
import os
import re
import subprocess
import sys
from importlib import resources
from pathlib import Path

import gooddata_a2a_client
import pytest
from gooddata_a2a_client.cli.main import main
from gooddata_a2a_client.discovery import Discovery, ResolvedAgent, endpoint_url
from gooddata_a2a_client.render import NO_TEXT, to_markdown


def test_version_is_the_installed_distribution_version() -> None:
    assert gooddata_a2a_client.__version__ not in ("", "unknown-version")


def test_ships_py_typed() -> None:
    assert resources.files("gooddata_a2a_client").joinpath("py.typed").is_file()


# Modules the runtime path must never import: the admin helpers' SDK, the optional store and
# telemetry backends, and every framework an adapter extra wraps.
BLOCKED = (
    "gooddata_sdk",
    "gooddata_api_client",
    "redis",
    "opentelemetry",
    "langchain_core",
    "langgraph",
    "google.adk",
    "agents",
    "mcp",
    "mcp_types",
    "starlette",
    "sqlalchemy",
    "anthropic",
    "openai",
)


def test_the_runtime_path_works_without_the_extras_and_starts_no_loop() -> None:
    # A fresh interpreter, so modules imported by other tests do not count. A `None` entry in
    # `sys.modules` makes importing that module fail, as if the extra were not installed.
    code = (
        "import sys, asyncio\n"
        f"for extra in {BLOCKED!r}:\n"
        "    sys.modules[extra] = None\n"
        "import gooddata_a2a_client\n"
        "from gooddata_a2a_client import AgentConfig, GoodDataAgent\n"
        "from gooddata_a2a_client.cli.main import main\n"
        "from gooddata_a2a_client.diagnostics import doctor\n"
        "import gooddata_a2a_client.federation, gooddata_a2a_client.observability\n"
        "import gooddata_a2a_client.policies, gooddata_a2a_client.render, gooddata_a2a_client.surfaces\n"
        "import gooddata_a2a_client.discovery, gooddata_a2a_client.series\n"
        "import gooddata_a2a_client.adapters\n"
        "GoodDataAgent(AgentConfig(host='https://example.com', token='t', workspace='w'))\n"
        "loaded = [m for m in sys.modules if m.startswith('gooddata_a2a_client.adapters.')]\n"
        "assert loaded == ['gooddata_a2a_client.adapters._core'], loaded\n"
        "assert main(['--version']) == 0\n"
        "try:\n"
        "    asyncio.get_running_loop()\n"
        "except RuntimeError:\n"
        "    pass\n"
        "else:\n"
        "    raise AssertionError('an event loop is running after import')\n"
    )
    subprocess.run([sys.executable, "-I", "-c", code], check=True)


def test_cli_version(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--version"]) == 0
    assert capsys.readouterr().out.strip() == f"gd-a2a {gooddata_a2a_client.__version__}"


def test_cli_without_arguments_prints_help(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([]) == 0
    assert "usage: gd-a2a" in capsys.readouterr().out


def test_the_v01_import_paths_still_work() -> None:
    assert all(callable(item) for item in (Discovery, ResolvedAgent, endpoint_url, to_markdown))
    assert NO_TEXT.startswith("GoodData")


# SHA-256 of lower-cased names that must never appear in what this package publishes. Hashed so
# that the test does not itself publish them.
DENIED = frozenset(
    {
        "e2657581fe469aaafbd93d93124a1de94671af12d8b65cc6c97eb2356e2518bd",
        "07863e7a6a2154ba864a71b0818c5ed32f78999430254b2e272d461fcd0d34eb",
        "d1063c3323eff6ec1a10f52efd7b71bdb5127209273e9c85bbf6b6ab270edb67",
    }
)


def test_no_denied_name_appears_in_the_published_files() -> None:
    root = Path(__file__).parent.parent
    files = [root / "README.md", root / "pyproject.toml"]
    files += [p for folder in ("src", "examples") for p in (root / folder).rglob("*") if p.is_file()]
    found = []
    for path in files:
        if path.suffix not in {".py", ".md", ".toml", ".json", ".yaml", ".yml", ".txt", ""}:
            continue
        words = set(re.findall(r"[a-z0-9]+", path.read_text(encoding="utf-8", errors="ignore").lower()))
        if any(hashlib.sha256(word.encode()).hexdigest() in DENIED for word in words):
            found.append(str(path.relative_to(root)))
    assert not found


def test_importing_the_client_raises_no_warning_even_as_an_error() -> None:
    environ = {k: v for k, v in os.environ.items() if k != "OTEL_INSTRUMENTATION_A2A_SDK_ENABLED"}
    result = subprocess.run(
        [sys.executable, "-W", "error", "-c", "import gooddata_a2a_client"],
        capture_output=True,
        text=True,
        env=environ,
        check=False,
    )
    assert result.returncode == 0, result.stderr[-2000:]
