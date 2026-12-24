"""Cases from the review of commit b7bb9cf in pull request 7.

They use the command line, Git, the real solvers and TLC. The review expected that py-fv proves a
program with a limit from a data file. Now py-fv rejects such a limit, as the review recommends.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest


def run_cli(project: Path, *args: str) -> tuple[int, str]:
    cmd = [sys.executable, "-B", "-m", "pyfv.cli", ".", *args]
    process = subprocess.run(cmd, cwd=project, text=True, capture_output=True, check=False)
    return process.returncode, process.stdout + process.stderr


def test_class_replay_cannot_change_the_program(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[tool.pyfv.cases.amount]\ncode="program:code"\nmodel="program:model"\n'
    )
    (tmp_path / "program.py").write_text("""
from dataclasses import dataclass

def clamp(n: int) -> int:
    return max(n, 0)

def identity(n: int) -> int:
    return n

def configure() -> type[int]:
    global normalize
    normalize = clamp
    return int

@dataclass(frozen=True)
class Amount:
    n: configure()

normalize = identity

def code(a: Amount) -> int:
    return normalize(a.n)

def model(a: Amount) -> int:
    return max(a.n, 0)

assert code(Amount(-5)) == -5
assert model(Amount(-5)) == 0
""")
    # The real program disagrees. Rejecting the dynamic annotation is also sound.
    status, text = run_cli(tmp_path)
    assert status == 1 and ("refuted" in text or "NOT TRANSLATABLE" in text), text


ROWS = """---- MODULE Rows ----
EXTENDS Integers, RowsPython
VARIABLE row
{extra}
Init == row = 0
Next == UNCHANGED row
Good == {check}
====
"""


@pytest.mark.parametrize(
    ("extra", "check", "cfg", "expected"),
    [
        pytest.param("", "Valid(row)", "", "violation", id="control-violated"),
        pytest.param("", "Valid(row+1)", "", "pass", id="control-valid"),
        pytest.param("", "Valid(row)", "CONSTANT Valid(0) = TRUE", "reject", id="override"),
        pytest.param(
            "Other == LET Spare == Valid(row) IN Spare",
            "row = 0",
            "",
            "reject",
            id="control-distinct-names",
        ),
        pytest.param(
            "Other == LET Good == Valid(row) IN Good",
            "row = 0",
            "",
            "reject",
            id="same-name-different-sany-uid",
        ),
    ],
)
def test_tlc_must_check_generated_operator(
    tmp_path: Path, extra: str, check: str, cfg: str, expected: str
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[tool.pyfv.systems.rows]\nspec="Rows.tla"\noperators={Valid="model:valid"}\n'
    )
    (tmp_path / "model.py").write_text("def valid(n: int) -> bool:\n    return n >= 1\n")
    (tmp_path / "Rows.tla").write_text(ROWS.format(extra=extra, check=check))
    (tmp_path / "Rows.cfg").write_text(f"INIT Init\nNEXT Next\nINVARIANT Good\n{cfg}\n")
    status, text = run_cli(tmp_path, "--tla")
    if expected == "pass":
        assert status == 0 and "rows: CHECKED" in text, text
    elif expected == "violation":
        assert status == 1 and "Invariant Good is violated" in text, text
    else:
        assert status == 1 and "rows: FAILED" in text, text


def git(repo: Path, *args: str) -> None:
    cmd = ["git", "-c", "user.name=Test", "-c", "user.email=test@example.org"]
    subprocess.run([*cmd, "-c", "commit.gpgsign=false", *args], cwd=repo, check=True)


@pytest.mark.parametrize(
    "mode",
    [
        "plain",
        "exists",
        "stat",
        pytest.param(
            "dir_fd",
            marks=pytest.mark.skipif(os.open not in os.supports_dir_fd, reason="needs dir_fd"),
        ),
        "postponed_directory",
        "direct_external",
        "postponed_external",
    ],
)
def test_model_bound_must_be_compared_or_rejected(tmp_path: Path, mode: str) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    outside = mode.endswith("external")
    data = (tmp_path if outside else repo) / "data"
    data.mkdir()
    limit = data / "-100"
    if mode != "exists":
        limit.write_text("-100")
    (repo / "pyproject.toml").write_text(
        '[tool.pyfv.cases.billing]\ncode="impl:charge"\nmodel="policy:charge"\n'
    )
    imports = """import os
from pathlib import Path
from typing import Annotated
from annotated_types import Ge
"""
    if mode.startswith("postponed"):
        imports = "from __future__ import annotations\n" + imports
    path = f"Path({str(limit)!r})" if outside else "Path(__file__).parent / 'data' / '-100'"
    source = imports + f"file = {path}\n"
    bound = "int(file.read_text())"
    if mode == "exists":
        bound = "0 if file.exists() else -100"
    elif mode == "stat":
        bound = "0 if file.stat().st_size == 1 else -100"
    elif mode == "dir_fd":
        source += """directory = os.open(file.parent, os.O_RDONLY)
try:
    fd = os.open(file.name, os.O_RDONLY, dir_fd=directory)
    with os.fdopen(fd) as handle:
        minimum = int(handle.read())
finally:
    os.close(directory)
"""
        bound = "minimum"
    elif mode == "postponed_directory":
        bound = "int(next(file.parent.iterdir()).name)"
    source += f"def charge(n: Annotated[int, Ge({bound})]) -> int:\n    return max(n, 0)\n"
    (repo / "policy.py").write_text(source)
    (repo / "impl.py").write_text(source)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "Allow negative inputs")

    (repo / "impl.py").write_text(source.replace("max(n, 0)", "n"))
    status, text = run_cli(repo)
    assert status == 1 and "NOT TRANSLATABLE" in text, text

    if mode == "postponed_directory":
        limit.rename(data / "0")
    else:
        limit.write_text("0")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "Change the implementation and narrow the input domain")
    status, text = run_cli(repo, "--base", "HEAD^")

    # Either detect the change or fail closed if the dependency cannot be compared.
    if outside:
        assert status == 2 and "MODEL UNCHANGED" not in text, text
    else:
        assert status == 2 or (status == 3 and "MODEL CHANGED" in text), text
