"""A constant of a module has the value of its text, or the function is not translatable."""

import ast
import importlib
import json
import os
import re
import shutil
from collections.abc import Callable, Iterator
from pathlib import Path
from types import ModuleType

import pytest
from conftest import MakeModule
from hypothesis import given
from hypothesis import strategies as st
from projects import edit, git, pyfv, write_case

from pyfv import Status, prove
from pyfv.constants import read_constant
from pyfv.isolation import Untranslatable, one_proof
from pyfv.source import Module
from pyfv.tla import generate

START = """
import os
import random
from dataclasses import dataclass
from enum import IntEnum
from typing import Annotated, Final, Literal

from annotated_types import Ge

type State = Literal["open", "paid"]
"""
MODEL = "\n\ndef model(x: int) -> int:\n    return {}\n"


def verdict(make: MakeModule, text: str, expected: str = "x") -> str:
    """Compare `code` in this text with a model that uses no constant."""
    module = make(START + text + MODEL.format(expected))
    report = prove(module.code, module.model, timeout_ms=5_000)
    return report.verdict if report.untranslatable is None else report.untranslatable


@pytest.mark.parametrize(
    ("definition", "value"),
    [
        ("LIMIT = 5", 5),
        ("LIMIT = -5", -5),
        ("LIMIT: int = 5", 5),
        ("LIMIT: Final = 5", 5),
        ("LIMIT: Final[int] = 5", 5),
        ("LIMIT: float = 5", 5),  # Python ignores this type, and uses an int
        ("LIMIT = 24 * 60 + 2**3 - 1", 1447),
        ("LIMIT = 10_000", 10_000),
        ("LIMIT = 2**70", 2**70),  # two equal objects
        ("HOUR = 60\nLIMIT = 24 * HOUR", 1440),
        ("HOUR = 60\nLIMIT = HOUR", 60),
        ("LIMIT = 5\n\ndef other(LIMIT: int) -> int:\n    LIMIT += 1\n    return LIMIT", 5),
    ],
)
def test_the_value_of_a_number(make_module: MakeModule, definition: str, value: int) -> None:
    code = f"{definition}\n\ndef code(x: int) -> int:\n    return x + LIMIT\n"
    assert verdict(make_module, code, f"x + {value}") == "PROVED"
    assert verdict(make_module, code, f"x + {value + 1}") == "FAILED"


def test_the_value_of_a_bool(make_module: MakeModule) -> None:
    code = "IS_ON = {}\n\ndef code(x: int) -> int:\n    return x if IS_ON else 0\n"
    assert verdict(make_module, code.format("True")) == "PROVED"
    assert verdict(make_module, code.format("False")) == "FAILED"
    assert "expected a bool" in verdict(make_module, code.format("1"))


def test_a_bool_is_not_a_number(make_module: MakeModule) -> None:
    code = "LIMIT = True\n\ndef code(x: int) -> int:\n    return x + LIMIT\n"
    assert "expected an int" in verdict(make_module, code)


def test_the_value_of_a_text(make_module: MakeModule) -> None:
    code = 'PAID = "{}"\n\ndef code(s: State) -> State:\n    return PAID if s == PAID else s\n'
    model = "\n\ndef model(s: State) -> State:\n    return s\n"
    module = make_module(START + code.format("paid") + model)
    assert prove(module.code, module.model).ok
    other = make_module(START + code.replace("return PAID", 'return "open"').format("paid") + model)
    assert prove(other.code, other.model).verdict == "FAILED"
    unknown = make_module(START + code.replace("s == PAID", 's == "open"').format("new") + model)
    assert Status.REFUTED in {c.status for c in prove(unknown.code, unknown.model).failures}


@pytest.mark.parametrize("operator", ["+", "*"])
def test_a_name_that_occurs_many_times(make_module: MakeModule, operator: str) -> None:
    """Without a memory, this proof would calculate `B0` 2**60 times."""
    first = {"+": 1, "*": -1}[operator]
    lines = [f"B{i} = B{i - 1} {operator} B{i - 1}\n" for i in range(1, 61)]
    text = f"B0 = {first}\n" + "".join(lines) + "def f(x: int) -> int:\n    return x + B60\n"
    module = make_module(text)
    model = f"def f(x: int) -> int:\n    return x + {module.B60}\n"
    assert prove(module.f, make_module(model).f).ok


def test_the_memory_keeps_modules_apart(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Two files can have the same text, and the names can have different values."""
    for name, value in (("one", 1), ("two", 2)):
        (tmp_path / name).mkdir()
        (tmp_path / name / "base.py").write_text(f"LIMIT = {value}\n")
        (tmp_path / name / "limits.py").write_text("from .base import LIMIT\nK = LIMIT * 10\n")
    use = "import one.limits\nimport two.limits\n\ndef f(x: int) -> int:\n    return x + "
    (tmp_path / "same_text.py").write_text(use + "one.limits.K * 100 + two.limits.K\n")
    (tmp_path / "same_text_model.py").write_text("def f(x: int) -> int:\n    return x + 1020\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    code, model = map(importlib.import_module, ("same_text", "same_text_model"))
    assert prove(code.f, model.f).ok


@pytest.mark.parametrize(
    ("text", "is_allowed"),
    [
        ("2 ** 6000", True),
        ("2 ** 9999", True),
        ("2 ** 10000", False),
        ("(-2) ** 9999", True),
        ("3 ** 6309", True),  # 10,000 bits
        ("3 ** 6310", False),
        ("1 ** (2 ** 9999)", True),
        ("(-1) ** (2 ** 9999)", True),
        ("0 ** (2 ** 9999)", True),
        ("2 ** (2 ** 9999)", False),
    ],
)
def test_the_largest_power(text: str, is_allowed: bool) -> None:
    """Only the size of the result counts, and py-fv never calculates a much larger number."""
    node = ast.parse(text, mode="eval").body
    if is_allowed:
        assert read_constant(node, Module("nothing")) == eval(text)
        return
    with pytest.raises(Untranslatable, match="too large"):
        read_constant(node, Module("nothing"))


def test_a_constant_as_a_divisor(make_module: MakeModule) -> None:
    code = "SIZE = {}\n\ndef code(x: int) -> int:\n    return x // SIZE + x % SIZE\n"
    assert verdict(make_module, code.format("7"), "x // 7 + x % 7") == "PROVED"
    for value in ("0", "-7"):
        assert "must be a positive constant" in verdict(make_module, code.format(value))


USES = [
    "from settings import LIMIT\n\ndef code(x: int) -> int:\n    return x + LIMIT\n",
    "from settings import LIMIT as MOST\n\ndef code(x: int) -> int:\n    return x + MOST\n",
    "import settings\n\ndef code(x: int) -> int:\n    return x + settings.LIMIT\n",
    "import settings as s\n\ndef code(x: int) -> int:\n    return x + s.LIMIT\n",
    "import settings\n\nMOST = settings.LIMIT\n\ndef code(x: int) -> int:\n    return x + MOST\n",
    "import shop.again\n\ndef code(x: int) -> int:\n    return x + shop.again.LIMIT\n",
    "from shop import again\n\ndef code(x: int) -> int:\n    return x + again.LIMIT\n",
]


@pytest.mark.parametrize("use", USES)
@pytest.mark.parametrize("value", [5, 6])
def test_a_constant_of_another_module(tmp_path: Path, use: str, value: int) -> None:
    model = "def f(x: int) -> int:\n    return x + 5\n"
    project = write_case(tmp_path / "project", use.replace("code", "f"), model)
    (project / "settings.py").write_text(f"LIMIT = {value}\n")
    (project / "shop").mkdir()
    (project / "shop/again.py").write_text("from settings import LIMIT\n")
    assert pyfv(project).stdout.startswith("f: PROVED" if value == 5 else "f: FAILED")


# --- No constant -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("definition", "reason"),
    [
        ("LIMIT = 0.5", "a constant must be"),
        ("LIMIT = ...", "a constant must be"),
        ("LIMIT = None", "this value is always None"),
        ("LIMIT = (1, 2)", "a constant must be"),
        ("LIMIT = int('5')", "a constant must be"),
        ("LIMIT = int(os.environ.get('LIMIT', 5))", "a constant must be"),
        ("LIMIT = random.randint(5, 5)", "a constant must be"),
        ("LIMIT = 10 // 2", "a constant must be"),
        ("LIMIT = 2**-1", "negative"),
        ("LIMIT = 10**5000", "the exponent is too large"),
        ("BIG = 10**2000\nLIMIT = BIG * BIG", "this number is too large"),
        ("LIMIT = True + 4", "expected a number"),
        ("LIMIT = 'a' * 2", "expected a number"),
        ("LIMIT = 5 if os.name else 6", "a constant must be"),
        ("LIMIT = 4\nLIMIT = 5", "exactly one definition"),
        ("LIMIT = 4\nLIMIT += 1", "exactly one definition"),
        ("LIMIT = MOST = 5", "exactly one definition"),
        ("LIMIT, MOST = 5, 6", "exactly one definition"),
        ("if os.name:\n    LIMIT = 5", "exactly one definition"),
        ("for LIMIT in range(6):\n    pass", "exactly one definition"),
        ("LIMIT = 5\n\ndef change() -> None:\n    global LIMIT\n    LIMIT = 6", "exactly one"),
        ("LIMIT = 5\n\ndef change() -> None:\n    global LIMIT\n    del LIMIT", "exactly one"),
        ("globals()['LIMIT'] = 5", "exactly one definition"),
        ("LIMIT = 5\nglobals()['LIMIT'] = 6", "another value than the source file"),
        ("LIMIT = 1\nexec('LIMIT = True')", "another value than the source file"),
        ("class Size(IntEnum):\n    BIG = 5\n\nLIMIT = 5\nexec('LIMIT = Size.BIG')", "another"),
        ("LIMIT = 5\nexec('del LIMIT')", "LIMIT than its source file"),
        ("class LIMIT:\n    pass", "a constant must be"),
        ("def LIMIT() -> int:\n    return 5", "a constant must be"),
        ("", "this name is not supported"),
    ],
)
def test_it_is_not_a_constant(make_module: MakeModule, definition: str, reason: str) -> None:
    code = f"{definition}\n\ndef code(x: int) -> int:\n    return x + LIMIT\n"
    assert reason in verdict(make_module, code, "x + 5")


@pytest.mark.parametrize("name", ["os.name", "sys.maxsize", "__name__", "__debug__", "Limits.MOST"])
def test_other_values_of_python(make_module: MakeModule, name: str) -> None:
    code = "import sys\n\nclass Limits:\n    MOST = 5\n\ndef code(x: int) -> int:\n"
    found = verdict(make_module, f"{code}    return x if {name} == 1 else 0\n")
    assert found not in ("PROVED", "FAILED")


# --- Local names -----------------------------------------------------------------------------

LOCAL = {
    "a value on one path": "    if x > 0:\n        LIMIT = 1\n    return x + LIMIT\n",
    "a value after the use": "    y = x + LIMIT\n    LIMIT = 1\n    return y\n",
    "a sum": "    LIMIT += 1\n    return x + LIMIT\n",
    "a part": "    y = x + LIMIT.size\n    LIMIT = 1\n    return y\n",
}


@pytest.mark.parametrize("body", LOCAL.values(), ids=LOCAL)
def test_a_local_name_without_a_value(make_module: MakeModule, body: str) -> None:
    """Python raises `UnboundLocalError`. It does not use the constant."""
    text = f"LIMIT = 5\n\ndef code(x: int) -> int:\n{body}"
    with pytest.raises(UnboundLocalError):
        make_module(START + text).code(0)
    is_on_one_path = body == LOCAL["a value on one path"]
    reason = "this name has no value on one path" if is_on_one_path else "not in the supported"
    for expected in ("x + 5", "x + 6", "x + 1 if x > 0 else x + 5"):
        assert f"`LIMIT`: {reason}" in verdict(make_module, text, expected)


def test_a_local_name_replaces_the_constant(make_module: MakeModule) -> None:
    for head, body in (("LIMIT", "return LIMIT"), ("x", "LIMIT = x\n    return LIMIT")):
        code = f"LIMIT = 5\n\ndef code({head}: int) -> int:\n    {body}\n"
        model = f"\n\ndef model({head}: int) -> int:\n    return {head}\n"
        module = make_module(START + code + model)
        assert prove(module.code, module.model).ok


LOOP = """
def {}(items: tuple[int, ...]) -> int:
    total = 0
    for item in items:
        {}
    return total
"""


def test_a_constant_in_a_loop(make_module: MakeModule) -> None:
    def text(name: str, line: str) -> str:
        return LOOP.format(name, line)

    model = "LIMIT = 5\n" + text("model", "total += item * 5")
    good = make_module(model + text("code", "total += LIMIT * item"))
    assert prove(good.code, good.model).ok
    line = "if item > 0:\n            LIMIT = 5\n        total += LIMIT * item"
    bad = make_module(model + text("code", line))
    with pytest.raises(UnboundLocalError):
        bad.code((0,))
    reason = str(prove(bad.code, bad.model).untranslatable)
    assert "`LIMIT`: this name has no value on one path" in reason


RECORD = """
LIMIT = 5

@dataclass(frozen=True)
class Row:
    size: int

    def __post_init__(self) -> None:
        assert self.size <= LIMIT{}

def code(row: Row) -> bool:
    return row.size <= 5

def model(row: Row) -> bool:
    return True
"""


def test_a_constant_in_an_assert(make_module: MakeModule) -> None:
    good = make_module(START + RECORD.format(""))
    assert prove(good.code, good.model).ok
    wrong = make_module(START + RECORD.format("").replace("LIMIT = 5", "LIMIT = 6"))
    assert prove(wrong.code, wrong.model).verdict == "FAILED"
    # The message makes the name local in the complete method.
    local = make_module(START + RECORD.format(', (LIMIT := "x")'))
    with pytest.raises(UnboundLocalError):
        local.Row(1)
    found = prove(local.code, local.model).untranslatable
    assert "`LIMIT`: not in the supported subset" in str(found)


# --- The complete command --------------------------------------------------------------------

CODE = "from settings import LIMIT\n\ndef f(x: int) -> int:\n    return min(x, LIMIT)\n"


def commit(project: Path) -> None:
    git(project, "add", "-A")
    git(project, "commit", "-qm", "x")


@pytest.fixture
def project(tmp_path: Path) -> Path:
    project = write_case(tmp_path / "project", CODE, CODE.replace("settings", "policy"))
    for name in ("settings", "policy"):
        (project / f"{name}.py").write_text("LIMIT = 5\n")
    git(project, "init", "-q", "-b", "main")
    commit(project)
    return project


def test_another_value(project: Path) -> None:
    """The model has its own constant, so the solvers find each difference."""
    assert pyfv(project, "--base", "main").returncode == 0
    edit(project / "settings.py", "5", "6")
    result = pyfv(project, "--base", "main")
    assert (result.returncode, "MODEL UNCHANGED" in result.stdout) == (1, True)
    edit(project / "policy.py", "5", "6")
    result = pyfv(project, "--base", "main")
    assert result.returncode == 3
    assert "MODEL CHANGED\n  policy.py\n" in result.stdout


def test_both_sides_use_one_constant(project: Path) -> None:
    """Nothing compares it with another value, so a person must see its name."""
    assert "Not compared" not in pyfv(project).stdout
    (project / "reference.py").write_text(CODE)
    commit(project)
    result = pyfv(project)
    assert "Not compared, because both sides use it: settings.LIMIT" in result.stdout
    edit(project / "settings.py", "5", "6")
    assert pyfv(project, "--base", "main").returncode == 3


def test_the_name_of_a_parameter_is_not_the_constant(make_module: MakeModule) -> None:
    text = "LIMIT = 5\nMOST = 7\n"
    for name in ("code", "model"):
        text += f"\ndef {name}(LIMIT: int) -> int:\n    return LIMIT + MOST\n"
    module = make_module(text)
    report = prove(module.code, module.model)
    assert (report.ok, report.shared) == (True, (f"{module.__name__}.MOST",))


@pytest.mark.parametrize(
    "change", ["settings.LIMIT = 6", "setattr(settings, 'LIMIT', 6)", "settings.LIMIT = True"]
)
def test_another_module_changes_it(project: Path, change: str) -> None:
    (project / "reference.py").write_text(CODE)
    with (project / "implementation.py").open("a") as file:
        file.write(f"\nimport settings\n{change}\n")
    assert "NOT TRANSLATABLE" in pyfv(project).stdout


def test_a_constant_in_tla(make_module: MakeModule) -> None:
    source = "{}\n\ndef step(x: int) -> int:\n    return min(x, {})\n"
    texts = [
        generate("M", {"Step": make_module(source.format(*parts)).step}).text
        for parts in (("LIMIT = 5", "LIMIT"), ("", "5"))
    ]
    assert texts[0] == texts[1]


HEAD = "from settings import LIMIT\n"
USE = "\n\ndef f(x: int) -> int:\n    return x + {}\n"
ROW = """
from dataclasses import dataclass
from settings import LIMIT

@dataclass(frozen=True)
class Row:
    size: int

    def __post_init__(self) -> None:
        assert self.size <= CONDITION
"""
ROW_HEAD = "from shapes import Row\n" + HEAD


@pytest.mark.parametrize(
    ("code", "model", "shared"),
    [
        (HEAD + USE.format("LIMIT"), HEAD + USE.format("LIMIT"), ["settings.LIMIT"]),
        (HEAD + "K: int = LIMIT" + USE.format("K"), HEAD + USE.format("LIMIT"), ["settings.LIMIT"]),
        (
            HEAD + "K = 2 * LIMIT" + USE.format("K"),
            HEAD + USE.format("LIMIT * 2"),
            ["settings.LIMIT"],
        ),
        (
            HEAD + "K = LIMIT + 1\nM = K - 1" + USE.format("M"),
            "import settings\nN = -settings.LIMIT" + USE.format("-N"),
            ["settings.LIMIT"],
        ),
        (  # both names, because the value of one comes from the other
            "from settings import TWICE" + USE.format("TWICE"),
            "from settings import TWICE" + USE.format("TWICE"),
            ["settings.LIMIT", "settings.TWICE"],
        ),
        (  # a local name of the function is not the name in the other constant
            HEAD + "K = 2 * LIMIT\n\n\n"
            "def f(x: int) -> int:\n    LIMIT = x\n    return LIMIT + K\n",
            HEAD + USE.format("LIMIT * 2"),
            ["settings.LIMIT"],
        ),
        ("K = 5" + USE.format("K"), "K = 5" + USE.format("K"), []),
        (HEAD + USE.format("LIMIT"), USE.format("5"), []),
    ],
)
def test_the_names_that_nothing_compares(
    tmp_path: Path, code: str, model: str, shared: list[str]
) -> None:
    project = write_case(tmp_path / "project", code, model)
    (project / "settings.py").write_text("LIMIT = 5\nTWICE = LIMIT * 2\n")
    assert not_compared(project) == shared


@pytest.mark.parametrize("condition", ["LIMIT", "K - 1"])
def test_a_constant_that_an_assert_promises(tmp_path: Path, condition: str) -> None:
    """The type is the only reason for this proof. So a person must see the constant."""
    project = write_case(
        tmp_path / "project",
        ROW_HEAD + "\n\ndef f(x: Row) -> bool:\n    return x.size <= LIMIT\n",
        ROW_HEAD + "\n\ndef f(x: Row) -> bool:\n    return True\n",
    )
    (project / "settings.py").write_text("LIMIT = 5\n")
    row = ROW.replace("@dataclass(", "K = LIMIT + 1\n\n@dataclass(")
    (project / "shapes.py").write_text(row.replace("CONDITION", condition))
    expected = ["settings.LIMIT", "shapes.K"] if "K" in condition else ["settings.LIMIT"]
    assert not_compared(project) == expected


@pytest.mark.parametrize("order", ["a + b", "b + a"])
@pytest.mark.parametrize("link", [os.symlink, os.link, shutil.copyfile])
def test_two_modules_with_one_file(
    tmp_path: Path, order: str, link: Callable[[Path, Path], object]
) -> None:
    """Each module imports its own `RATE`, also if both modules have the same file."""
    project = write_case(
        tmp_path / "project",
        "from east.fee import K as a\nfrom west.fee import K as b\n\n\n"
        f"def f(x: int) -> int:\n    return x + {order}\n",
        "from west.rates import RATE\n\n\ndef f(x: int) -> int:\n    return x + 10 + RATE * 10\n",
    )
    for number, name in enumerate(("east", "west"), 1):
        (project / name).mkdir()
        (project / name / "__init__.py").write_text("")
        (project / name / "rates.py").write_text(f"RATE = {number}\n")
    (project / "east/fee.py").write_text("from .rates import RATE\n\nK = RATE * 10\n")
    link(project / "east/fee.py", project / "west/fee.py")
    assert not_compared(project) == ["west.rates.RATE"]


def not_compared(project: Path) -> list[str]:
    result = pyfv(project, "--format", "json")
    assert result.returncode == 0, result.stdout + result.stderr
    [subject] = json.loads(result.stdout)["subjects"]
    found: list[str] = subject["methods"]["prove"]["not_compared"]
    return found


# --- Random texts ----------------------------------------------------------------------------

NAMES = "A = 2\nB = -A\nC = True\nD = 'a'\n"


def larger(part: st.SearchStrategy[str]) -> st.SearchStrategy[str]:
    two = st.builds("({} {} {})".format, part, st.sampled_from(["+", "-", "*", "//"]), part)
    power = st.builds("({} ** {})".format, part, st.sampled_from(["0", "2", "-1", "A", "C"]))
    return two | power | st.builds("(-{})".format, part)


ATOMS = st.sampled_from(["0", "7", "A", "B"]) | st.sampled_from(["True", "'a'", "1.5", "C", "D"])


@pytest.fixture(scope="module")
def names(tmp_path_factory: pytest.TempPathFactory) -> Iterator[ModuleType]:
    folder = tmp_path_factory.mktemp("names")
    (folder / "some_names.py").write_text(NAMES)
    with pytest.MonkeyPatch.context() as patch:
        patch.syspath_prepend(str(folder))
        yield importlib.import_module("some_names")


@given(st.recursive(ATOMS, larger, max_leaves=4))
def test_a_random_text(names: ModuleType, text: str) -> None:
    """py-fv gives exactly the value of Python, or no value."""
    with one_proof():
        try:
            found = read_constant(ast.parse(text, mode="eval").body, Module(names.__name__))
        except Untranslatable:
            # This is enough: numbers and their names, without a division and a negative power.
            assert not re.fullmatch(r"[027AB()+\- *]*", text.replace("**", "^"))
            return
    value = eval(text, {**vars(names)})
    assert (type(found), found) == (type(value), value)
