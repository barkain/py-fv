import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import EXAMPLES


def run(project: Path, *options: str) -> subprocess.CompletedProcess[str]:
    command = [sys.executable, "-m", "pyfv.cli", str(project), *options]
    return subprocess.run(command, capture_output=True, text=True, check=False)


def test_examples_pass() -> None:
    result = run(EXAMPLES)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.count("PROVED") == 3


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        ("else 0", "else 1", "refuted: result equals the model"),
        ("price - paid if", "round(price) - paid if", "NOT TRANSLATABLE"),
    ],
)
def test_a_wrong_edit_fails_the_build(tmp_path: Path, old: str, new: str, message: str) -> None:
    project = tmp_path / "project"
    shutil.copytree(EXAMPLES, project)
    billing = project / "shop" / "billing.py"
    billing.write_text(billing.read_text().replace(old, new))
    result = run(project)
    assert result.returncode == 1
    assert message in result.stdout


@pytest.mark.parametrize(
    ("options", "message"),
    [
        (["--only", "billng"], "No matching cases"),
        (["--only", "billng", "--base", "HEAD"], "No matching cases"),
        (["--only", "billng", "--base", "HEAD", "--accept-model-changes"], "No matching cases"),
        (["--only", "job_queue"], "Nothing was checked"),
    ],
)
def test_a_run_that_checks_nothing_fails(options: list[str], message: str) -> None:
    result = run(EXAMPLES, *options)
    assert result.returncode == 2
    assert message in result.stderr


@pytest.mark.parametrize("table", ["case", "Cases", "system"])
def test_an_unknown_table_fails(tmp_path: Path, table: str) -> None:
    settings = f'[tool.pyfv.{table}.billing]\ncode = "a:f"\nmodel = "b:f"\n'
    (tmp_path / "pyproject.toml").write_text(settings)
    result = run(tmp_path)
    assert result.returncode == 2
    assert f"Unknown names in [tool.pyfv]: {table}" in result.stderr
