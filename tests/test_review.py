"""Cases from an external review of pull request 7.

They use the command line, the real solvers and TLC, so they do not depend on internal names.
"""

import subprocess
import sys
from pathlib import Path

import pytest


def check(folder: Path, *args: str) -> tuple[int, str]:
    command = [sys.executable, "-B", "-m", "pyfv.cli", ".", *args]
    result = subprocess.run(command, cwd=folder, text=True, capture_output=True, check=False)
    return result.returncode, result.stdout + result.stderr


def test_overwritten_post_init_cannot_supply_an_assumption(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[tool.pyfv.cases.amount]\ncode = "amount:code"\nmodel = "amount:model"\n'
    )
    (tmp_path / "amount.py").write_text("""
from dataclasses import dataclass

@dataclass(frozen=True)
class Amount:
    n: int

    def __post_init__(self) -> None:
        assert self.n >= 0

    def __post_init__(self) -> None:
        assert self.n <= 100

def code(a: Amount) -> int:
    return a.n

def model(a: Amount) -> int:
    return max(a.n, 0)

assert code(Amount(-5)) == -5
assert model(Amount(-5)) == 0
""")
    status, output = check(tmp_path)
    assert status == 1 and ("NOT TRANSLATABLE" in output or "refuted" in output), output


SPEC = r"""---- MODULE Rows ----
EXTENDS Integers, RowsPython
CONSTANT Text
VARIABLE row
Init == row \in {r \in [n: 0..3] : Valid(r)}
Next == UNCHANGED row
NotTwo == row.n # 2
Known == row.n < 9
OnlyOne(value) == value.n = 1
====
"""

PLAIN = 'CONSTANT Text = "a"\nINVARIANT NotTwo'
UNUSED = SPEC.replace("Valid(r)", "r.n = 1")
DEAD = UNUSED.replace("Next ==", "Unused == Valid(row)\nNext ==")


@pytest.mark.parametrize(
    ("spec", "settings", "expected"),
    [
        pytest.param(SPEC, PLAIN, "violated", id="control-real-violation"),
        pytest.param(SPEC, PLAIN.replace("NotTwo", "Known"), "pass", id="control-real-pass"),
        pytest.param(SPEC, r'CONSTANT Text = "INVARIANT NotTwo \\*"', "reject", id="quoted-check"),
        pytest.param(
            SPEC,
            r'CONSTANTS Text = "a\\*" Valid <- OnlyOne' + "\nINVARIANT NotTwo",
            "reject",
            id="hidden-override",
        ),
        pytest.param(UNUSED, PLAIN, "reject", id="unused-import"),
        pytest.param(DEAD, PLAIN, "reject", id="unreachable-reference"),
    ],
)
def test_tlc_checks_the_selected_model(
    tmp_path: Path, spec: str, settings: str, expected: str
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[tool.pyfv.systems.rows]\nspec = "Rows.tla"\noperators = { Valid = "domain:Row" }\n'
    )
    (tmp_path / "domain.py").write_text("""
from dataclasses import dataclass

@dataclass(frozen=True)
class Row:
    n: int

    def __post_init__(self) -> None:
        assert self.n >= 1
""")
    (tmp_path / "Rows.tla").write_text(spec)
    (tmp_path / "Rows.cfg").write_text(f"INIT Init\nNEXT Next\n{settings}\n")
    status, output = check(tmp_path, "--tla")
    if expected == "pass":
        assert status == 0 and "CHECKED (all 3 states)" in output, output
    elif expected == "violated":
        assert status == 1 and "Invariant NotTwo is violated" in output, output
    else:
        assert status == 1 and "rows: FAILED" in output, output


def git(folder: Path, *args: str) -> None:
    cmd = ["git", "-c", "user.name=Test", "-c", "user.email=test@example.org"]
    subprocess.run([*cmd, "-c", "commit.gpgsign=false", *args], cwd=folder, check=True)


@pytest.mark.parametrize("reader", ["plain", "os.open", "class_alias", "external"])
def test_hidden_change_in_input_domain(tmp_path: Path, reader: str) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    limits = (tmp_path if reader == "external" else repo) / "limits.json"
    limits.write_text("-100")
    path = (
        f"Path({str(limits)!r})"
        if reader == "external"
        else 'Path(__file__).with_name("limits.json")'
    )
    shared = """import os
from pathlib import Path
from typing import Annotated
from annotated_types import Ge
"""
    if reader == "class_alias":
        shared += f"class Types:\n    type Amount = Annotated[int, Ge(int({path}.read_text()))]\n"
    elif reader == "os.open":
        shared += f"""fd = os.open({path}, os.O_RDONLY)
with os.fdopen(fd) as f:
    minimum = int(f.read())
type Amount = Annotated[int, Ge(minimum)]
"""
    else:
        shared += f"type Amount = Annotated[int, Ge(int({path}.read_text()))]\n"
    (repo / "shared.py").write_text(shared)
    (repo / "pyproject.toml").write_text(
        '[tool.pyfv.cases.billing]\ncode = "impl:charge"\nmodel = "policy:charge"\n'
    )
    hint = "Types.Amount" if reader == "class_alias" else "Amount"
    signature = f"import shared\n\ndef charge(n: shared.{hint}) -> int:\n"
    policy = signature + "    return max(n, 0)\n"
    (repo / "policy.py").write_text(policy)
    (repo / "impl.py").write_text(policy)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "Baseline with a negative lower bound")
    (repo / "impl.py").write_text(signature + "    return n\n")
    status, output = check(repo)
    assert status == 1 and "refuted" in output, output

    limits.write_text("0")
    status, output = check(repo, "--base", "HEAD")
    if reader == "external":
        assert status == 2 and "limits.json" in output, output
    else:
        assert status == 3 and "MODEL CHANGED" in output and "limits.json" in output, output
