"""Python can give a name another meaning than its source file. py-fv must notice this."""

import subprocess
import sys
from pathlib import Path

import pytest

REGISTRATION = '[tool.pyfv.cases.c]\ncode = "program:code"\nmodel = "policy:model"\n'

DOMAIN = """
from dataclasses import dataclass
from typing import Annotated
from annotated_types import Ge

LIMIT = 0
Nat = Annotated[int, Ge(LIMIT)]

def same(n: int) -> int:
    return n

def clamp(n: int) -> int:
    return max(n, 0)

@dataclass(frozen=True)
class Amount:
    n: int

    def __post_init__(self) -> None:
        assert same(self.n) >= 0
"""


MODEL = "from domain import clamp\n\ndef model(n: int) -> int:\n    return clamp(n)\n"
CODE = "import domain\nfrom domain import same\n\ndef code(n: int) -> int:\n    return same(n)\n"


def check(folder: Path, program: str, policy: str = MODEL, domain: str = DOMAIN) -> str:
    files = {"program.py": program, "policy.py": policy, "domain.py": domain}
    for name, text in {"pyproject.toml": REGISTRATION, **files}.items():
        (folder / name).write_text(text)
    command = [sys.executable, "-P", "-B", "-m", "pyfv.cli", "."]
    result = subprocess.run(command, cwd=folder, capture_output=True, text=True, check=False)
    assert "Traceback" not in result.stderr, result.stderr
    assert (result.returncode == 0) == ("PROVED" in result.stdout)
    return result.stdout


def test_the_control_case(tmp_path: Path) -> None:
    assert "refuted" in check(tmp_path, CODE)
    assert "PROVED" in check(tmp_path, CODE.replace("same", "clamp"))


@pytest.mark.parametrize(
    "change",
    [
        "import policy\npolicy.model = code",
        "import policy\npolicy.clamp = same",
        "domain.clamp = same",  # before the import of the model
        "domain.clamp.__code__ = same.__code__",
        "domain.same.__name__ = 'clamp'\ndomain.clamp = same",
        "import sys\nsys.modules['policy'] = sys.modules[__name__]\nmodel = code",
    ],
)
def test_the_code_cannot_replace_the_model(tmp_path: Path, change: str) -> None:
    assert "NOT TRANSLATABLE" in check(tmp_path, CODE + change + "\n")


PICK = "def pick(n: int) -> int:\n    return max(n, 0)\n\n"


@pytest.mark.parametrize(
    "change",
    [
        "for pick in (same,):\n    pass",
        "def pick(n: int) -> int:\n    return n",
        "def change() -> None:\n    global pick\n    pick = same",  # it can run later
        "exec('pick = same')",
        "globals()['pick'] = same",
        "globals()['max'] = min",
        "import builtins\nbuiltins.max = min",
        "import builtins\n__builtins__ = {**vars(builtins), 'max': min}\n"
        "exec('def pick(n: int) -> int:\\n    return max(n, 0)')",
    ],
)
def test_a_name_has_one_meaning(tmp_path: Path, change: str) -> None:
    program = f"from domain import same\n\n{PICK}{change}\n\n"
    code = "def code(n: int) -> int:\n    return pick(n)\n"
    assert "PROVED" in check(tmp_path, f"from domain import same\n\n{PICK}{code}")
    assert "NOT TRANSLATABLE" in check(tmp_path, program + code)


@pytest.mark.parametrize("change", ["same = lambda n: 1", "Amount.__post_init__ = print"])
def test_the_promise_of_a_class_cannot_change(tmp_path: Path, change: str) -> None:
    program = "import domain\n\ndef code(a: domain.Amount) -> int:\n    return a.n\n"
    policy = "import domain\n\ndef model(a: domain.Amount) -> int:\n    return max(a.n, 0)\n"
    assert "PROVED" in check(tmp_path, program, policy)
    assert "NOT TRANSLATABLE" in check(tmp_path, f"{program}\ndomain.{change}\n", policy)


@pytest.mark.parametrize(
    ("annotation", "definitions"),
    [
        ("configure()", ""),
        ("'configure()'", ""),
        ("Lazy", "type Lazy = configure()"),
        ("Inner", "@dataclass(frozen=True)\nclass Inner:\n    n: configure()"),
        ("Annotated[int, Ge(configure() and 0)]", ""),
        ("Get[0]", "class Get:\n    def __class_getitem__(cls, i):\n        return configure()"),
    ],
)
@pytest.mark.parametrize("future", ["", "from __future__ import annotations\n"])
def test_py_fv_never_runs_an_annotation(
    tmp_path: Path, annotation: str, definitions: str, future: str
) -> None:
    """An annotation that runs in py-fv could change the program before the proof."""
    head = f"{future}from domain import Annotated, Ge, configure, dataclass\n{definitions}\n\n"
    program = f"{head}def code(n: {annotation}) -> int:\n    return 1\n"
    policy = f"{head}def model(n: {annotation}) -> int:\n    return 1\n"
    domain = DOMAIN + "def configure() -> type[int]:\n    print('RUN')\n    return int\n"
    output = check(tmp_path, program, policy, domain)
    assert "NOT TRANSLATABLE" in output
    command = [sys.executable, "-B", "-c", "import program, policy"]
    alone = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True, check=True)
    assert output.count("RUN") == alone.stdout.count("RUN")


@pytest.mark.parametrize(
    "change",
    [
        "domain.LIMIT = -9",
        "domain.Nat = int",
        "domain.Ge = lambda n: n",
    ],
)
def test_a_type_has_one_meaning(tmp_path: Path, change: str) -> None:
    program = "import domain\n\ndef code(n: domain.Nat) -> int:\n    return n\n"
    policy = "import domain\n\ndef model(n: domain.Nat) -> int:\n    return max(n, 0)\n"
    assert "PROVED" in check(tmp_path, program, policy)
    program = program.replace("\n\n", f"\n{change}\n\n", 1)
    assert "NOT TRANSLATABLE" in check(tmp_path, program, policy)


@pytest.mark.parametrize(
    "annotation",
    [
        "Annotated[int, Ge(0)]",
        "'Annotated[int, Ge(0)]'",
        "Nat",
        "domain.Nat",
        "Alias",
        "Annotated[int, Ge(LIMIT)]",
        "Annotated[int, Ge(2**3 - 8 * 1)]",
        "Annotated[Annotated[int, Ge(ge=0)], Ge(-LIMIT)]",
    ],
)
@pytest.mark.parametrize("future", ["", "from __future__ import annotations\n"])
def test_types_that_are_text(tmp_path: Path, annotation: str, future: str) -> None:
    head = f"{future}from domain import LIMIT, Annotated, Ge, Nat\nimport domain\n"
    head += "type Lazy = 'domain.Nat'\nAlias = Lazy\n\n"
    program = f"{head}def code(n: {annotation}) -> int:\n    return n\n"
    policy = f"{head}def model(n: {annotation}) -> int:\n    return max(n, 0)\n"
    assert "PROVED" in check(tmp_path, program, policy)
