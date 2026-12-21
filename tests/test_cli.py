import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import EXAMPLES


def run(project: Path) -> subprocess.CompletedProcess[str]:
    command = [sys.executable, "-m", "pyfv.cli", str(project)]
    return subprocess.run(command, capture_output=True, text=True, check=False)


def test_examples_pass() -> None:
    result = run(EXAMPLES)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.count("PROVED") == 2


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
