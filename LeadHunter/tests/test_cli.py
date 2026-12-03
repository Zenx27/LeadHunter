"""Проверки пользовательского интерфейса и точки входа."""

import os
from pathlib import Path
import subprocess
import sys

import pytest

from leadhunter import __version__
from leadhunter.cli import main


def test_no_arguments_shows_help(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([]) == 0
    output = capsys.readouterr()
    assert "--help" in output.out
    assert "--version" in output.out
    assert "Этап E" in output.out
    assert output.err == ""


@pytest.mark.parametrize("flag", ["--help", "-h"])
def test_help(flag: str, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as result:
        main([flag])
    assert result.value.code == 0
    output = capsys.readouterr()
    assert "LeadHunter" in output.out
    assert "скоринг" in output.out
    assert output.err == ""


def test_version(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as result:
        main(["--version"])
    assert result.value.code == 0
    assert capsys.readouterr().out.strip() == f"LeadHunter {__version__}"


@pytest.mark.parametrize("argument", ["--invalid", "unsupported-command"])
def test_unsupported_arguments_fail(
    argument: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as result:
        main([argument])
    assert result.value.code == 2
    output = capsys.readouterr()
    assert output.out == ""
    assert argument in output.err
    assert "usage:" in output.err


@pytest.mark.parametrize("arguments", [[], ["--help"], ["--version"], ["search"]])
def test_module_entrypoint(arguments: list[str], tmp_path: Path) -> None:
    # sitecustomize also blocks networking inside the child Python process.
    (tmp_path / "sitecustomize.py").write_text(
        "import socket\n"
        "def fail(*args, **kwargs):\n"
        "    raise AssertionError('Network disabled in CLI smoke test')\n"
        "socket.socket.connect = fail\n"
        "socket.socket.connect_ex = fail\n"
        "socket.create_connection = fail\n"
        "socket.getaddrinfo = fail\n",
        encoding="utf-8",
    )
    environment = os.environ.copy()
    environment["PYTHONPATH"] = os.pathsep.join(
        [str(tmp_path), str(Path(__file__).resolve().parents[1])]
    )
    environment["PYTHONIOENCODING"] = "utf-8"
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    before = set(tmp_path.iterdir())
    result = subprocess.run(
        [sys.executable, "-m", "leadhunter", *arguments],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=10,
        check=False,
    )
    assert result.returncode == (2 if arguments == ["search"] else 0), result.stderr
    if arguments == ["search"]:
        assert "invalid choice" in result.stderr
    else:
        assert "LeadHunter" in result.stdout
        assert result.stderr == ""
    assert set(tmp_path.iterdir()) == before
