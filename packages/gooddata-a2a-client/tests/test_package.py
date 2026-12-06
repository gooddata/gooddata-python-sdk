# (C) 2026 GoodData Corporation
import subprocess
import sys
from importlib import resources

import gooddata_a2a_client
import pytest
from gooddata_a2a_client.cli.main import main
from gooddata_a2a_client.discovery import Discovery, ResolvedAgent, endpoint_url
from gooddata_a2a_client.render import NO_TEXT, to_markdown


def test_version_is_the_installed_distribution_version() -> None:
    assert gooddata_a2a_client.__version__ not in ("", "unknown-version")


def test_ships_py_typed() -> None:
    assert resources.files("gooddata_a2a_client").joinpath("py.typed").is_file()


def test_the_runtime_path_works_without_the_extras_and_starts_no_loop() -> None:
    # A fresh interpreter, so modules imported by other tests do not count. A `None` entry in
    # `sys.modules` makes importing that module fail, as if the extra were not installed.
    code = (
        "import sys, asyncio\n"
        "for extra in ('gooddata_sdk', 'gooddata_api_client', 'redis'):\n"
        "    sys.modules[extra] = None\n"
        "import gooddata_a2a_client\n"
        "from gooddata_a2a_client import AgentConfig, GoodDataAgent\n"
        "from gooddata_a2a_client.cli.main import main\n"
        "from gooddata_a2a_client.diagnostics import doctor\n"
        "GoodDataAgent(AgentConfig(host='https://example.com', token='t', workspace='w'))\n"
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
    assert NO_TEXT
