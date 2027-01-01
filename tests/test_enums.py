"""The members of an enum. A proof knows all of them, and it never uses their values."""

import itertools
import random
from collections.abc import Callable, Iterator
from contextlib import nullcontext
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import z3
from conftest import MakeModule
from projects import edit, failed_report, git, outcomes, pyfv, replayed, report_of, write_case

from pyfv import Report, isolation, prove
from pyfv.annotations import function_types
from pyfv.constants import members_of
from pyfv.isolation import Untranslatable, one_proof, state
from pyfv.outcome import check_outcome
from pyfv.plain import OutcomeError
from pyfv.tla import generate
from pyfv.translate import Maybe, Translator, fresh

IMPORTS = """
import enum
from dataclasses import dataclass
from enum import Enum, Flag, IntEnum, StrEnum, auto, unique
"""
START = (
    IMPORTS
    + '''

class Status(Enum):
    """The steps of an order."""

    OPEN = 1
    PAID = 2
    VOID = auto()
    DONE = 2

    def __str__(self) -> str:
        return self.name.lower()

    @property
    def is_final(self) -> bool:
        return self is not Status.OPEN


@unique
class Color(StrEnum):
    RED = "red"
    BLUE = auto()


'''
)


def check(make: MakeModule, signature: str, code: str, model: str, start: str = START) -> Report:
    """Compare two bodies. A body without `return` is one expression."""

    def function(name: str, body: str) -> str:
        lines = body.splitlines() if "return" in body else [f"return {body}"]
        return "\n".join([f"def {name}{signature}:", *(f"    {line}" for line in lines), "\n"])

    module = make(start + function("code", code) + function("model", model))
    return prove(module.code, module.model)


def verdict(report: Report) -> str:
    return report.untranslatable or report.verdict


# --- The text of an enum ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "class E(Enum):\n    A = 1\n    B = 2",
        "class E(enum.Enum):\n    A = enum.auto()\n    B = auto()",
        "class E(StrEnum):\n    A = 'a'\n    B = auto()",
        "class E(IntEnum):\n    A = -1\n    B = 10**3 + FIRST",
        "class E(str, Enum):\n    A = 'a'\n    B = TEXT",
        "class E(int, Enum):\n    A = 1\n    B = 2",
        "class E(Enum):\n    A = None\n    B = True",
        "@unique\nclass E(Enum):\n    A = 1\n    B = 2",
        "@enum.unique\nclass E(Enum):\n    A = 1\n    B = 2",
        "class E(Enum):\n    'A text.'\n    A = 1  # a comment\n    B = 2\n    'B'",
        "class E(Enum):\n    A = 1\n    B = 2\n    def title(self) -> str:\n        return 'x'",
        "class E(StrEnum):\n    A = 'a'\n    B = 'b'\n    def __str__(self) -> str:\n"
        "        self.x = 1\n        return self.value",
        "class E(Enum):\n    A = 1\n    B = 2\n    @classmethod\n    def first(cls) -> 'E':\n"
        "        return cls.A",
        "class E(Enum):\n    Größe = 1\n    B = 2\nE_A = 5",
        "str = int\nclass E(str, Enum):\n    A = 1\n    B = 2",
    ],
)
def test_the_forms_of_an_enum(make_module: MakeModule, text: str) -> None:
    start = f"{IMPORTS}\nFIRST = 1\nTEXT = 'b'\n\n{text}\n\nFIRST_E = E.B\n\n\n"
    first = "Größe" if "Größe" in text else "A"
    code = f"E.{first} if x == E.B else E.B"
    model = f"FIRST_E if x is E.{first} else E.{first}"
    report = check(make_module, "(x: E) -> E", code, model, start)
    assert verdict(report) == "PROVED"
    wrong = check(make_module, "(x: E) -> E", code, "x", start)
    assert verdict(wrong) == "FAILED"
    [failure] = wrong.failures
    assert failure.example["x"] in (f"E.{first}", "E.B")


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("class E(Flag):\n    A = 1", "enum.Flag is not supported"),
        ("class Base(Enum):\n    pass\n\nclass E(Base):\n    A = 1", "the base of an enum"),
        ("class Mixin:\n    pass\n\nclass E(Mixin, Enum):\n    A = 1", "the base of an enum"),
        ("class E(float, Enum):\n    A = 1", "not supported"),
        ("class E(Enum, boundary=None):\n    A = 1", "the base of an enum"),
        ("class E(Enum):\n    pass", "only have members and methods"),
        ("class E(Enum):\n    'Nothing.'", "the enum has no members"),
        ("class E(Enum):\n    A = (1, 2)", "a constant must be"),
        ("class E(Enum):\n    A = min(1, 2)", "a constant must be"),
        ("class E(Enum):\n    A = 1.5", "a constant must be"),
        ("class E(Enum):\n    A = auto\n", "a constant must be"),
        ("class E(Enum):\n    A = 1\n    B = A", "must not use another member"),
        ("class E(Enum):\n    A = Status.OPEN", "must be an int"),
        ("class E(Enum):\n    A = B = 1", "needs one name"),
        ("class E(Enum):\n    A, B = 1, 2", "needs one name"),
        ("class E(Enum):\n    A: int = 1", "only have members and methods"),
        ("class E(Enum):\n    A = 1\n    for i in ():\n        pass", "only have members"),
        ("class E(Enum):\n    _ignore_ = 'x'\n    A = 1", "already uses this name"),
        ("class E(Enum):\n    __x = 1\n    A = 1", "already uses this name"),
        ("class E(StrEnum):\n    title = 'x'", "already uses this name"),
        ("class E(Enum):\n    value = 'x'", "already uses this name"),
        (
            "class E(Enum):\n    A = 1\n    def __eq__(self, other: object) -> bool:\n"
            "        return True",
            "can change the members",
        ),
        (
            "class E(Enum):\n    A = 1\n    def __init__(self, x: int) -> None:\n"
            "        self._value_ = 5",
            "can change the members",
        ),
        (
            "class E(Enum):\n    A = 1\n    @classmethod\n    def _missing_(cls, x: int) -> 'E':\n"
            "        return cls.A",
            "can change the members",
        ),
        (
            "def same(x: type) -> type:\n    return x\n\n@same\nclass E(Enum):\n    A = 1",
            "the only supported decorator",
        ),
        (
            "class Box:\n    class E(Enum):\n        A = 1\n\nE = Box.E",
            "only the members of an enum",
        ),
        ("E = Enum('E', 'A B')", "not supported"),
        ("if True:\n    class E(Enum):\n        A = 1", "exactly one definition"),
    ],
)
def test_an_enum_that_is_not_supported(make_module: MakeModule, text: str, reason: str) -> None:
    report = check(make_module, "(x: E) -> int", "1", "1", f"{START}{text}\n\n\n")
    assert reason in verdict(report), verdict(report)


@pytest.mark.parametrize(
    "change",
    [
        "type.__setattr__(Status, 'PAID', Status.OPEN)",
        "Status._member_map_['PAID'] = Status.OPEN",
        "Status._member_map_['NEW'] = Status.OPEN",
        "del Status._member_map_['DONE']",
        "Status._member_names_.append('NEW')",
        "Status.PAID._value_ = 5",
        "Status.PAID._name_ = 'OPEN'",
        "Status.PAID._value_ = True",
        "Status.PAID.extra = 1",
        "Status.__eq__ = lambda self, other: True",
        "Status.__ne__ = lambda self, other: True",
        "Status.more = property(lambda self: 1)",
        "Status.__bases__ = (Base,)",
        "Status.PAID.__class__ = Base",
        "Status = Enum('Status', 'OPEN PAID VOID DONE')",
        "class Other(Enum):\n    OPEN = 1\n    PAID = 2\n    VOID = 3\n    DONE = 2\n"
        "exec('Status = Other')",
    ],
)
def test_python_uses_another_enum(make_module: MakeModule, change: str) -> None:
    functions = "".join(
        f"def {name}(x: 'Status') -> int:\n    return 1 if x == Status.PAID else 2\n\n\n"
        for name in ("code", "model")
    )
    functions += "class Base(Enum):\n    def __eq__(self, other: object) -> bool:\n"
    functions += "        return True\n\n\n"
    module = make_module(START + functions)
    assert verdict(prove(module.code, module.model)) == "PROVED"
    module = make_module(START + functions + change + "\n")
    found = verdict(prove(module.code, module.model))
    assert any(part in found for part in ("Python uses", "must have", "only from")), found


def test_python_uses_another_member(make_module: MakeModule) -> None:
    start = START + "FIRST = Status.PAID\n\n\n"
    for change, expected in (
        ("FIRST = Status.DONE", "PROVED"),
        ("FIRST = Status.OPEN", "Python uses another value"),
        ("FIRST = 2", "Python uses another value"),
    ):
        text = f"{start}exec('{change}')\n\n\n"
        report = check(make_module, "(s: Status) -> bool", "s is FIRST", "s == Status.PAID", text)
        assert expected in verdict(report)


def test_an_old_version_of_an_enum(make_module: MakeModule) -> None:
    """A program can load a module again. The name of the class is then the same."""
    module = make_module(START)
    old = module.Status
    assert members_of(old) == {"OPEN": "OPEN", "PAID": "PAID", "VOID": "VOID", "DONE": "PAID"}
    exec(START, vars(module))
    assert members_of(module.Status) == members_of(module.Status)
    with pytest.raises(Untranslatable, match="must have one definition"):
        members_of(old)


def test_an_enum_of_another_file(tmp_path: Path) -> None:
    (tmp_path / "types_.py").write_text(START + "class Flat(Enum):\n    A = 1\n")
    (tmp_path / "pyproject.toml").write_text(
        '[tool.pyfv.cases.f]\ncode = "code_:f"\nmodel = "model_:f"\n'
    )
    (tmp_path / "code_.py").write_text(
        "import types_\nfrom types_ import Status as S\n\n"
        "FIRST = types_.Status.OPEN\n\n\n"
        "def f(x: S) -> S:\n    return types_.Status.PAID if x is FIRST else x\n"
    )
    (tmp_path / "model_.py").write_text(
        "from types_ import Status\n\n\n"
        "def f(x: Status) -> Status:\n    return Status.DONE if x == Status.OPEN else x\n"
    )
    assert "f: PROVED" in pyfv(tmp_path).stdout
    edit(tmp_path / "model_.py", "Status.DONE", "Status.VOID")
    found = pyfv(tmp_path).stdout
    assert "f: FAILED" in found
    assert "x=Status.OPEN" in found


# --- Members in a function -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("1 if s is Status.OPEN else 2", "PROVED"),
        ("1 if s == Status.OPEN else 2", "PROVED"),
        ("2 if s is not Status.OPEN else 1", "PROVED"),
        ("2 if s != Status.OPEN else 1", "PROVED"),
        ("1 if s in (Status.OPEN, Status.PAID) else 2", "not in the supported subset"),
        ("2 if s is Status.PAID or s is Status.VOID else 1", "PROVED"),
        ("2 if s is Status.DONE or s is Status.VOID else 1", "PROVED"),
        ("2 if s is Status.PAID else 1", "FAILED"),
        ("1 if s else 2", "expected a bool"),
        ("1 if s == 1 else 2", "only with a member of the same enum"),
        ("1 if s is 1 else 2", "only with a member of the same enum"),
        ("1 if s == Color.RED else 2", "only with a member of the same enum"),
        ("1 if s is None else 2", "FAILED"),
        ("1 if s.value == 1 else 2", "not its name or its value"),
        ("1 if s.is_final else 2", "not its name or its value"),
        ("1 if s is Status.OPEN.value else 2", "without `.value`"),
        ("1 if s is Status.NEW else 2", "no member with this name"),
        ("1 if s is Status else 2", "a constant must be"),
        ("1 if Status(1) is s else 2", "must be a plain function"),
        ("1 if Status['OPEN'] is s else 2", "not in the supported subset"),
        ("1 if s < Status.PAID else 2", "expected an int"),
        ("s", "does not match its type"),
        ("Status.OPEN", "does not match its type"),
        ("1 + Status.OPEN", "expected an int"),
    ],
)
def test_a_member(make_module: MakeModule, code: str, expected: str) -> None:
    report = check(make_module, "(s: Status) -> int", code, "1 if s is Status.OPEN else 2")
    assert expected in verdict(report), verdict(report)


def test_a_text_is_not_a_member(make_module: MakeModule) -> None:
    """Python says that `Color.RED == "red"` is true. But a file with JSON, for example, differs."""
    for code in ("'red'", "'red' if c is Color.RED else 'blue'", "Color.RED == 'red'"):
        report = check(make_module, "(c: Color) -> Color", code, "Color.RED")
        assert report.untranslatable
    assert check(make_module, "(c: Color) -> bool", "c == 'red'", "True").untranslatable


def test_a_member_can_be_none(make_module: MakeModule) -> None:
    signature = "(a: Color | None, b: Color | None) -> bool"
    model = "(a is None and b is None) or (a is not None and b is not None and a is b)"
    for code in ("a == b", "a is b", "not (a != b)", "not a is not b"):
        assert verdict(check(make_module, signature, code, model)) == "PROVED"
    assert verdict(check(make_module, signature, "a is b", "a is Color.RED")) == "FAILED"
    code = "if a is None:\n    return Color.BLUE\nreturn a"
    signature = "(a: Color | None) -> Color"
    assert check(make_module, signature, code, "Color.RED if a is Color.RED else Color.BLUE").ok
    found = check(make_module, signature, "a", "Color.RED if a is Color.RED else Color.BLUE")
    assert {"a": "None"} in [check.example for check in found.failures]


def test_objects_and_loops(make_module: MakeModule) -> None:
    start = (
        START
        + """@dataclass(frozen=True)
class Line:
    status: Status
    cents: int

    def __post_init__(self) -> None:
        assert self.status is not Status.VOID or self.cents == 0


"""
    )
    signature = "(lines: tuple[Line, ...]) -> int"
    text = """total = 0
last = Status.OPEN
for line in lines:
    if ({}) and last is Status.OPEN:
        last = line.status
        total += line.cents
return total"""
    right = text.format("line.status is not Status.OPEN")
    model = text.format("line.status is Status.PAID or line.status is Status.VOID")
    assert verdict(check(make_module, signature, right, model, start)) == "PROVED"
    wrong = text.format("line.status is Status.PAID")
    assert verdict(check(make_module, signature, right, wrong, start)) == "FAILED"
    signature = "(s: Status, n: int) -> Line"
    found = check(make_module, signature, "Line(s, n)", "Line(s, n)", start)
    names = {failure.name for failure in found.failures}
    assert any("self.status is not Status.VOID" in name for name in names)
    code = "Line(s, 0 if s is Status.VOID else n)"
    assert check(make_module, signature, code, code, start).ok
    other = check(make_module, signature, code, "Line(Status.PAID, 0)", start)
    assert {"result.status equals the model"} < {failure.name for failure in other.failures}


def test_a_function_that_both_sides_use(make_module: MakeModule) -> None:
    """A type is not a part of this list, but a constant is."""
    start = START + "FIRST = Status.OPEN\n\n\n"
    report = check(make_module, "(s: Status) -> bool", "s is FIRST", "FIRST is s", start)
    assert [name.rpartition(".")[2] for name in report.shared] == ["FIRST"]


# --- Random functions ------------------------------------------------------------------------

HEAD = "def {}(s: Status, t: Status | None, c: Color, n: bool) -> Status | None:"
TEXT = """
from enum import Enum, StrEnum


class Status(Enum):
    OPEN = 1
    PAID = 2
    VOID = 3
    DONE = 2


class Color(StrEnum):
    RED = "red"
    BLUE = "blue"


"""
FUNCTIONS = 60


def random_body(source: random.Random) -> list[str]:
    names = ["s", "t", "x"]

    def status(depth: int) -> str:
        if depth == 0 or source.randrange(3) == 0:
            members = [f"Status.{name}" for name in ("OPEN", "PAID", "VOID", "DONE")]
            return source.choice([*names, *names, *members, "None"])
        return f"({status(depth - 1)} if {condition(depth - 1)} else {status(depth - 1)})"

    def condition(depth: int) -> str:
        if depth == 0 or source.randrange(4) == 0:
            is_color = f"c {source.choice(['is', '==', 'is not', '!='])} Color.RED"
            return source.choice(["n", is_color, f"{source.choice(names)} is None"])
        word = source.choice(["is", "is not", "==", "!="])
        compared = f"({status(depth - 1)} {word} {status(depth - 1)})"
        x, y = condition(depth - 1), condition(depth - 1)
        return source.choice([compared, compared, f"not {x}", f"({x} and {y})", f"({x} or {y})"])

    lines = [f"x = {source.choice(['s', 't', 'Status.VOID'])}"]
    for _ in range(source.randint(1, 3)):
        way = f"return {status(2)}" if source.randrange(2) else f"x = {status(2)}"
        lines += [f"if {condition(2)}:", f"    {way}"]
    return [*lines, f"return {status(2)}"]


@pytest.mark.parametrize("seed", range(4))
def test_a_random_function(
    make_module: MakeModule, monkeypatch: pytest.MonkeyPatch, seed: int
) -> None:
    monkeypatch.setattr(isolation, "guard", nullcontext)  # this test has code of its own
    source = random.Random(seed)
    names = [f"f{number}" for number in range(FUNCTIONS)]
    functions = ["\n    ".join([HEAD.format(name), *random_body(source)]) for name in names]
    module = make_module(TEXT + "\n\n".join(functions))
    results = set()
    for function in (getattr(module, name) for name in names):
        for arguments, result in translated(function, module):
            expected = function(*arguments)
            results.add(expected)
            assert result == (None if expected is None else expected.name), function.__name__
    assert results == {None, *module.Status}


def translated(
    function: Callable[..., Any], module: ModuleType
) -> Iterator[tuple[tuple[Any, ...], str | None]]:
    """Return each input, and the result of the translation for it."""
    with one_proof():
        translator = Translator()
        inputs = {name: fresh(tp, name) for name, tp in function_types(function).items()}
        del inputs["return"]
        result = translator.call(function, inputs)
        assert isinstance(result, Maybe)
        assert not translator.goals
        choices = ([*module.Status], [None, *module.Status], [*module.Color], [False, True])
        for arguments in itertools.product(*choices):
            pairs = []
            for term, value in zip(inputs.values(), arguments, strict=True):
                if isinstance(term, Maybe):
                    pairs.append((term.is_none, z3.BoolVal(value is None, state())))
                    term = term.value
                pairs += [] if value is None else [(term, exact(term, value))]

            def value_of(term: Any, pairs: Any = pairs) -> Any:
                return z3.simplify(z3.substitute(term, *pairs))

            is_none = z3.is_true(value_of(result.is_none))
            member = None if is_none else value_of(result.value).decl().name()
            yield arguments, member and member.rpartition(".")[2]


def exact(term: Any, value: Any) -> Any:
    if isinstance(value, bool):
        return z3.BoolVal(value, state())
    sort = term.sort()
    members = [sort.constructor(number)() for number in range(sort.num_constructors())]
    return next(m for m in members if m.decl().name().endswith(f".{value.name}"))


# --- Other commands --------------------------------------------------------------------------

ENUM = """
from enum import Enum


class Status(Enum):
    LOW = "low"
    HIGH = "high"
"""
CODE = """
from steps import Status


def f(n: int) -> Status:
    return Status.HIGH if n > 5 else Status.LOW
"""


def project_with_enum(tmp_path: Path) -> Path:
    project = write_case(tmp_path / "project", CODE, CODE.replace("n > 5", "n >= 5"))
    (project / "steps.py").write_text(ENUM)
    failed_report(project)
    return project


def test_the_replay(tmp_path: Path) -> None:
    project = project_with_enum(tmp_path)
    options = ("--only", "f", "--replay", "report.json")
    [item] = replayed(report_of(project, *options))["inputs"]
    values = [item[side]["returned"] for side in ("model", "code")]
    assert item["outcome"] == "different"
    assert {value["class"] for value in values} == {"steps.Status"}
    assert [value["name"] for value in values] == ["HIGH", "LOW"]
    assert "the model returns Status.HIGH" in pyfv(project, *options).stdout
    edit(project / "implementation.py", "n > 5", "n >= 5")
    assert outcomes(report_of(project, *options)) == ["equal"]


def test_an_enum_that_changes_during_the_call(tmp_path: Path) -> None:
    """Then it is not certain what a member means, so nobody can compare the results."""
    project = project_with_enum(tmp_path)
    change = "def f(n: int) -> Status:\n    Status.HIGH._value_ = 'low'\n"
    edit(project / "implementation.py", "def f(n: int) -> Status:\n", change)
    edit(project / "implementation.py", "n > 5", "n >= 5")
    [item] = replayed(report_of(project, "--only", "f", "--replay", "report.json"))["inputs"]
    assert item["outcome"] not in ("equal", "different")


@pytest.mark.parametrize(
    ("old", "new", "is_same"),
    [
        ('"high"\n', '"high"\n\n    def title(self) -> str:\n        return "x"\n', False),
        ('"high"\n', '"high"  # a comment\n', True),
        ('"high"', '"large"', False),
        ("(Enum)", "(str, Enum)", False),
        ('LOW = "low"', 'LOW = "low"\n    MIDDLE = "middle"', False),
    ],
)
def test_the_base_version(tmp_path: Path, old: str, new: str, is_same: bool) -> None:
    """No goal contains the value of a member. But the model returns it."""
    project = write_case(tmp_path / "project", CODE, CODE)
    (project / "steps.py").write_text(ENUM)
    git(project, "init", "-q", "-b", "main")
    git(project, "add", "-A")
    git(project, "commit", "-qm", "x")
    edit(project / "steps.py", old, new)
    found = pyfv(project, "--base", "main").stdout
    assert "f: PROVED" in found
    assert ("f: MODEL CHANGED" in found) is not is_same, found


def test_tla(make_module: MakeModule) -> None:
    text = (
        "def f(s: Status) -> bool:\n    return True\n\n\n"
        "def g(n: int) -> bool:\n    return Status.OPEN is Status.PAID\n\n\n"
        "def h(n: int) -> Status:\n    return Status.OPEN\n"
    )
    module = make_module(START + text)
    for function in (module.f, module.g, module.h):
        with pytest.raises(Untranslatable, match="an enum has no TLA"):
            generate("M", {"Operator": function})


@pytest.mark.parametrize(
    "wrong",
    [
        {"type": "member", "class": "shop.Status"},
        {"type": "member", "class": "", "name": "A"},
        {"type": "member", "class": "shop.Status", "name": ""},
        {"type": "member", "class": "shop.Status", "name": 1},
        {"type": "member", "class": "shop.Status", "name": "A", "value": 1},
    ],
)
def test_the_data_of_a_result(wrong: dict[str, object]) -> None:
    right = {"returned": {"type": "member", "class": "shop.Status", "name": "A"}}
    assert check_outcome(right) == right
    with pytest.raises(OutcomeError):
        check_outcome({"returned": wrong})
