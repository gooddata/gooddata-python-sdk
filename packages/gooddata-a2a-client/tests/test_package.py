# (C) 2026 GoodData Corporation
import subprocess
import sys
from importlib import resources

import gooddata_a2a_client
import pytest
from gooddata_a2a_client.cli.main import main


def test_version_is_the_installed_distribution_version() -> None:
    assert gooddata_a2a_client.__version__ not in ("", "unknown-version")


def test_ships_py_typed() -> None:
    assert resources.files("gooddata_a2a_client").joinpath("py.typed").is_file()


def test_import_does_not_pull_in_gooddata_sdk_or_start_a_loop() -> None:
    # A fresh interpreter, so modules imported by other tests do not count.
    code = (
        "import sys, asyncio, gooddata_a2a_client\n"
        "assert 'gooddata_sdk' not in sys.modules, 'runtime path imported gooddata_sdk'\n"
        "assert 'redis' not in sys.modules, 'runtime path imported redis'\n"
        "try:\n"
        "    asyncio.get_running_loop()\n"
        "except RuntimeError:\n"
        "    pass\n"
        "else:\n"
        "    raise AssertionError('an event loop is running after import')\n"
    )
    subprocess.run([sys.executable, "-I", "-c", code], check=True)


def test_cli_version(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_info:
        main(["--version"])
    assert exit_info.value.code == 0
    assert capsys.readouterr().out.strip() == f"gd-a2a {gooddata_a2a_client.__version__}"


def test_cli_without_arguments_prints_help(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([]) == 0
    assert "usage: gd-a2a" in capsys.readouterr().out
