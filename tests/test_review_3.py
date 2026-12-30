"""The third review of pull request 7, for the version 683223a.

Each negative case has a concrete Python witness, a comparison with the old policy, or a direct
registration control.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest


def cli(folder: Path, *args: str, path: Path | None = None) -> tuple[int, str]:
    env = os.environ.copy()
    if path is not None:
        env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(path), env.get("PYTHONPATH", ""))))
    result = subprocess.run(
        [sys.executable, "-B", "-m", "pyfv.cli", ".", *args],
        cwd=folder,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    output = result.stdout + result.stderr
    assert "Traceback" not in output, output
    return result.returncode, output


def register(folder: Path, code: str, model: str) -> None:
    (folder / "pyproject.toml").write_text(
        f'[tool.pyfv.cases.billing]\ncode="{code}"\nmodel="{model}"\n'
    )


def git(folder: Path, *args: str) -> None:
    cmd = ["git", "-c", "user.name=Test", "-c", "user.email=test@example.org"]
    subprocess.run([*cmd, "-c", "commit.gpgsign=false", *args], cwd=folder, check=True)


def commit(folder: Path, message: str) -> None:
    git(folder, "add", "-A")
    git(folder, "commit", "-qm", message)


def require_rejection(status: int, output: str) -> None:
    assert status == 1 and ("NOT TRANSLATABLE" in output or "refuted" in output), output


@pytest.mark.parametrize("mode", ["stable", "signed", "rebound", "cached"])
def test_lazy_alias_domain(tmp_path: Path, mode: str) -> None:
    """Checking a lazy alias by module and name alone misses the cached case."""
    register(tmp_path, "program:code", "program:model")
    (tmp_path / "defaults.py").write_text("LIMIT = -100\n")
    header = "from typing import Annotated\nfrom annotated_types import Ge\n"
    definitions = {
        "stable": "type Amount = Annotated[int, Ge(0)]",
        "signed": "type Amount = int",
        "rebound": ("type Nat = Annotated[int, Ge(0)]\ntype Signed = int\ntype Amount = Nat\n"),
        "cached": (
            "from defaults import *\n"
            "type Amount = Annotated[int, Ge(LIMIT)]\n"
            "first_read = Amount.__value__\n"
            "LIMIT = 0\n"
        ),
    }
    (tmp_path / "domain.py").write_text(header + definitions[mode] + "\n")
    change = "domain.Nat = domain.Signed\n" if mode == "rebound" else ""
    witness = {
        "stable": "assert Amount.__value__ == Annotated[int, Ge(0)]",
        "signed": "assert Amount.__value__ is int",
        "rebound": "assert Amount.__value__.__value__ is int",
        "cached": "assert Amount.__value__ == Annotated[int, Ge(-100)]",
    }
    (tmp_path / "program.py").write_text(
        header + "import domain\n" + change + "from domain import Amount\n"
        "def code(n: Amount) -> int: return n\n"
        "def model(n: Amount) -> int: return max(n, 0)\n"
        + witness[mode]
        + "\nassert code(-5) == -5 and model(-5) == 0\n"
    )
    status, output = cli(tmp_path)
    if mode == "stable":
        assert status == 0 and "PROVED" in output, output
    else:
        require_rejection(status, output)


@pytest.mark.parametrize("replace", [False, True])
def test_slot_owner(tmp_path: Path, replace: bool) -> None:
    """A slot descriptor has an owner as well as a field name."""
    register(tmp_path, "program:code", "program:model")
    source = """
from dataclasses import dataclass

@dataclass(frozen=True, slots=True)
class A:
    n: int

@dataclass(frozen=True, slots=True)
class B:
    n: int

def code(n: int) -> int: return A(n).n
def model(n: int) -> int: return n
"""
    if replace:
        source += """
A.n = B.n
assert A.n.__objclass__ is B and model(3) == 3
try:
    code(3)
except TypeError:
    pass
else:
    raise AssertionError("expected a descriptor from the wrong class")
"""
    (tmp_path / "program.py").write_text(source)
    status, output = cli(tmp_path)
    if replace:
        require_rejection(status, output)
    else:
        assert status == 0 and "PROVED" in output, output


@pytest.mark.parametrize("warm", [False, True])
def test_prove_rechecks_deferred_limits(tmp_path: Path, warm: bool) -> None:
    """The public API should reach the same decision with and without a prior proof."""
    (tmp_path / "program.py").write_text("""
from __future__ import annotations
from typing import Annotated
from annotated_types import Ge

LIMIT = 0
def code(n: Annotated[int, Ge(LIMIT)]) -> int: return n
def model(n: Annotated[int, Ge(LIMIT)]) -> int: return max(n, 0)
""")
    script = f"""
from typing import get_type_hints
from pyfv import prove
import program as p

if {warm}:
    assert prove(p.code, p.model).ok
p.LIMIT = -100
for f in (p.code, p.model):
    assert get_type_hints(f, include_extras=True)["n"].__metadata__[0].ge == -100
assert p.code(-5) == -5 and p.model(-5) == 0
report = prove(p.code, p.model)
print("proved" if report.ok else "rejected", report)
"""
    result = subprocess.run(
        [sys.executable, "-B", "-c", script],
        cwd=tmp_path,
        text=True,
        capture_output=True,
        check=True,
    )
    assert result.stdout.startswith("rejected "), result.stdout


def price(extra: int) -> str:
    return f"def charge(n: int) -> int: return n + {extra}\n"


@pytest.mark.parametrize("mode", ["file", "link", "package", "implementation"])
def test_compare_real_imports_in_both_trees(tmp_path: Path, mode: str) -> None:
    """The same import loads a different price table after a repository edit."""
    git(tmp_path, "init", "-q", "-b", "main")
    app = tmp_path / "app"
    models = app / "models"
    models.mkdir(parents=True)
    register(app, "impl:charge", "models.policy:charge")
    (models / "policy.py").write_text(
        ("import start\n" if mode == "implementation" else "")
        + "from prices import charge as price\ndef charge(n: int) -> int: return price(n)\n"
    )
    for i, sub in enumerate(("a", "b"), 1):
        (tmp_path / sub).mkdir()
        (tmp_path / sub / "prices.py").write_text(price(i))
    path = tmp_path / "shared" if mode == "link" else None

    def select(sub: str, extra: int) -> None:
        if path is not None:
            path.unlink(missing_ok=True)
            path.symlink_to(sub, target_is_directory=True)
        elif mode == "file":
            (app / "prices.py").write_text(price(extra))
        else:
            package = mode == "package"
            target = models / "__init__.py" if package else app / "start.py"
            target.write_text(
                "import sys\nfrom pathlib import Path\n"
                f"sys.path.insert(0, str(Path(__file__).resolve().parents[{2 if package else 1}]"
                f" / '{sub}'))\n"
            )
            if not package:
                (app / "impl.py").write_text(f"import start\n{price(extra)}")

    impl = app / "impl.py"
    impl.write_text(price(1))
    select("a", 1)
    commit(tmp_path, "First policy")
    # Compare the new implementation with the old policy before redirecting the import.
    impl.write_text(impl.read_text().replace("return n + 1", "return n + 2"))
    status, output = cli(app, path=path)
    assert status == 1 and "refuted" in output, output
    select("b", 2)
    commit(tmp_path, "Change the code and the policy it is checked against")
    status, output = cli(app, "--base", "HEAD^", path=path)
    assert "MODEL UNCHANGED" not in output, output
    assert status == 2 or (status == 3 and "MODEL CHANGED" in output), output


@pytest.mark.parametrize("mode", ["direct", "reexport", "wrapper", "independent"])
def test_independence_uses_defining_module(tmp_path: Path, mode: str) -> None:
    """Registering a public re-export should preserve the independence check."""
    git(tmp_path, "init", "-q", "-b", "main")
    register(tmp_path, "core:charge" if mode == "direct" else "api:charge", "policy:charge")
    (tmp_path / "api.py").write_text("from core import charge\n")
    (tmp_path / "core.py").write_text(price(1))
    policy = "from core import charge\n"
    if mode == "wrapper":
        policy = "from core import charge as price\ndef charge(n: int) -> int: return price(n)\n"
    elif mode == "independent":
        policy = price(1)
    (tmp_path / "policy.py").write_text(policy)
    commit(tmp_path, "Register the case")
    status, output = cli(tmp_path, "--base", "HEAD")
    if mode == "independent":
        assert status == 0 and "MODEL UNCHANGED" in output, output
    else:
        assert status == 2 or (status == 3 and "MODEL DEPENDS ON THE CODE" in output), output
