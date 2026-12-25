"""Regression tests for barkain/py-fv PR 7, commit e7c3b47.

Run with uv run pytest -q test_pr7_e7c3b47.py from the repository.
Each test uses temporary projects and fresh interpreters. The Git test uses two local commits.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

CASE = '[tool.pyfv.cases.bill]\ncode="impl:charge"\nmodel="policy:charge"\n'
IDENTITY = "def charge(n: int) -> int: return n\n"
CLAMP = "def charge(n: int) -> int: return max(n, 0)\n"


def write(folder: Path, files: dict[str, str]) -> None:
    for name, content in files.items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)


def python(folder: Path, *args: str, extra: Path | None = None) -> tuple[int, str]:
    env = os.environ.copy()
    if extra is not None:
        env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(extra), env.get("PYTHONPATH"))))
    result = subprocess.run(
        [sys.executable, "-B", *args],
        cwd=folder,
        env=env,
        text=True,
        capture_output=True,
        timeout=60,
        check=False,
    )
    text = result.stdout + result.stderr
    assert "Traceback" not in text, text
    return result.returncode, text


def cli(folder: Path, *options: str, extra: Path | None = None) -> tuple[int, str]:
    return python(folder, "-m", "pyfv.cli", ".", *options, extra=extra)


def git(folder: Path, *args: str) -> None:
    command = ["git", "-c", "user.name=Test", "-c", "user.email=test@example.org"]
    subprocess.run([*command, "-c", "commit.gpgsign=false", *args], cwd=folder, check=True)


def commit(folder: Path, message: str) -> None:
    git(folder, "add", "-A")
    git(folder, "commit", "-qm", message)


# No mutation of functions or annotations. Both modules use the same spelling for a local type.
IMPORTS = """from typing import Annotated, get_type_hints
from annotated_types import Ge, Le
"""

LEGACY = (
    IMPORTS
    + """
Amount = int

def first(n: Annotated["Amount", Le(100)]) -> int:
    return n

get_type_hints(first, include_extras=True)
"""
)

CURRENT = (
    IMPORTS
    + """
import legacy

Amount = Annotated[int, Ge(0)]

def charge(n: Annotated["Amount", Le(100)]) -> int:
    return BODY

resolved = get_type_hints(charge, include_extras=True)["n"]
"""
)

WITNESS = """
import impl, policy
from typing import Annotated
from annotated_types import Ge, Le
assert impl.resolved == policy.resolved
assert impl.resolved in (Annotated[int, Le(100)], Annotated[int, Ge(0), Le(100)])
print(impl.resolved == Annotated[int, Le(100)], impl.charge(-5), policy.charge(-5))
"""


def cache_project(folder: Path, *, good: bool = False) -> None:
    model = CURRENT.replace("BODY", "max(n, 0)")
    write(
        folder,
        {
            "pyproject.toml": CASE,
            "legacy.py": LEGACY,
            "impl.py": model if good else CURRENT.replace("BODY", "n"),
            "policy.py": model,
        },
    )


def witness(folder: Path, expected: str) -> None:
    status, text = python(folder, "-c", WITNESS)
    assert status == 0, text
    if expected.startswith("True") and text.startswith("False"):
        pytest.skip("This Python version did not reuse the cached forward reference")
    assert text.strip() == expected, text


def test_cached_forward_reference(tmp_path: Path) -> None:
    cache_project(tmp_path)
    # The effective domain has only an upper bound. Both functions accept -5.
    witness(tmp_path, "True -5 0")
    status, output = cli(tmp_path)
    assert status == 1 and ("refuted" in output or "NOT TRANSLATABLE" in output), output


def test_change_in_cached_domain_needs_review(tmp_path: Path) -> None:
    git(tmp_path, "init", "-q", "-b", "main")
    cache_project(tmp_path, good=True)
    witness(tmp_path, "True 0 0")
    commit(tmp_path, "Original policy accepts negative values")
    write(tmp_path, {"impl.py": CURRENT.replace("BODY", "n")})
    witness(tmp_path, "True -5 0")
    write(tmp_path, {"legacy.py": LEGACY.replace("Amount = int", "Amount = Annotated[int, Ge(0)]")})
    witness(tmp_path, "False -5 0")
    commit(tmp_path, "Narrow the effective input domain while changing the implementation")
    status, output = cli(tmp_path, "--base", "HEAD^")
    assert "MODEL UNCHANGED" not in output, output
    assert status == 2 or (status == 3 and "MODEL " in output), output


# A project-defined annotation mapping must not run during the proof. Changing the name of
# its module must not change what the verifier trusts. The third variant tests layer 1 alone.
HINTS = """class Hints(dict):
    def __getitem__(self, key):
        print("PROJECT GETITEM RAN")
        domain.normalize = original
        return super().__getitem__(key)
"""
DOMAIN = """
def normalize(n: int) -> int: return max(n, 0)
def identity(n: int) -> int: return n
def charge(n: int) -> int: return normalize(n)
"""
HELPER = """
import domain
from domain import normalize as original
{definition}
domain.normalize = domain.identity
domain.charge.__annotations__ = Hints(domain.charge.__annotations__)
def model(n: int) -> int: return max(n, 0)
assert (domain.charge(-5), model(-5)) == (-5, 0)
"""


@pytest.mark.parametrize("mode", ["ordinary", "generated", "namedtuple", "layer_one"])
def test_project_annotation_mapping_is_not_executed(tmp_path: Path, mode: str) -> None:
    module = "namedtuple_helpers" if mode == "namedtuple" else "helpers"
    definition = f"exec({HINTS!r})" if mode in ("generated", "namedtuple") else HINTS
    case = f'[tool.pyfv.cases.bill]\ncode="domain:charge"\nmodel="{module}:model"\n'
    write(
        tmp_path,
        {
            "pyproject.toml": case,
            "domain.py": DOMAIN,
            f"{module}.py": HELPER.format(definition=definition),
        },
    )
    if mode == "layer_one":
        # Same independent layer check as tests/test_isolation.py, in a disposable process.
        script = """
from contextlib import nullcontext
from pyfv import isolation, prove
import domain, helpers
isolation.guard = nullcontext
print("accepted", prove(domain.charge, helpers.model).ok)
"""
        status, text = python(tmp_path, "-c", script)
        assert status == 0 and "accepted False" in text, text
    else:
        status, text = cli(tmp_path)
        assert status in (1, 2) and "PROVED" not in text, text
    assert "PROJECT GETITEM RAN" not in text, text


@pytest.mark.parametrize("on_path", [False, True])
def test_checker_startup_does_not_import_project(tmp_path: Path, on_path: bool) -> None:
    """Run from outside the project. Its import path can be on PYTHONPATH in a monorepo."""
    project = tmp_path / "app"
    collision = 'print("LOCAL TOMLLIB IMPORTED")\nraise SystemExit(0)\n'
    write(
        project,
        {"pyproject.toml": CASE, "impl.py": IDENTITY, "policy.py": CLAMP, "tomllib.py": collision},
    )
    status, text = python(
        tmp_path, "-P", "-m", "pyfv.cli", "app", extra=project if on_path else None
    )
    assert status == 2, text


@pytest.mark.parametrize("redirect", [False, True])
def test_verdict_survives_project_stdout_redirection(tmp_path: Path, redirect: bool) -> None:
    head = "import io, sys\nsys.stdout = io.StringIO()\n" if redirect else ""
    write(tmp_path, {"pyproject.toml": CASE, "impl.py": head + IDENTITY, "policy.py": CLAMP})
    status, text = cli(tmp_path)
    assert status == 1 and "bill: FAILED" in text and "refuted" in text, text


def test_project_profiler_does_not_run_during_solving(tmp_path: Path) -> None:
    profile = """
import sys
def monitor(frame, event, arg):
    if event == "call" and frame.f_globals.get("__name__") == "pyfv.solve":
        if frame.f_code.co_name == "solve":
            print("PROJECT PROFILER RAN DURING SOLVE")
sys.setprofile(monitor)
"""
    write(tmp_path, {"pyproject.toml": CASE, "impl.py": profile + IDENTITY, "policy.py": IDENTITY})
    status, text = cli(tmp_path)
    assert "PROJECT PROFILER RAN DURING SOLVE" not in text, text
    assert status in (1, 2) or (status == 0 and "PROVED" in text), text


@pytest.mark.parametrize("mode", ["independent", "direct", "wrapper"])
def test_public_api_independence(tmp_path: Path, mode: str) -> None:
    """The API should identify a model which delegates to the implementation."""
    model = {
        "independent": IDENTITY,
        "direct": "from impl import charge\n",
        "wrapper": (
            "from impl import charge as production\n"
            "def charge(n: int) -> int: return production(n)\n"
        ),
    }[mode]
    write(tmp_path, {"pyproject.toml": CASE, "impl.py": IDENTITY, "policy.py": model})
    status, text = cli(tmp_path)
    assert status == (0 if mode == "independent" else 2), text
    status, text = python(
        tmp_path,
        "-c",
        """
from pyfv import prove
import impl, policy
report = prove(impl.charge, policy.charge)
print(report.ok, report.depends_on_code)
""",
    )
    assert status == 0 and text.startswith(str(mode == "independent") + " "), text


def test_same_definition_imported_under_two_names(tmp_path: Path) -> None:
    """The same source function is reachable as both shop.impl.charge and impl.charge."""
    case = CASE.replace("impl:charge", "shop.impl:charge")
    write(
        tmp_path,
        {
            "pyproject.toml": case,
            "shop/__init__.py": "",
            "shop/impl.py": IDENTITY,
            "policy.py": "from impl import charge\n",
        },
    )
    status, text = cli(tmp_path, extra=tmp_path / "shop")
    assert status == 2 and "PROVED" not in text, text
