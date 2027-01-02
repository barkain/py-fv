"""After an `if`, all paths that continue become one path. Nothing may get lost there."""

import itertools
import re
from collections.abc import Callable, Iterator
from contextlib import nullcontext
from types import ModuleType
from typing import Any

import pytest
import z3
from conftest import MakeModule
from random_programs import Programs

from pyfv import isolation, prove
from pyfv.isolation import Untranslatable, one_proof, state
from pyfv.translate import Translator

START = """
from dataclasses import dataclass
from typing import Annotated, Literal

from annotated_types import Ge

type Nat = Annotated[int, Ge(0)]
LOSS = -3

@dataclass(frozen=True)
class Low:
    n: int

    def __post_init__(self) -> None:
        assert self.n <= 2

@dataclass(frozen=True)
class High:
    n: int

    def __post_init__(self) -> None:
        assert self.n >= 0

def half(a: Nat) -> int:
    return a // 2

def less(a: int) -> Nat:
    return a - 1
"""
# Python does not check a type annotation. So the real run uses these functions.
CHECKED = START.replace("    return a // 2", "    assert a >= 0\n    return a // 2").replace(
    "    return a - 1", "    assert a >= 1\n    return a - 1"
)
NUMBERS = (-2, 0, 1, 3)
GROUPS, SIZE = 12, 25


class Paths(Programs):
    """Writes functions with many different paths."""

    def __init__(self, seed: int) -> None:
        super().__init__(seed)
        self.helpers = ["half", "less"]
        self.classes = ["Low", "High"]
        self.targets = ["y", "t", "u"]

    def body(self, known: list[str], depth: int, stop: str) -> tuple[list[str], bool]:
        """Return some statements, and if they stop each path. `known` gets the new names."""
        lines: list[str] = []
        for _ in range(self.random.randint(1, 4)):
            kind = self.pick("set", "set", "add", "record", "if", "if", "if", "stop", "pass")
            if kind == "if" and depth:
                then, els = known[:], known[:]
                first, is_end = self.body(then, depth - 1, stop)
                lines += [f"if {self.truth(known, 1)}:", *indented(first)]
                if self.random.random() < 0.6:
                    second, is_other_end = self.body(els, depth - 1, stop)
                    lines += ["else:", *indented(second)]
                    if is_end and is_other_end:
                        return lines, True
                # Sometimes this name has no value on one path. Then a use of it is an error.
                is_risky = self.random.random() < 0.05
                sure = then if is_risky and not is_end else [n for n in then if n in els]
                known[:] = list(dict.fromkeys([*known, *sure]))
            elif kind == "stop" and self.random.random() < 0.4:
                return [*lines, stop.format(self.number(known, 1))], True
            elif kind == "record":
                lines.append(f"r = {self.pick('Low', 'High')}({self.number(known, 1)})")
                known += [] if "r.n" in known else ["r.n"]
            elif kind == "add":
                lines.append(f"y {self.pick('+=', '-=')} {self.number(known, 1)}")
            elif kind == "set":
                name = self.pick(*self.targets)
                lines.append(f"{name} = {self.number(known)}")
                known += [] if name in known else [name]
            else:
                lines.append("pass")
        return lines, False


def indented(lines: list[str]) -> list[str]:
    return [f"    {line}" for line in lines]


def straight(seed: int) -> str:
    programs, known = Paths(seed), ["a", "b", "y"]
    lines, is_end = programs.body(known, 3, "return {}")
    lines += [] if is_end else [f"return {programs.number(known)}"]
    return "\n".join(["def f(a: int, b: int) -> Nat:", *indented(["y = 0", *lines])])


def loop(seed: int) -> str:
    programs = Paths(seed)
    known, usual = ["a", "y", "t"], programs.targets
    programs.targets = [*usual * 4, "items"]  # sometimes the loop gets a number
    before, _ = programs.body(known, 2, "y = {}")
    programs.targets = usual
    lines, _ = programs.body([*(name for name in known if name != "items"), "item"], 2, "continue")
    body = ["y = 0", "t = a", *before, "for item in items:", *indented(lines), "return y + t"]
    return "\n".join(["def f(a: int, items: tuple[int, ...]) -> int:", *indented(body)])


def run_python(function: Callable[..., Any], arguments: tuple[Any, ...], *, is_nat: bool) -> Any:
    """Return the result, or the class of the error. A wrong type of the result is an error too."""
    try:
        result = function(*arguments)
        assert result >= 0 or not is_nat
        return result
    except (AssertionError, UnboundLocalError, TypeError) as error:
        return type(error)


def translated(function: Callable[..., Any], items: int | None) -> tuple[list[Any], Any, Any]:
    """Return the inputs, the result and the condition that all goals hold."""
    translator = Translator()
    a, *others = inputs = [z3.Int(f"input{i}", state()) for i in range(1 + (items or 0))]
    if items is None:
        b = z3.Int("b", state())
        inputs, result = [a, b], translator.call(function, {"a": a, "b": b})
    else:
        loop = translator.split_loop(function, {"a": a})
        assert loop is not None
        totals = loop.start
        for item in others:
            totals = loop.step(totals, item)
        result = loop.finish(totals)
    return inputs, result, z3.And(*[goal.formula for goal in translator.goals], state())


def differences(program: ModuleType, real: ModuleType, is_loop: bool) -> Iterator[str]:
    """Compare the translation with Python. A false goal must mean an error in Python."""
    with one_proof():
        for items in (0, 1, 2) if is_loop else (None,):
            inputs, result, is_valid = translated(program.f, items)
            for numbers in itertools.product(NUMBERS, repeat=len(inputs)):
                values = [(x, z3.IntVal(n, state())) for x, n in zip(inputs, numbers, strict=True)]
                given = (numbers[0], numbers[1:]) if is_loop else numbers
                expected = run_python(real.f, given, is_nat=not is_loop)
                found: Any = AssertionError
                if z3.is_true(z3.simplify(z3.substitute(is_valid, *values))):
                    found = z3.simplify(z3.substitute(result, *values)).as_long()
                if type(found) is not type(expected) or found != expected:
                    yield f"{given}: Python {expected}, translation {found}"


@pytest.mark.parametrize("write", [straight, loop])
@pytest.mark.parametrize("group", range(GROUPS))
def test_all_paths_match_python(
    make_module: MakeModule,
    monkeypatch: pytest.MonkeyPatch,
    write: Callable[[int], str],
    group: int,
) -> None:
    monkeypatch.setattr(isolation, "guard", nullcontext)  # this test runs the program too
    compared = 0
    for seed in range(group * SIZE, (group + 1) * SIZE):
        source = write(seed)
        program, real = make_module(START + source), make_module(CHECKED + source)
        try:
            wrong = next(differences(program, real, write is loop), None)
        except Untranslatable:
            continue
        compared += 1
        assert wrong is None, f"seed {seed}, {wrong}\n{source}"
    assert compared > SIZE // 2, "too many programs were not translatable"


def ifs(count: int, limit: str) -> str:
    steps = "".join(f"    if x {limit.format(i)}:\n        y += {i}\n" for i in range(count))
    return f"def f(x: int) -> int:\n    y = 0\n{steps}    return y\n"


def test_many_independent_ifs(make_module: MakeModule) -> None:
    """Separate paths would need 2**60 times the work of one path."""
    code = make_module(ifs(60, "> {}")).f
    report = prove(code, make_module(ifs(60, "- 1 >= {}")).f)
    assert (report.verdict, len(report.checks)) == ("PROVED", 1)
    wrong = make_module(ifs(60, "> {}").replace("x > 41", "x >= 41")).f
    assert prove(wrong, make_module(ifs(60, "- 1 >= {}")).f).verdict == "FAILED"


HELPERS = "def g0(x: int) -> int:\n    return x\n"
HELPERS += "".join(
    f"def g{i}(x: int) -> int:\n    return g{i - 1}(x) + g{i - 1}(x)\n" for i in range(1, 41)
)


def test_the_work_has_a_limit(make_module: MakeModule, monkeypatch: pytest.MonkeyPatch) -> None:
    """Each level of these helpers makes the work two times larger."""
    monkeypatch.setattr(isolation, "MOST_STEPS", 1_000)
    small = make_module(f"{HELPERS}def f(x: int) -> int:\n    return g5(x)\n").f
    large = make_module(f"{HELPERS}def f(x: int) -> int:\n    return g40(x)\n").f
    model = make_module("def f(x: int) -> int:\n    return x * 32\n").f
    with one_proof():  # one process can prove many cases, and each case has its own limit
        for _ in range(4):
            assert prove(small, model).ok
        assert "more than 1,000 steps" in str(prove(large, model).untranslatable)
        assert prove(small, model).ok


def test_the_facts_of_a_goal_count_too(
    make_module: MakeModule, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each goal contains the goals before it. So 100 goals contain 5,000 of them."""
    monkeypatch.setattr(isolation, "MOST_STEPS", 3_000)
    calls = "".join(f"    y += less(x + {i})\n" for i in range(100))
    text = START + "\ndef f(x: Nat) -> int:\n    y = 0\n" + calls + "    return y\n"
    report = prove(make_module(text).f, make_module(text).f)
    assert "more than 3,000 steps" in str(report.untranslatable)


def test_the_fields_count_too(make_module: MakeModule, monkeypatch: pytest.MonkeyPatch) -> None:
    """Each level has two objects of the level below. So ten levels have 1,024 numbers."""
    monkeypatch.setattr(isolation, "MOST_STEPS", 1_000)
    level = "@dataclass(frozen=True)\nclass Level{}:\n    left: {}\n    right: {}\n\n"
    names = ["int", *(f"Level{i}" for i in range(1, 15))]
    levels = "".join(level.format(i, names[i - 1], names[i - 1]) for i in range(1, 15))
    for number, is_allowed in ((5, True), (14, False)):
        both = "".join(f"def {f}(x: Level{number}) -> int:\n    return 1\n" for f in "fg")
        module = make_module(f"{START}\n{levels}{both}")
        report = prove(module.f, module.g)
        assert (report.untranslatable is None) is is_allowed


def test_the_fields_of_a_new_object_count_too(
    make_module: MakeModule, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Python makes only 14 objects, but the last one contains 2**14 numbers."""
    monkeypatch.setattr(isolation, "MOST_STEPS", 1_000)
    level = "@dataclass(frozen=True)\nclass Level{0}:\n    left: {1}\n    right: {1}\n\n"
    names = ["int", *(f"Level{i}" for i in range(1, 15))]
    levels = "".join(level.format(i, names[i - 1]) for i in range(1, 15))
    for number, is_allowed in ((5, True), (14, False)):
        calls = "".join(f"    t{i} = Level{i}(t{i - 1}, t{i - 1})\n" for i in range(1, number + 1))
        code = f"def f(x: int) -> int:\n    t0 = x\n{calls}    return t{number}{'.left' * number}\n"
        module = make_module(f"{START}\n{levels}{code}\ndef g(x: int) -> int:\n    return x\n")
        report = prove(module.f, module.g)
        assert (report.verdict == "PROVED") is is_allowed
        assert (report.untranslatable is None) is is_allowed


def verdict(make_module: MakeModule, code: str, model: str) -> str:
    """Compare two bodies of `f`."""
    head = START + "\ndef f(x: int, xs: tuple[int, ...]) -> int:\n"
    both = [make_module(head + "\n".join(indented(text.splitlines()))).f for text in (code, model)]
    report = prove(*both)
    return report.verdict if report.untranslatable is None else report.untranslatable


INNER = "    if x > 5:\n        return x\n    y = 0\n"


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        # Two classes need two paths.
        ("if x > 0:\n    r = High(x)\nelse:\n    r = Low(x)\nreturn r.n", "PROVED"),
        ("if x > 0:\n    r = High(x)\nelse:\n    r = Low(x)\nreturn r.n + 1", "FAILED"),
        # A name with a value on only one path, and no use of it later.
        ("if x > 0:\n    t = x\nelse:\n    t = x + 1\n    u = 1\n    t -= u\nreturn t", "PROVED"),
        ("if x > 0:\n    t = x\nreturn t", "`t`: this name has no value on one path"),
        ("if x > 0:\n    t = x\nif x > 0:\n    t = x\nreturn t", "has no value on one path"),
        ("if x > 0:\n    t = x\nt = x\nreturn t", "PROVED"),
        ("if x > 0:\n    min = 1\nreturn min(x, x)", "this calls a local name"),
        # An inner path stops, so the others do not contain each input.
        ("if x > 0:\n" + INNER + "else:\n    y = 0\nreturn x + y", "PROVED"),
        ("y = 1\nif x > 0:\n" + INNER + "return x + y", "FAILED"),
        ("y = 1\nif x > 0:\n" + INNER + "else:\n    y = 0\nreturn x + y", "PROVED"),
    ],
)
def test_the_paths_after_an_if(make_module: MakeModule, code: str, expected: str) -> None:
    assert expected in verdict(make_module, code, "return x")


DIVISOR = "d = 5\nif x > 0:\n    d = 2\n    if x > 9:\n        d = 1\nelif x < -9:\n    d = {}\n"


@pytest.mark.parametrize(
    ("result", "expected_result"), [("x // d", "x // {0}"), ("x % d", "x - x // {0} * {0}")]
)
@pytest.mark.parametrize(
    ("last", "model", "expected"),
    [
        ("3", "3", "PROVED"),
        ("3", "4", "FAILED"),
        ("0", "3", "the divisor must be a positive constant"),
        ("LOSS", "3", "the divisor must be a positive constant"),
        ("x", "3", "the divisor must be a positive constant"),
    ],
)
def test_each_path_has_its_own_divisor(
    make_module: MakeModule, result: str, expected_result: str, last: str, model: str, expected: str
) -> None:
    parts = [expected_result.format(d) for d in (1, 2, model, 5)]
    by_hand = "return {} if x > 9 else {} if x > 0 else {} if x < -9 else {}".format(*parts)
    assert expected in verdict(make_module, f"{DIVISOR.format(last)}return {result}", by_hand)


SUM = "for item in xs:\n    y += item\nreturn y"


@pytest.mark.parametrize(
    ("before", "expected"),
    [
        ("if x > 0:\n    y = x\nelse:\n    y = 0\n", "PROVED"),
        ("y = 0\nif x >= 0:\n    y = x\n", "PROVED"),
        ("if x > 0:\n    y = x\nelse:\n    y = 1\n", "FAILED"),
        ("if x < 0:\n    return 0\ny = x\n", "a path stops"),
        ("y = 0\nif x > 0:\n    r = High(x)\nelse:\n    r = Low(x)\n", "has two types"),
        # Python stops with an error at the loop, if `x` is positive.
        ("y = max(x, 0)\nif x > 0:\n    xs = 1\n", "a loop name is also used"),
        ("y = max(x, 0)\nif x > 0:\n    item = 1\n", "a loop name is also used"),
        ("if x >= 0:\n    y = x\n", "the loop totals differ"),
    ],
)
def test_an_if_before_a_loop(make_module: MakeModule, before: str, expected: str) -> None:
    assert expected in verdict(make_module, before + SUM, "y = max(x, 0)\n" + SUM)


@pytest.mark.parametrize(
    ("branch", "conditions"),
    [
        ("y = less(x)", ["0 < x"]),
        ("if x > 2:\n    y = less(x)", ["0 < x", "2 < x"]),
        ("if x > 2:\n    y = 2\ny = less(x)", ["0 < x"]),
        ("if x > 2:\n    return 0\ny = less(x)", ["0 < x", "Not(And(2 < x))"]),
    ],
)
def test_a_goal_of_a_branch_is_a_fact_later(
    make_module: MakeModule, branch: str, conditions: list[str]
) -> None:
    """It is true only for the inputs of this branch, so the fact contains the conditions."""
    inner = "\n".join(indented(branch.splitlines()))
    body = indented(f"y = 1\nif x > 0:\n{inner}\nreturn less(y + 1)".splitlines())
    function = make_module(START + "def f(x: int) -> Nat:\n" + "\n".join(body)).f
    with one_proof():
        translator, x = Translator(), z3.Int("x", state())
        translator.call(function, {"x": x})
        facts = [str(fact) for fact in translator.goals[-1].premises]
    # A solver cannot check this, because each of these conditions alone implies the claim.
    found = [fact for fact in facts if re.search(r"x - 1 >= 0\)*$", fact)]
    assert len(found) == 1, facts
    places = [found[0].find(condition) for condition in conditions]
    assert places == sorted(places) and -1 not in places, found
    assert found[0].count("<") == len(conditions), found
