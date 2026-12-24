"""The fourth review of pull request 7, for the version 0014dd7.

Each program shows its behavior in Python before py-fv checks it.
"""

import subprocess
import sys
from pathlib import Path

import pytest


def cli(project: Path, *args: str) -> tuple[int, str]:
    result = subprocess.run(
        [sys.executable, "-B", "-m", "pyfv.cli", ".", *args],
        cwd=project,
        capture_output=True,
        text=True,
        check=False,
    )
    output = result.stdout + result.stderr
    assert "Traceback" not in output, output
    return result.returncode, output


def register(folder: Path, code: str, model: str, extra: str = "") -> None:
    (folder / "pyproject.toml").write_text(
        f'[tool.pyfv.cases.bill]\ncode="{code}"\nmodel="{model}"\n{extra}'
    )


def reject(status: int, output: str) -> None:
    assert status in (1, 2) and "PROVED" not in output, output


DOMAIN = """from __future__ import annotations
type Amount = int

def normalize(n: int) -> int:
    return max(n, 0)

def identity(n: int) -> int:
    return n

def code(n: Amount) -> int:
    return normalize(n)
"""

POLICY = """from __future__ import annotations
import domain
from domain import normalize as original

def configure() -> type[int]:
    print("LAZY INITIALIZER RAN")
    domain.normalize = original
    return int

type Amount = configure()
{change}
def model(n: domain.Amount) -> int:
    return max(n, 0)
"""


@pytest.mark.parametrize("mode", ["clean", "changed", "rebound", "exit"])
def test_do_not_run_a_replacement_alias(tmp_path: Path, mode: str) -> None:
    """The text of domain.Amount says int. Its live replacement can do something else."""
    register(tmp_path, "domain:code", "policy:model")
    (tmp_path / "domain.py").write_text(DOMAIN)
    change = "" if mode == "clean" else "domain.normalize = domain.identity\n"
    if mode in ("rebound", "exit"):
        change += "domain.Amount = Amount\n"
    policy = POLICY.format(change=change)
    if mode == "exit":
        policy = policy.replace("    return int", "    raise SystemExit(0)")
    (tmp_path / "policy.py").write_text(policy)
    # Establish real behavior in a fresh interpreter before invoking py-fv.
    alone = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            "import domain, policy; print(domain.code(-5), policy.model(-5))",
        ],
        cwd=tmp_path,
        text=True,
        capture_output=True,
        check=True,
    )
    assert alone.stdout.strip() == ("0 0" if mode == "clean" else "-5 0")
    status, output = cli(tmp_path)
    if mode == "clean":
        assert status == 0 and "PROVED" in output, output
    else:
        reject(status, output)
    assert "LAZY INITIALIZER RAN" not in output, output


@pytest.mark.parametrize("mode", ["plain", "positional", "keyword"])
def test_signature_includes_live_defaults(tmp_path: Path, mode: str) -> None:
    register(tmp_path, "program:code", "program:model")
    args = "*, n: int" if mode == "keyword" else "n: int"
    source = f"def code({args}) -> int: return n\ndef model({args}) -> int: return n\n"
    if mode == "positional":
        source += "code.__defaults__ = (1,)\nmodel.__defaults__ = (2,)\n"
    if mode == "keyword":
        source += "code.__kwdefaults__ = {'n': 1}\nmodel.__kwdefaults__ = {'n': 2}\n"
    if mode != "plain":
        source += "assert code() == 1 and model() == 2\n"
    (tmp_path / "program.py").write_text(source)
    status, output = cli(tmp_path)
    if mode == "plain":
        assert status == 0 and "PROVED" in output, output
    else:
        reject(status, output)


@pytest.mark.parametrize(
    ("row", "valid"),
    [
        ("[n |-> 0, flag |-> TRUE]", True),
        ("[n |-> TRUE, flag |-> 1]", False),
        ("[n |-> 0]", False),
        ("42", False),
    ],
)
def test_dataclass_validity_operator(tmp_path: Path, row: str, valid: bool) -> None:
    """A validity invariant must detect a bad state even with no numeric bounds."""
    (tmp_path / "pyproject.toml").write_text(
        '[tool.pyfv.systems.rows]\nspec="Rows.tla"\noperators={Valid="domain:Row"}\n'
    )
    (tmp_path / "domain.py").write_text("""
from dataclasses import dataclass

@dataclass(frozen=True)
class Row:
    n: int
    flag: bool
""")
    (tmp_path / "Rows.tla").write_text(f"""---- MODULE Rows ----
EXTENDS Integers, RowsPython
VARIABLE row
Init == row = {row}
Next == UNCHANGED row
Good == Valid(row)
====
""")
    (tmp_path / "Rows.cfg").write_text("INIT Init\nNEXT Next\nINVARIANT Good\n")
    status, output = cli(tmp_path, "--tla")
    if valid:
        assert status == 0 and "rows: CHECKED" in output, output
    else:
        assert status == 1 and "rows: FAILED" in output, output


@pytest.mark.parametrize("via", ["valid", "wrapper"])
def test_rule_argument_has_to_meet_its_type(tmp_path: Path, via: str) -> None:
    """Calling the same rule via a wrapper should preserve the type obligation."""
    register(tmp_path, "impl:charge", "policy:charge", f'rules="policy:{via}"\n')
    (tmp_path / "impl.py").write_text("def charge(n: int) -> int: return min(n, 100)\n")
    (tmp_path / "policy.py").write_text("""
from typing import Annotated
from annotated_types import Ge

def charge(n: int) -> int:
    return n if n < 100 else 100

def valid(result: Annotated[int, Ge(0)]) -> bool:
    return result <= 100

def wrapper(result: int) -> bool:
    return valid(result)

assert charge(-5) == -5
""")
    status, output = cli(tmp_path)
    assert status == 1 and ("refuted" in output or "NOT TRANSLATABLE" in output), output


@pytest.mark.parametrize("entry", ['"policy:positive"', '""', "false", "0", "[]", "1"])
def test_invalid_rules_setting_is_not_omission(tmp_path: Path, entry: str) -> None:
    register(tmp_path, "impl:charge", "policy:charge", f"rules={entry}\n")
    function = "def charge(n: int) -> int: return n + 1\n"
    (tmp_path / "impl.py").write_text(function)
    (tmp_path / "policy.py").write_text(
        function + "def positive(result: int) -> bool: return result > 0\n"
    )
    status, output = cli(tmp_path)
    if entry == '"policy:positive"':
        assert status == 1 and "refuted" in output, output
    else:
        assert status == 2 and "PROVED" not in output, output


def git(root: Path, *args: str) -> None:
    command = ["git", "-c", "user.name=Test", "-c", "user.email=test@example.org"]
    subprocess.run([*command, "-c", "commit.gpgsign=false", *args], cwd=root, check=True)


def commit(root: Path, message: str) -> None:
    git(root, "add", "-A")
    git(root, "commit", "-qm", message)


@pytest.mark.parametrize("existing", [False, True])
def test_changed_model_moves_into_another_project(tmp_path: Path, existing: bool) -> None:
    """Moving a project should still require review when the destination has cases."""
    git(tmp_path, "init", "-q", "-b", "main")
    old, app = tmp_path / "billing", tmp_path / "app"
    old.mkdir()
    app.mkdir()
    original = "def charge(n: int) -> int: return n + 1\n"
    changed = "def charge(n: int) -> int: return n + 2\n"
    register(old, "impl:charge", "policy:charge")
    for name in ("impl.py", "policy.py"):
        (old / name).write_text(original)
    other = ""
    if existing:
        other = '[tool.pyfv.cases.orders]\ncode="orders:charge"\nmodel="review:charge"\n'
        (app / "pyproject.toml").write_text(other)
        (app / "orders.py").write_text(original)
        (app / "review.py").write_text(original)
    commit(tmp_path, "Original billing policy")
    for name in ("impl.py", "policy.py"):
        (old / name).rename(app / name)
    (old / "pyproject.toml").unlink()
    old.rmdir()
    register(app, "impl:charge", "policy:charge", other)
    (app / "impl.py").write_text(changed)
    status, output = cli(app)
    assert status == 1 and "refuted" in output, output
    (app / "policy.py").write_text(changed)
    commit(tmp_path, "Move billing and change both the code and its policy")
    status, output = cli(app, "--base", "HEAD^")
    assert status == 3 and ("PROJECT REMOVED" in output or "MODEL CHANGED" in output), output
