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
    return result.stdout + result.stderr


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
    ],
)
def test_the_code_cannot_replace_the_model(tmp_path: Path, change: str) -> None:
    assert "NOT TRANSLATABLE" in check(tmp_path, CODE + change + "\n")


def test_another_module_in_the_place_of_the_model(tmp_path: Path) -> None:
    """The check cannot run, so there is only an error message."""
    change = "import sys\nsys.modules['policy'] = sys.modules[__name__]\nmodel = code\n"
    assert check(tmp_path, CODE + change).startswith("Python imports policy from ")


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
    head += "type Lazy = domain.Nat\nAlias = Lazy\n\n"
    program = f"{head}def code(n: {annotation}) -> int:\n    return n\n"
    policy = f"{head}def model(n: {annotation}) -> int:\n    return max(n, 0)\n"
    assert "PROVED" in check(tmp_path, program, policy)


QUOTED = {  # an alias in `domain.py`, and the name that has another meaning there
    "a part of an alias": ('Percent = Annotated["Amount", Le(100)]', "Amount = int"),
    "an alias": ('Percent = "Annotated[int, Ge(LOW)]"', "LOW = -100"),
    "a lazy alias": ('type Percent = Annotated["Amount", Le(100)]', "Amount = int"),
    "an item": ('Percent = tuple["Amount", ...]', "Amount = int"),
}


@pytest.mark.parametrize("use", ["n: Percent", 'n: "Percent"', "a field"])
@pytest.mark.parametrize("future", ["", "from __future__ import annotations\n"])
@pytest.mark.parametrize("way", QUOTED)
def test_a_text_in_an_alias(tmp_path: Path, way: str, future: str, use: str) -> None:
    """Python looks for its names in the module that uses the alias."""
    alias, name = QUOTED[way]
    domain = "from typing import Annotated\nfrom annotated_types import Ge, Le\n"
    domain += f"LOW = 0\nAmount = Annotated[int, Ge(0)]\n{alias}\n"
    head = f"{future}from domain import Percent\n{name}\n"
    value = "n"
    if use == "a field":
        bill = f"{head}from dataclasses import dataclass\n\n@dataclass(frozen=True)\nclass Bill:\n"
        (tmp_path / "bill.py").write_text(f"{bill}    n: Percent\n")
        head, use, value = "from bill import Bill\n", "b: Bill", "b.n"
    result = "sum(n)" if way == "an item" else value
    program = f"{head}\ndef code({use}) -> int:\n    return {result}\n"
    policy = f"{head}\ndef model({use}) -> int:\n    return max({result}, 0)\n"
    output = check(tmp_path, program, policy, domain)
    assert "a part of a type, or the value of an alias, cannot be a text" in output


@pytest.mark.parametrize("future", ["", "from __future__ import annotations\n"])
def test_a_text_that_python_has_already_read(tmp_path: Path, future: str) -> None:
    """Before Python 3.14, `typing` keeps the first meaning of the same text for all modules."""
    head = f"{future}from typing import Annotated\nfrom annotated_types import Ge, Le\n"
    parameter = 'n: Annotated["Amount", Le(100)]'
    legacy = f"{head}from typing import get_type_hints\nAmount = int\n"
    legacy += f"def first({parameter}) -> int:\n    return n\nget_type_hints(first)\n"
    (tmp_path / "legacy.py").write_text(legacy)
    head += "import legacy\nAmount = Annotated[int, Ge(0)]\n"
    program = f"{head}def code({parameter}) -> int:\n    return n\n"
    policy = f"{head}def model({parameter}) -> int:\n    return max(n, 0)\n"
    assert "cannot be a text" in check(tmp_path, program, policy)


@pytest.mark.parametrize(
    "change",
    [
        "A.n = B.n",
        "A.__init__ = B.__init__",
        "A.__init__ = FunctionType(A.__init__.__code__, {}, None, None, A.__init__.__closure__)",
        "A.__init__ = FunctionType(A.__init__.__code__, globals(), None, None, (CellType(Zero),))",
        "A.__post_init__ = FunctionType(A.__post_init__.__code__, {**globals(), 'same': abs})",
    ],
)
def test_a_class_keeps_all_its_parts(tmp_path: Path, change: str) -> None:
    """A part of another class can look the same. It has the same name and the same code."""
    program = """
from dataclasses import dataclass
from types import CellType, FunctionType
from domain import same

class Zero:
    def __setattr__(self, name: str, value: object) -> None:
        object.__setattr__(self, name, 0)

@dataclass(frozen=True, slots=True)
class A:
    n: int

    def __post_init__(self) -> None:
        assert same(self.n) == self.n

@dataclass(frozen=True, slots=True)
class B:
    n: int

def code(n: int) -> int:
    return A(n).n
"""
    policy = "def model(n: int) -> int:\n    return n\n"
    assert "PROVED" in check(tmp_path, program, policy)
    assert "different class" in check(tmp_path, f"{program}\n{change}\n", policy)


def test_a_module_can_have_another_type(tmp_path: Path) -> None:
    """The attribute `domain.clamp` is not the global name `clamp` here."""
    program = "import domain\n\ndef code(n: int) -> int:\n    return domain.clamp(n)\n"
    domain = f"""{DOMAIN}
import sys
from types import ModuleType

class Other(ModuleType):
    clamp = property(lambda self: same)

sys.modules[__name__].__class__ = Other
"""
    assert "NOT TRANSLATABLE" in check(tmp_path, program, MODEL, domain)


def test_an_alias_can_have_an_old_value(tmp_path: Path) -> None:
    """Python keeps the first value of `Nat`, also if `LIMIT` is correct again."""
    domain = DOMAIN.replace("Nat = ", "type Nat = ")
    program = "import domain\n\ndef code(n: domain.Nat) -> int:\n    return n\n"
    policy = "import domain\n\ndef model(n: domain.Nat) -> int:\n    return max(n, 0)\n"
    assert "PROVED" in check(tmp_path, program, policy, domain)
    change = "domain.LIMIT = -9\ndomain.Nat.__value__\ndomain.LIMIT = 0\n"
    assert "NOT TRANSLATABLE" in check(tmp_path, f"{program}\n{change}", policy, domain)


def test_a_star_import_can_define_each_name(tmp_path: Path) -> None:
    program = f"from domain import same\n\n{PICK}def code(n: int) -> int:\n    return pick(n)\n"
    assert "PROVED" in check(tmp_path, program)
    program = program.replace("import same\n", "import *\n")
    assert "exactly one definition" in check(tmp_path, program)


@pytest.mark.parametrize(
    "change",
    ["p.LIMIT = -9", "p.half = p.same", "p.A.__post_init__ = lambda self: None", "p.A.n = p.B.n"],
)
def test_each_proof_reads_the_program_again(tmp_path: Path, change: str) -> None:
    (tmp_path / "program.py").write_text("""
from __future__ import annotations
from dataclasses import dataclass
from typing import Annotated
from annotated_types import Ge

LIMIT = 0

def same(n: int) -> int:
    return n

def half(n: int) -> int:
    return n // 2

@dataclass(frozen=True, slots=True)
class A:
    n: int

    def __post_init__(self) -> None:
        assert self.n >= 0

@dataclass(frozen=True, slots=True)
class B:
    n: int

def code(n: Annotated[int, Ge(LIMIT)], a: A) -> int:
    return half(n) + a.n

def model(n: Annotated[int, Ge(LIMIT)], a: A) -> int:
    return n // 2 + max(a.n, 0)
""")
    script = f"""
import program as p
from pyfv import prove
assert prove(p.code, p.model).ok
{change}
report = prove(p.code, p.model)
assert report.untranslatable, report
"""
    command = [sys.executable, "-B", "-c", script]
    result = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("end", ["raise SystemExit(0)", "import sys\nsys.exit()", "exit()"])
def test_a_program_that_stops_is_an_error(tmp_path: Path, end: str) -> None:
    """The exit code 0 would mean that py-fv proved everything."""
    for name, text in {"program.py": f"{CODE}\n{end}\n", "policy.py": MODEL}.items():
        (tmp_path / name).write_text(text)
    (tmp_path / "domain.py").write_text(DOMAIN)
    (tmp_path / "pyproject.toml").write_text(REGISTRATION)
    command = [sys.executable, "-m", "pyfv.cli", "."]
    result = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True, check=False)
    assert result.returncode == 2
    assert "The import of program stops the interpreter" in result.stderr


def test_a_function_on_both_sides_is_visible(tmp_path: Path) -> None:
    """The proof is correct, but it says nothing about `clamp`."""
    program = "from domain import clamp\n\ndef code(n: int) -> int:\n    return clamp(clamp(n))\n"
    note = "Not compared, because both sides use it: domain.clamp"
    output = check(tmp_path, program)
    assert "PROVED" in output and note in output
    output = check(tmp_path, "from domain import clamp as code\n")
    assert "c: NOT CHECKED\n  the model uses domain.clamp, so the proof is trivial\n" in output
    assert "Not compared" not in check(tmp_path, f"{PICK.replace('pick', 'code')}")


def test_two_imports_of_one_package(tmp_path: Path) -> None:
    """`import shop.limits` and `import shop.rules` define the name `shop` in the same way."""
    files = {
        "__init__": "",
        "limits": "LOW = 0\n",
        "rules": "def low(n: int) -> int:\n    return n\n",
    }
    (tmp_path / "shop").mkdir()
    for name, text in files.items():
        (tmp_path / f"shop/{name}.py").write_text(text)
    head = "from typing import Annotated\nfrom annotated_types import Ge\n"
    head += "import shop.limits\nimport shop.rules\n\n"
    body = "def NAME(n: Annotated[int, Ge(shop.limits.LOW)]) -> int:\n    return n\n"
    code, model = (head + body.replace("NAME", name) for name in ("code", "model"))
    assert "PROVED" in check(tmp_path, code, model)
    changed = f"{code}\nshop = shop.rules\n"
    assert "NOT TRANSLATABLE" in check(tmp_path, changed, model)
