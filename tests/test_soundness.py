"""Incorrect programs that py-fv once accepted. Each one must fail, now and later."""

import subprocess
import sys
from pathlib import Path

import pytest
from conftest import MakeModule, prove_alone

from pyfv import Status, prove

HEADER = """
from dataclasses import dataclass
from typing import Annotated, Literal
from annotated_types import Ge

type Nat = Annotated[int, Ge(0)]

def helper(n: int) -> int:
    return n + 1

"""

INNER = """
@dataclass(frozen=True)
class Inner:
    n: int

    def __post_init__(self) -> None:
        assert self.n >= 0

@dataclass(frozen=True)
class Outer:
    n: int

    def __post_init__(self) -> None:
        assert Inner(self.n).n == self.n

"""


@pytest.mark.parametrize("name", ["item", "x", "total", "loop_item"])
def test_a_parameter_is_never_the_loop_item(make_module: MakeModule, name: str) -> None:
    source = """
def f(xs: tuple[int, ...], NAME: int) -> int:
    result = 0
    for each in xs:
        result += VALUE
    return result
""".replace("NAME", name)
    code = make_module(source.replace("VALUE", name)).f
    model = make_module(source.replace("VALUE", "each")).f
    assert code((2, 3), 10) != model((2, 3), 10)

    report = prove(code, model)

    assert [c.status for c in report.failures] == [Status.REFUTED]
    assert prove_alone(model).ok


def test_a_constructor_inside_an_assert_is_checked(make_module: MakeModule) -> None:
    make = make_module(HEADER + INNER + "def f(n: int) -> Outer:\n    return Outer(n)").f
    with pytest.raises(AssertionError):
        make(-1)

    report = prove_alone(make)

    assert [c.name for c in report.failures] == ["Outer is valid: Inner is valid: self.n >= 0"]
    assert report.failures[0].status is Status.REFUTED


@pytest.mark.parametrize(
    "source",
    [
        "def f(n: int) -> Outer:\n    return Outer(n if n > 0 else 0)",
        "def f(a: Outer) -> Inner:\n    return Inner(a.n)",  # an existing Outer passed its asserts
    ],
)
def test_a_valid_constructor_inside_an_assert_is_proved(
    make_module: MakeModule, source: str
) -> None:
    f = make_module(HEADER + INNER + source).f
    report = prove_alone(f)
    assert report.ok, report


def test_an_assumption_is_also_the_result(make_module: MakeModule) -> None:
    """The comparison of the results is always a goal. Without a goal, a case proves nothing."""
    source = """
@dataclass(frozen=True)
class Row:
    first: int
    second: int

    def __post_init__(self) -> None:
        assert self.first == self.second


def code(row: Row) -> int:
    return row.first


def model(row: Row) -> int:
    return row.second
"""
    module = make_module(HEADER + source)
    report = prove(module.code, module.model)
    assert report.ok
    assert [check.is_result for check in report.checks] == [True]


@pytest.mark.parametrize(
    ("source", "reason"),
    [
        (
            "def f(n: int) -> int:\n    result = helper(n)\n    helper = 3\n    return result",
            "local name",
        ),
        ("def f(helper: tuple[int, ...], n: int) -> int:\n    return helper(n)", "local name"),
        (
            "@dataclass(frozen=True)\nclass A:\n    n: int\n"
            "    def __post_init__(this) -> None:\n        assert self.n == self.n\n"
            "def f(n: int) -> A:\n    return A(n)",
            "must be `self`",
        ),
        (
            "def change(cls):\n    return cls\n"
            "@change\n@dataclass(frozen=True)\nclass A:\n    n: int\n"
            "def f(n: int) -> A:\n    return A(n)",
            "only the decorator @dataclass",
        ),
        (
            "@dataclass(frozen=True)\nclass A:\n    n: int\n"
            "A.__post_init__ = lambda self: helper('')\n"
            "def f(n: int) -> A:\n    return A(n)",
            "different class",
        ),
        (
            "@dataclass(frozen=True)\nclass A:\n    n: int\n"
            "    def __post_init__(self) -> None:\n        assert self.n\n"
            "def f(n: int) -> A:\n    return A(n)",
            "expected a bool",
        ),
    ],
)
def test_code_with_another_meaning_is_rejected(
    make_module: MakeModule, source: str, reason: str
) -> None:
    f = make_module(HEADER + source).f
    report = prove_alone(f)
    assert reason in (report.untranslatable or ""), report


def test_a_type_promise_inside_an_assert_is_not_assumed(make_module: MakeModule) -> None:
    module = make_module(
        HEADER
        + """
def left(price: int, paid: int) -> Nat:  # wrong: the result can be negative
    return price - paid

@dataclass(frozen=True)
class Bill:
    price: Nat
    paid: Nat

    def __post_init__(self) -> None:
        assert left(self.price, self.paid) == self.price - self.paid

def model(bill: Bill) -> int:
    return bill.price - bill.paid if bill.price >= bill.paid else 0

def code(bill: Bill) -> int:
    return bill.price - bill.paid
"""
    )
    assert module.code(module.Bill(1, 2)) != module.model(module.Bill(1, 2))

    report = prove(module.code, module.model)

    assert [c.name for c in report.failures] == ["bill: left return type"]
    example = report.failures[0].example
    assert example.keys() == {"bill.paid", "bill.price"}
    assert int(example["bill.paid"]) > int(example["bill.price"])


def test_a_chained_comparison_stops_at_the_first_false_part(make_module: MakeModule) -> None:
    module = make_module(
        HEADER
        + INNER
        + """
@dataclass(frozen=True)
class Range:
    a: int
    b: int

    def __post_init__(self) -> None:
        assert not (0 < self.a < Inner(self.b).n) or self.a == self.a

def model(r: Range) -> int:
    return r.b if r.b >= 0 else 0

def code(r: Range) -> int:
    return r.b
"""
    )
    assert module.code(module.Range(0, -1)) != module.model(module.Range(0, -1))
    assert [c.status for c in prove(module.code, module.model).failures] == [Status.REFUTED]


@pytest.mark.parametrize(
    ("first", "later"),
    [("Inner(0)", "Free(x)"), ("0", "x > 0")],
)
def test_a_loop_total_keeps_its_type(make_module: MakeModule, first: str, later: str) -> None:
    source = f"""
@dataclass(frozen=True)
class Free:
    n: int

def f(xs: tuple[int, ...]) -> int:
    t = {first}
    for x in xs:
        t = {later}
    return 1
"""
    f = make_module(HEADER + INNER + source).f
    assert "changes the type of t" in (prove_alone(f).untranslatable or "")


@pytest.mark.parametrize(
    ("source", "reason"),
    [
        (  # the text loses its indentation if the function is read alone
            "def make():\n"
            "    def f(s: Literal['a\\n    b', 'a\\nb']) -> bool:\n"
            '        return s == """a\n    b"""\n'
            "    return f\n"
            "f = make()",
            "top level",
        ),
        (  # `check` is another function inside `make`
            "def check(n: int) -> bool:\n    return n == n\n"
            "def make():\n"
            "    def check(n: int) -> bool:\n        return n > 5\n"
            "    @dataclass(frozen=True)\n    class A:\n        n: int\n"
            "        def __post_init__(self) -> None:\n            assert check(self.n)\n"
            "    return A\n"
            "A = make()\n"
            "def f(n: int) -> A:\n    return A(n)",
            "`make()`: this type is not supported",
        ),
        (
            "class Meta(type):\n    def __call__(cls, n):\n        return super().__call__(n + 1)\n"
            "@dataclass(frozen=True)\nclass A(metaclass=Meta):\n    n: int\n"
            "def f(n: int) -> int:\n    return A(n).n",
            "metaclass",
        ),
        ("def f(n: int) -> int:\n    return n\n    yield", "nothing runs this line"),
        (  # the message of an `assert` is a part of the method too
            "@dataclass(frozen=True)\nclass A:\n    n: int\n"
            "    def __post_init__(self) -> None:\n        assert self.n >= 0, (yield 'negative')\n"
            "def f(a: A) -> int:\n    return a.n",
            "generator",
        ),
        (
            "@dataclass(frozen=True)\nclass A:\n    n: int\n"
            "    def __post_init__(self) -> None:\n"
            "        assert helper(self.n) > self.n, (helper := 'failed')\n"
            "def f(n: int) -> A:\n    return A(n)",
            "local name",
        ),
        (
            "@dataclass(frozen=True)\nclass _:\n    __x: int\n    _A__x: int\n"
            "@dataclass(frozen=True)\nclass A:\n    data: _\n"
            "    def __post_init__(self) -> None:\n        assert self.data.__x >= 0\n"
            "def f(a: A) -> int:\n    return a.data.__x",
            "private name",
        ),
        (
            "def __check(n: int) -> bool:\n    return n == n\n"
            "@dataclass(frozen=True)\nclass A:\n    n: int\n"
            "    def __post_init__(self) -> None:\n        assert __check(self.n)\n"
            "def f(n: int) -> A:\n    return A(n)",
            "private name",
        ),
        (
            "def f(n: int) -> int:\n    return n\n"
            "f.__code__ = f.__code__.replace(co_consts=(None, 7), co_name='f')",
            "different code",
        ),
        ("def f(s: Annotated[Literal['a', 'b'], Ge(1)]) -> int:\n    return 1", "only an int"),
        (
            "@dataclass(frozen=True)\nclass A:\n    n: int\n"
            "    def __post_init__(self) -> None:\n        assert A(self.n).n == 0\n"
            "def f(n: int) -> A:\n    return A(n)",
            "uses itself",
        ),
    ],
)
def test_python_must_run_the_code_that_is_proved(
    make_module: MakeModule, source: str, reason: str
) -> None:
    f = make_module(HEADER + source).f
    report = prove_alone(f)
    assert reason in (report.untranslatable or ""), report


@pytest.mark.parametrize("message", ["'negative'", "f'{self.n} is negative'"])
def test_a_plain_message_is_allowed(make_module: MakeModule, message: str) -> None:
    f = make_module(
        HEADER + "@dataclass(frozen=True)\nclass A:\n    n: int\n"
        f"    def __post_init__(self) -> None:\n        assert self.n >= 0, {message}\n"
        "def f(a: A) -> int:\n    return max(a.n, 0)\n"
    ).f
    assert prove_alone(f).ok


@pytest.mark.parametrize(("option", "proved"), [("-B", True), ("-O", False), ("-OO", False)])
def test_asserts_are_assumed_only_if_python_runs_them(
    tmp_path: Path, option: str, proved: bool
) -> None:
    (tmp_path / "program.py").write_text(
        HEADER
        + INNER
        + """
def model(a: Inner) -> int:
    return max(a.n, 0)

def code(a: Inner) -> int:
    return a.n

if __name__ == "__main__":
    import program
    from pyfv import prove
    report = prove(program.code, program.model)
    print(report.ok, report.untranslatable)
"""
    )
    command = [sys.executable, option, "program.py"]
    run = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True, check=True)
    assert run.stdout.startswith(str(proved))
    assert ("removes `assert`" in run.stdout) is not proved


@pytest.mark.parametrize("name", ["__class__", "__dict__", "__weakref__", "__doc__", "mro"])
@pytest.mark.parametrize("call", ["A(n)", "A()"])
def test_a_field_name_that_python_uses_is_rejected(
    make_module: MakeModule, name: str, call: str
) -> None:
    f = make_module(
        HEADER + f"@dataclass(frozen=True)\nclass A:\n    {name}: int\n"
        f"def f(n: int) -> int:\n    return {call}.{name}\n"
    ).f
    assert f"already uses the field name {name}" in (prove_alone(f).untranslatable or "")


@pytest.mark.parametrize("kind", ["InitVar", "ClassVar", "KW_ONLY"])
@pytest.mark.parametrize("annotation", ["KIND[int]", "'KIND if False else int'"])
def test_a_name_that_is_not_a_field_is_rejected(
    make_module: MakeModule, kind: str, annotation: str
) -> None:
    if "[" in annotation and kind == "KW_ONLY":
        annotation = "KIND"
    f = make_module(
        "from dataclasses import KW_ONLY, InitVar\nfrom typing import ClassVar\n"
        + HEADER
        + f"@dataclass(frozen=True)\nclass A:\n    n: {annotation.replace('KIND', kind)}\n"
        "def f(n: int) -> int:\n    return A(n).n\n"
    ).f
    with pytest.raises((AttributeError, TypeError)):
        f(1)
    assert prove_alone(f).untranslatable


PLAIN = (
    HEADER + "@dataclass(frozen=True)\nclass A:\n    n: int\n\n"
    "    def __post_init__(self) -> None:\n        assert self.n >= 0\n\n"
    "def f(n: int) -> int:\n    return A(n if n > 0 else 0).n\n\n"
    "def m(n: int) -> int:\n    return n if n > 0 else 0\n\n"
)


@pytest.mark.parametrize(
    "change",
    [
        "A.n = property(lambda self: 7, lambda self, n: None)",
        "A.__init__ = lambda self, n: object.__setattr__(self, 'n', 7)",
        "get = object.__getattribute__\n"
        "A.__getattribute__ = lambda self, name: 7 if name == 'n' else get(self, name)",
        "A.__post_init__ = lambda self: object.__setattr__(self, 'n', 7)",
        "def change(new: object) -> None:\n    setattr(A, 'n', new)\n\n"
        "change(property(lambda self: 7, lambda self, n: None))",
    ],
)
def test_a_changed_class_is_rejected(make_module: MakeModule, change: str) -> None:
    module = make_module(PLAIN)
    assert module.f(3) == 3
    assert prove(module.m, module.f).ok
    changed = make_module(PLAIN + change)
    assert changed.f(3) == 7
    assert "different class" in (prove(changed.m, changed.f).untranslatable or "")


@pytest.mark.parametrize("name", ["self", "cls", "object", "type", "_A__n"])
def test_a_normal_field_name_is_allowed(make_module: MakeModule, name: str) -> None:
    f = make_module(
        HEADER + f"@dataclass(frozen=True)\nclass A:\n    {name}: int\n"
        f"def f(n: int) -> int:\n    return A(n).{name}\n"
    ).f
    assert f(3) == 3
    assert prove_alone(f).ok


def test_two_classes_with_one_name_use_the_right_source(make_module: MakeModule) -> None:
    source = "if CHOICE:\n" + "else:\n".join(
        "    @dataclass(frozen=True)\n    class A:\n        n: int\n"
        f"        def __post_init__(self) -> None:\n            assert {rule}\n"
        for rule in ("self.n > 5", "self.n == self.n")
    )
    for choice in ("True", "False"):
        module = make_module(
            HEADER + source.replace("CHOICE", choice) + "def f(n: int) -> A:\n    return A(n)"
        )
        accepted = prove_alone(module.f).ok
        assert not (accepted and choice == "True")


BIG = "def big(n: int) -> int:\n    return 0 if n > 9 else n\n"


@pytest.mark.parametrize(
    "body",
    [
        "    if n > 9:\n        return 0\n        global t\n    t = n\n",
        "    if n > 9:\n        return 0\n    else:\n        return n\n    global t\n    t = n\n",
        "    if n > 9:\n        if n > 99:\n            return 1\n        else:\n"
        "            return 0\n        global t\n    t = n\n",
    ],
)
def test_a_line_that_never_runs_can_change_the_function(make_module: MakeModule, body: str) -> None:
    """Another function can change `t`, if it is global. The translation did not read this line."""
    module = make_module(f"{HEADER}{BIG}\ndef code(n: int) -> int:\n{body}    return t\n")
    report = prove(module.code, module.big)
    assert "nothing runs this line" in (report.untranslatable or ""), report


def test_equality_must_compare_the_fields(make_module: MakeModule) -> None:
    """With `eq=False`, the results of the code and the model are never equal in Python."""
    source = "@dataclass(frozen=True, eq=False)\nclass A:\n    n: int\n\n"
    module = make_module(f"{HEADER}{source}def f(n: int) -> A:\n    return A(n)\n")
    assert module.f(1) != module.f(1)
    assert "eq=False" in (prove_alone(module.f).untranslatable or "")


WORDS = "store select concat ite xor is_int to_int bag tuple par abs mod div match exists let _"


@pytest.mark.parametrize("name", WORDS.split())
def test_a_name_can_be_a_word_of_the_solvers(make_module: MakeModule, name: str) -> None:
    source = f"def f({name}: int) -> int:\n    return {name} if {name} > 0 else 0\n"
    module = make_module(f"{source}\ndef g({name}: int) -> int:\n    return max({name}, 0)\n")
    assert prove(module.f, module.g).ok
    module = make_module(f"{source}\ndef g({name}: int) -> int:\n    return {name}\n")
    (failure,) = prove(module.f, module.g).failures
    assert list(failure.example) == [name]
    assert failure.status is Status.REFUTED
    assert len(set(failure.answers.values())) == 1


def test_z3_must_find_a_value_for_the_types(make_module: MakeModule) -> None:
    """No natural numbers have this property, and z3 does not find an answer for it."""
    module = make_module(
        f"{HEADER}@dataclass(frozen=True)\nclass A:\n    a: int\n    b: int\n    c: int\n\n"
        "    def __post_init__(self) -> None:\n"
        "        assert self.a > 0 and self.b > 0 and self.c > 0\n"
        "        assert self.a * self.a * self.a + self.b * self.b * self.b "
        "== self.c * self.c * self.c\n\ndef f(x: A) -> int:\n    return 1\n"
    )
    assert "cannot find a value" in (prove_alone(module.f).untranslatable or "")


def test_a_rule_needs_a_parameter(make_module: MakeModule) -> None:
    module = make_module(
        "def f(n: int) -> int:\n    return n\n\ndef r() -> bool:\n    return 1 < 2\n"
    )
    assert "needs a parameter" in (prove_alone(module.f, module.r).untranslatable or "")


RULES = """
from dataclasses import dataclass
from typing import Annotated, Literal
from annotated_types import Ge

type Nat = Annotated[int, Ge(0)]

@dataclass(frozen=True)
class Bill:
    price: int
    kind: str_kind

    def __post_init__(self) -> None:
        assert self.price >= 0 or self.kind == "refund"

def charge(n: int, free: bool, first: Nat) -> Bill:
    return Bill(0 if free else max(n, first), "normal")
""".replace("str_kind", 'Literal["normal", "refund"]')


@pytest.mark.parametrize(
    ("rule", "is_valid"),
    [
        ("result: Bill, n: int) -> bool: return result.price >= 0", True),
        ("result: Bill, first: Nat) -> bool: return result.price >= 0 and first >= 0", True),
        ("result: Bill, n: Nat) -> bool: return result.price >= 0", False),
        ("result: Bill, first: Annotated[int, Ge(1)]) -> bool: return result.price >= 0", False),
        ("result: Bill, free: int) -> bool: return result.price >= 0", False),
        ("result: int) -> bool: return True", False),
    ],
)
def test_the_arguments_of_a_rule_must_be_valid(
    make_module: MakeModule, rule: str, is_valid: bool
) -> None:
    program = make_module(f"{RULES}\ndef rule({rule}\n")
    assert prove_alone(program.charge, program.rule).ok is is_valid


ITSELF = {
    "a field": ("t: 'T'", "return 1"),
    "a function": ("n: int", "return code(t)"),
    "an assert": (
        "n: int\n\n    def __post_init__(self) -> None:\n        assert T(1).n > 0",
        "return 1",
    ),
}


@pytest.mark.parametrize(("body", "result"), ITSELF.values(), ids=ITSELF)
def test_a_program_that_uses_itself(make_module: MakeModule, body: str, result: str) -> None:
    program = make_module(f"""
from dataclasses import dataclass

@dataclass(frozen=True)
class T:
    {body}

def code(t: T) -> int:
    {result}
""")
    reason = prove_alone(program.code).untranslatable
    assert reason is not None and ("itself" in reason or "recursive" in reason)


def test_a_limit_that_has_its_value_later(make_module: MakeModule) -> None:
    """Python 3.14 accepts this without quotes. Older versions need the quotes."""
    quote = "" if sys.version_info >= (3, 14) else "'"
    program = make_module(
        f"""
from dataclasses import dataclass
from typing import Annotated
from annotated_types import Le

@dataclass(frozen=True)
class Small:
    n: {quote}Annotated[int, Le(MAX)]{quote}

def code(small: Small) -> int:
    return min(small.n, MAXIMUM)

def model(small: Small) -> int:
    return small.n

MAX = 5
""".replace("MAXIMUM", "5")
    )
    assert prove(program.code, program.model).ok


@pytest.mark.parametrize("is_known", [True, False])
def test_a_subclass_can_break_the_rules_of_its_class(
    make_module: MakeModule, is_known: bool
) -> None:
    """Its objects are valid values for the type, but they do not run the `assert`."""
    subclass = """
@dataclass(frozen=True, slots=True)
class Special(Inner):
    fee: int

    def __post_init__(self) -> None:
        assert self.fee >= 0
"""
    program = make_module(
        HEADER
        + INNER
        + (subclass if is_known else "")
        + """
def model(a: Inner) -> int:
    return max(a.n, 0)

def code(a: Inner) -> int:
    return a.n
"""
    )
    report = prove(program.code, program.model)
    assert report.ok == (not is_known)
    if is_known:
        assert program.code(program.Special(-1, 5)) != program.model(program.Special(-1, 5))
        assert report.untranslatable == "Inner has the subclass Special, which can break its rules"


AMOUNT = """
from dataclasses import dataclass
from typing import Annotated, get_type_hints
from annotated_types import Ge

@dataclass(frozen=True)
class Amount:
    n: Annotated[int, Ge(0)]

{change}

def code(a: Amount) -> int:
    return a.n

def model(a: Amount) -> int:
    return max(a.n, 0)
"""


@pytest.mark.parametrize("future", ["", "from __future__ import annotations\n"])
@pytest.mark.parametrize(
    ("change", "is_correct"),
    [
        ("", True),
        ("get_type_hints(Amount), get_type_hints(Amount.__init__)", True),
        ("Amount.__annotations__ = get_type_hints(Amount, include_extras=True)", True),
        ("Amount.__annotations__ = get_type_hints(Amount)", False),
        ("Amount.__annotations__['n'] = int", False),
        ("Amount.__annotations__['m'] = int", False),
        ("Amount.__annotations__ = {}", False),
        ("Amount.__init__.__annotations__ = {'n': int, 'return': None}", False),
        ("Amount.__init__.__annotations__['n'] = int", False),
        ("Amount.__init__.__annotations__['return'] = int", False),
        ("Amount.__dataclass_fields__['n'].type = int", False),
    ],
)
def test_each_place_with_the_types_of_a_class_agrees(
    make_module: MakeModule, change: str, is_correct: bool, future: str
) -> None:
    """A library for data validation can read the types from each of these places."""
    program = make_module(future + AMOUNT.format(change=change))
    assert (program.code(program.Amount(-5)), program.model(program.Amount(-5))) == (-5, 0)
    report = prove(program.code, program.model)
    assert report.ok == is_correct, report
    assert is_correct or report.untranslatable, report


@pytest.mark.skipif(sys.version_info < (3, 14), reason="Python has no such function")
@pytest.mark.parametrize(
    "change",
    [
        "Amount.__annotate__ = lambda _: {'n': int}",
        "Amount.__annotate__.__closure__[0].cell_contents['Annotated'] = dict",
        "Amount.__init__.__annotate__ = lambda _: {'n': int, 'return': None}",
        "Amount.__init__.__annotate__.__closure__[1].cell_contents.clear()",
    ],
)
def test_the_functions_that_compute_the_types_of_a_class(
    make_module: MakeModule, change: str
) -> None:
    program = make_module(AMOUNT.format(change=change))
    assert prove(program.code, program.model).untranslatable


@pytest.mark.parametrize("future", ["", "from __future__ import annotations\n"])
@pytest.mark.parametrize(
    "change",
    [
        "{}.__wrapped__ = get_type_hints",
        "{}.__no_type_check__ = True",
        "{}.__signature__ = 5",
        "{}.__type_params__ = (TypeVar('Amount'),)",
    ],
)
@pytest.mark.parametrize("target", ["code", "Amount.__init__"])
def test_an_attribute_that_changes_the_types_of_a_function(
    make_module: MakeModule, change: str, target: str, future: str
) -> None:
    line = f"from typing import TypeVar\n{change.format(target)}"
    text = AMOUNT.format(change="") + (line if target == "code" else "")
    program = make_module(future + (text if target == "code" else AMOUNT.format(change=line)))
    assert prove(program.code, program.model).untranslatable
