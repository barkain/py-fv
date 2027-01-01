"""A value of the type `X | None`. A proof never ignores the case None."""

import itertools
import json
import random
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import z3
from conftest import MakeModule, prove_alone
from projects import edit, outcomes, pyfv, replayed, report_of, write_case

from pyfv import Report, Status, isolation, prove
from pyfv.annotations import optional
from pyfv.generator import GeneratorError, Plan, Row, smaller, weight
from pyfv.generator import generate as generate_inputs
from pyfv.isolation import Untranslatable, one_proof, state
from pyfv.outcome import check_outcome
from pyfv.plain import OutcomeError
from pyfv.proving import parameters_of
from pyfv.solve import readable
from pyfv.tla import generate
from pyfv.translate import Maybe, Translator, Value, fresh
from pyfv.witness import (
    Argument,
    Parameter,
    WitnessError,
    WitnessStatus,
    arguments_as_data,
    arguments_from,
    replacements,
)

START = """
from __future__ import annotations
import typing
from dataclasses import dataclass
from typing import Annotated, Literal, Optional, Union

from annotated_types import Ge, Gt, Le

type Amount = Annotated[int, Ge(0)]
type Limit = Amount | None
Old = int | None


@dataclass(frozen=True)
class Job:
    left: int | None
    size: int


@dataclass(frozen=True)
class Window:
    start: int
    end: int | None

    def __post_init__(self) -> None:
        assert self.end is None or self.start <= self.end


"""


def check(make: MakeModule, signature: str, code: str, model: str) -> Report:
    """Compare two bodies. A body without `return` is one expression."""

    def function(name: str, body: str) -> str:
        lines = body.splitlines() if "return" in body else [f"return {body}"]
        return "\n".join([f"def {name}{signature}:", *(f"    {line}" for line in lines), "\n"])

    module = make(START + function("code", code) + function("model", model))
    return prove(module.code, module.model, timeout_ms=5_000)


def verdict(report: Report) -> str:
    return report.verdict if report.untranslatable is None else report.untranslatable


def failures(report: Report) -> dict[str, dict[str, str]]:
    assert all(check.status is Status.REFUTED for check in report.failures)
    return {check.name: check.example for check in report.failures}


# --- Types -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "tp",
    [
        "int | None",
        "None | int",
        "(int | None)",
        "Optional[int]",
        "typing.Optional[int]",
        "'int | None'",
        "int | None | None",
        "Limit",
        "Old",
        "Limit | None",
        "Annotated[int, Ge(0)] | None",
    ],
)
@pytest.mark.parametrize("is_later", [True, False])
def test_the_forms_of_the_type(make_module: MakeModule, tp: str, is_later: bool) -> None:
    """The types are texts for Python only with the first import."""
    body = f"(x: {tp}) -> int:\n    return 7 if x is None else x\n"
    wrong = f"(x: {tp}) -> int:\n    return 7 if x is None else x + 1\n"
    start = START if is_later else START.replace("from __future__ import annotations", "")
    module = make_module(start + f"def code{body}\n\ndef model{body}\n\ndef wrong{wrong}")
    assert prove(module.code, module.model).ok
    assert prove(module.wrong, module.model).verdict == "FAILED"


@pytest.mark.parametrize(
    ("tp", "reason"),
    [
        ("int | bool", "the only supported union is `X | None`"),
        ("int | bool | None", "the only supported union is `X | None`"),
        ("None", "this type is not supported"),
        ("None | None", "the only supported union is `X | None`"),
        ("Optional[None]", "this type is not supported"),
        ("Optional[int, bool]", "this type is not supported"),
        ("Union[int, None]", "not supported"),
        ("Literal['a', None]", "this type is not supported"),
        ("float | None", "not supported"),
        ("str | None", "not supported"),
        ("'int' | None", "cannot be a text"),
        ("tuple[int, ...] | None", "is not supported"),
        ("Annotated[int | None, Ge(0)]", "is not supported"),
        ("Annotated[int | None, 'seconds']", "this limit is not supported"),
    ],
)
def test_a_type_that_is_not_supported(make_module: MakeModule, tp: str, reason: str) -> None:
    text = f"(x: {tp}) -> int:\n    return 1\n"
    module = make_module(START + f"def code{text}\n\ndef model{text}")
    found = prove(module.code, module.model).untranslatable
    assert found
    assert reason in found


@pytest.mark.parametrize(
    "change",
    [
        "code.__annotations__['x'] = int",
        "code.__annotations__['x'] = Optional[bool]",
        "code.__annotations__['x'] = Optional[Annotated[int, Ge(0)]]",
        "code.__annotations__['x'] = Union[int, bool, None]",
        "code.__annotations__['x'] = Union[int, bool]",
        "code.__annotations__['x'] = None",
        "code.__annotations__['x'] = 'int'",
        "Job.__annotations__['left'] = int",
        "Job.__dataclass_fields__['left'].type = int",
    ],
)
def test_python_uses_another_type(make_module: MakeModule, change: str) -> None:
    functions = "".join(
        f"def {name}(x: int | None, job: Job) -> int:\n    return 1\n\n\n"
        for name in ("code", "model")
    )
    plain = START.replace("from __future__ import annotations", "")
    assert prove_module(make_module(plain + functions)) == "PROVED"
    found = prove_module(make_module(plain + functions + change + "\n"))
    assert "Python uses another type" in found or "Python stores a type" in found, found


def prove_module(module: ModuleType) -> str:
    return verdict(prove(module.code, module.model))


# --- The case None ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "code",
    [
        "0 if x is None else x + 1",
        "x + 1 if x is not None else 0",
        "if x is None:\n    return 0\nreturn x + 1",
        "if x is None:\n    x = -1\nreturn x + 1",
        "if x == None:\n    return 0\nreturn x + 1",
        "if x != None:\n    return x + 1\nreturn 0",
        "if x is not None and x > 5:\n    return x + 1\nreturn 0 if x is None else 1 + x",
        "if x is None or x == -1:\n    return 0\nreturn x + 1",
        "if not (x is None):\n    return x + 1\nreturn 0",
        "z = None if x is None else x > 5\nif not z is not None:\n    return 0\n"
        "return x + 1 if z else x + 1",
        "y = x\nif y is None:\n    return 0\nreturn x + 1",
        "if None is None and x is None:\n    return 0\nreturn x + 1",
        "y = None if x is None else x + 1\nreturn 0 if y is None else y",
        "y = None\nif x is not None:\n    y = x\nif y is None:\n    return 0\nreturn y + 1",
    ],
)
def test_code_that_handles_none(make_module: MakeModule, code: str) -> None:
    report = check(make_module, "(x: int | None) -> int", code, "0 if x is None else x + 1")
    assert report.ok, report.lines("f")


@pytest.mark.parametrize(
    ("code", "goal"),
    [
        ("x + 1", "`x` is not None"),
        ("x + 1 if x is None else 0", "`x` is not None"),
        ("1 if x < 5 else 0", "`x` is not None"),
        ("-x", "`x` is not None"),
        ("max(x, 0)", "`x` is not None"),
        ("x", "code return type is not None"),
        ("y = x\nreturn y * 2", "`y` is not None"),
        ("(x if x is not None and x > 0 else None) + 1", "is not None"),
    ],
)
def test_code_that_forgets_none(make_module: MakeModule, code: str, goal: str) -> None:
    """Python stops with an error, or returns None although the type does not permit it."""
    found = failures(check(make_module, "(x: int | None) -> int", code, "0 if x is None else 0"))
    [example] = [example for name, example in found.items() if goal in name]
    assert example["x"] == "None" or goal == "is not None"


def test_a_model_that_forgets_none(make_module: MakeModule) -> None:
    report = check(make_module, "(x: int | None) -> int", "0 if x is None else x", "x")
    assert "model return type is not None" in failures(report)


@pytest.mark.parametrize(
    ("code", "reason"),
    [
        ("1 if x else 0", "compare it with None first"),
        ("1 if not x else 0", "compare it with None first"),
        ("0 if x and True else 1", "compare it with None first"),
        ("None + 1", "always None"),
        ("y = None\nreturn y + 1", "always None"),
        ("None", "always None"),
        ("1 if x is x else 0", "this comparison is not supported"),
        ("1 if x is not x else 0", "this comparison is not supported"),
        ("1 if x is True else 0", "this comparison is not supported"),
        ("1 if None is x else 0", "this comparison is not supported"),
        ("1 if x in (None, True) else 0", "not in the supported subset"),
        ("1 if x == 1 else 0", "these values cannot be compared"),
        ("return", "this statement is not supported here"),
        ("if x is None:\n    return 1", "a path ends without a return value"),
    ],
)
def test_code_that_is_not_supported(make_module: MakeModule, code: str, reason: str) -> None:
    body = code if "return" in code else f"return {code}"
    assert reason in verdict(check(make_module, "(x: bool | None) -> int", body, "1"))


def test_a_bool_after_the_comparison(make_module: MakeModule) -> None:
    signature = "(x: bool | None) -> bool"
    good = check(make_module, signature, "x is not None and x", "x == True")
    assert good.ok, good.lines("f")
    bad = check(make_module, signature, "x is None or x", "x == True")
    assert failures(bad) == {"result equals the model": {"x": "None"}}


def test_a_constant_that_is_none(make_module: MakeModule) -> None:
    text = """
MOST: int | None = {}


def code(x: int) -> int:
    first = x if MOST is None else min(x, MOST)
    return first if MOST is None or x < MOST else MOST


def model(x: int) -> int:
    return {}
"""
    for most, model in (("None", "x"), ("5", "min(x, 5)")):
        module = make_module(START + text.format(most, model))
        assert prove(module.code, module.model).ok
    changed = make_module(START + text.format("None", "x") + "\n\nexec('MOST = 0')\n")
    found = prove_module(changed)
    assert "Python uses another" in found


def test_none_is_not_zero(make_module: MakeModule) -> None:
    signature = "(x: int) -> int | None"
    assert check(make_module, signature, "x if x > 0 else None", "None if x <= 0 else x").ok
    for code in ("x if x > 0 else 0", "x", "None", "x if x > 1 else None"):
        found = failures(check(make_module, signature, code, "x if x > 0 else None"))
        assert found.keys() == {"result equals the model"}


def test_results_of_different_types(make_module: MakeModule) -> None:
    signature = "(x: int) -> int | None"
    for code in ("x > 0 if x > 1 else None", "True", "Job(None, 1)"):
        assert "does not match its type" in verdict(check(make_module, signature, code, "None"))


def test_the_limits_of_the_type(make_module: MakeModule) -> None:
    """The limits are true for each value, except None."""
    given = check(make_module, "(x: Limit) -> bool", "x is None or x >= 0", "True")
    assert given.ok
    good = check(make_module, "(x: int) -> Limit", "x if x >= 0 else None", "None if x < 0 else x")
    assert good.ok
    bad = check(make_module, "(x: int) -> Limit", "x if x > -5 else None", "None if x < 0 else x")
    assert "code return type" in failures(bad)


def test_a_type_without_values(make_module: MakeModule) -> None:
    tp = "Annotated[int, Ge(5), Le(1)] | None"
    report = check(make_module, f"(x: {tp}) -> int", "1 if x is None else 2", "1")
    assert verdict(report) == "no value satisfies the types of x, except None"


# --- Calls and objects -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("0 if x is None else plus(x)", "PROVED"),
        ("plus(x) if x is not None else 0", "PROVED"),
        ("or_zero(x)", "PROVED"),
        ("or_zero(None) if x is None else or_zero(x + 0)", "PROVED"),
        ("plus(x)", "FAILED"),
        ("0 if x is None else or_zero(None)", "FAILED"),
    ],
)
def test_a_call(make_module: MakeModule, code: str, expected: str) -> None:
    helpers = (
        "def plus(n: int) -> int:\n    return n + 1\n\n\n"
        "def or_zero(n: int | None) -> int:\n    return 0 if n is None else n + 1\n\n\n"
    )
    module = make_module(
        START
        + helpers
        + f"def code(x: int | None) -> int:\n    return {code}\n\n\n"
        + "def model(x: int | None) -> int:\n    return 0 if x is None else x + 1\n"
    )
    assert prove(module.code, module.model).verdict == expected


@pytest.mark.parametrize(
    ("code", "failed"),
    [
        (
            "if job is None or job.left is None:\n    return None\n"
            "return Job(job.left - 1, job.size)",
            set[str](),
        ),
        (
            "if job is None:\n    return None\nreturn Job(job.left - 1, job.size)",
            {"`job.left`", "result"},
        ),
        (
            "if job.left is None:\n    return None\nreturn Job(job.left - 1, job.size)",
            {"`job`", "result"},
        ),
        (
            "if job is None or job.left is None:\n    return None\nreturn Job(job.left, job.size)",
            {"result.left"},
        ),
        (
            "if job is None or job.left is None:\n    return None\nreturn Job(None, job.size)",
            {"result.left"},
        ),
        ("None", {"result"}),
        ("job", {"result", "result.left"}),
    ],
)
def test_an_object(make_module: MakeModule, code: str, failed: set[str]) -> None:
    model = "None if job is None or job.left is None else Job(job.left - 1, job.size)"
    found = failures(check(make_module, "(job: Job | None) -> Job | None", code, model))
    assert {name.split(" ")[0] for name in found} == failed


def test_the_fields_of_none(make_module: MakeModule) -> None:
    """The model returns None for a negative number, so its fields have no meaning there."""
    code = "if x < 0:\n    return None\nreturn Job(x, 0)"
    model = "None if x < 0 else Job(max(x, 0), 0)"
    assert check(make_module, "(x: int) -> Job | None", code, model).ok


def test_an_argument_that_is_never_none(make_module: MakeModule) -> None:
    """The solvers know that the value is not None, but the text does not compare it."""
    text = """
def is_large(x: int) -> bool | None:
    return None if x < 0 else x > 100


def tax(is_high: bool) -> int:
    return 2 if is_high else 1


def code(x: int) -> int:
    return tax(is_large(max(x, 0)))


def model(x: int) -> int:
    return 2 if x > 100 else 1
"""
    module = make_module(START + text)
    assert prove(module.code, module.model).ok


def test_a_field_that_cannot_be_none(make_module: MakeModule) -> None:
    signature = "(x: int | None) -> Job"
    found = failures(check(make_module, signature, "Job(x, x)", "Job(x, 0)"))
    assert "Job.size is not None" in found


def test_an_assert(make_module: MakeModule) -> None:
    signature = "(w: Window) -> bool"
    assert check(make_module, signature, "w.end is None or w.start <= w.end", "True").ok
    signature = "(w: Window | None, x: int | None) -> Window"
    model = "Window(5, None)"
    bad = failures(check(make_module, signature, "Window(5, x)", model))
    assert "Window is valid: self.end is None or self.start <= self.end" in bad
    good = check(make_module, signature, "Window(5, None if x is None else max(5, x))", model)
    assert "result.end equals the model" in failures(good)
    assert not any("valid" in name for name in failures(good))


def test_an_assert_that_forgets_none(make_module: MakeModule) -> None:
    text = """
@dataclass(frozen=True)
class Bad:
    end: int | None

    def __post_init__(self) -> None:
        assert self.end >= 0


def f(x: Bad) -> int:
    return 1
"""
    report = prove_alone(make_module(START + text).f)
    assert failures(report) == {"x: `self.end` is not None": {"x.end": "None"}}


def test_a_function_that_both_sides_use(make_module: MakeModule) -> None:
    """The type of the parameter calls it, and the code too."""
    text = """
def half(n: int) -> int:
    return n // 2


@dataclass(frozen=True)
class Pair:
    n: int
    half: int

    def __post_init__(self) -> None:
        assert self.half == half(self.n)


def code(x: {}) -> int:
    return 0 if x is None else half(x.n)


def model(x: {}) -> int:
    return 0 if x is None else x.half
"""
    for tp in ("Pair | None", "Optional[Pair]"):
        module = make_module(START + text.replace("{}", tp))
        report = prove(module.code, module.model)
        assert (report.ok, report.shared) == (True, (f"{module.__name__}.half",))


# --- Loops -----------------------------------------------------------------------------------

LOOP = "total = 0\nfor x in items:\n    {}\nreturn total"
ITEMS = "(items: tuple[int | None, ...]) -> int"


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("total += 0 if x is None else x", "PROVED"),
        ("if x is not None:\n        total += x", "PROVED"),
        ("if x is None:\n        continue\n    total = total + x", "PROVED"),
        ("total += x", "FAILED"),
        ("total += 1 if x is None else x", "FAILED"),
        ("total = x", "the loop changes the type of total"),
    ],
)
def test_the_items_of_a_loop(make_module: MakeModule, body: str, expected: str) -> None:
    model = LOOP.format("total += x if x is not None else 0")
    assert expected in verdict(check(make_module, ITEMS, LOOP.format(body), model))


def test_a_total_that_can_be_none(make_module: MakeModule) -> None:
    signature = "(items: tuple[int, ...]) -> int | None"
    text = "best = None\nfor x in items:\n    best = x\nreturn best"
    reason = "loop total best can be None, and this is not supported yet"
    assert verdict(check(make_module, signature, text, text)) == reason
    text = "job = Job(None, 0)\nfor x in items:\n    job = Job(x, 0)\nreturn job.left"
    reason = "loop total left can be None, and this is not supported yet"
    assert verdict(check(make_module, signature, text, text)) == reason


# --- Random functions ------------------------------------------------------------------------

VALUES = (None, -1, 0, 1, 2)
FUNCTIONS = 60


def random_body(source: random.Random) -> list[str]:
    """Write a function with the parameters `a` and `b`, which can be None, and `c`."""

    names = ["a", "b"]

    def number(depth: int) -> str:
        if depth == 0 or source.randrange(4) == 0:
            return source.choice([*names, *names, *names, "1", "2", "None"])
        x, y = number(depth - 1), number(depth - 1)
        forms = (f"({x} + {y})", f"max({x}, {y})", f"({x} if {condition(depth - 1)} else {y})")
        return source.choice([*forms, forms[-1]])

    def condition(depth: int) -> str:
        if depth == 0 or source.randrange(3) == 0:
            x = source.choice(names)
            tests = (f"{x} is None", f"{x} is not None", "c", f"{x} == None", f"{x} == b")
            return source.choice(tests)
        x, y = condition(depth - 1), condition(depth - 1)
        left, right = number(depth - 1), number(depth - 1)
        forms = (f"not {x}", f"({x} and {y})", f"({x} or {y})", f"{left} < {right}")
        return source.choice([*forms, f"({left} == {right})", f"({left} != {right})"])

    lines = [f"x = {number(1)}"]
    names.append("x")
    for _ in range(source.randint(1, 3)):
        way = f"return {number(2)}" if source.randrange(2) else f"x = {number(2)}"
        lines += [f"if {condition(2)}:", f"    {way}"]
        lines += ["else:", f"    x = {number(1)}"] if source.randrange(2) else []
    return [*lines, f"return {number(2)}"]


@pytest.mark.parametrize("seed", range(5))
def test_a_random_function(
    make_module: MakeModule, monkeypatch: pytest.MonkeyPatch, seed: int
) -> None:
    """For each input, either a goal is false and Python stops, or both results are equal."""
    monkeypatch.setattr(isolation, "guard", nullcontext)  # this test has code of its own
    source = random.Random(seed)
    names = [f"f{number}" for number in range(FUNCTIONS)]
    head = "def {}(a: int | None, b: int | None, c: bool) -> int | None:"
    module = make_module(
        "\n\n".join("\n    ".join([head.format(name), *random_body(source)]) for name in names)
    )
    numbers = {"translated": 0, "stopped": 0, "none": 0}
    for function in (getattr(module, name) for name in names):
        try:
            found = list(translated(function))
        except Untranslatable as error:
            assert "this value is always None" in str(error)
            continue
        numbers["translated"] += 1
        for arguments, is_correct, result in found:
            try:
                expected = function(*arguments)
            except TypeError:
                numbers["stopped"] += 1
                assert not is_correct, (function.__name__, arguments)
                continue
            numbers["none"] += expected is None
            assert is_correct, (function.__name__, arguments)
            assert (type(result), result) == (type(expected), expected), function.__name__
    assert numbers["translated"] > FUNCTIONS / 3  # the other ones use a value that is always None
    assert min(numbers["stopped"], numbers["none"]) > 30


def translated(function: Callable[..., Any]) -> Any:
    """Return each input, if all goals are true for it, and the result of the translation."""
    with one_proof():
        parameters, translator = parameters_of(function), Translator()
        types = {"a": optional(int), "b": optional(int), "c": bool}
        inputs: dict[str, Value] = {name: fresh(tp, name) for name, tp in types.items()}
        result = translator.call(function, inputs)
        assert isinstance(result, Maybe)
        claims = z3.And(z3.BoolVal(True, state()), *(goal.formula for goal in translator.goals))
        for arguments in itertools.product(VALUES, VALUES, (False, True)):
            pairs = [
                pair
                for parameter, value in zip(parameters, arguments, strict=True)
                for pair in replacements(parameter, value, state())
            ]

            def value_of(term: Any, pairs: Any = pairs) -> Any:
                return z3.simplify(z3.substitute(term, *pairs))

            is_correct = z3.is_true(value_of(claims))
            if z3.is_true(value_of(result.is_none)):
                yield arguments, is_correct, None
            else:
                assert result.value is not None
                number = value_of(result.value)
                yield arguments, is_correct, number.as_long() if z3.is_int_value(number) else ...


# --- Exact inputs, replay and generated tests ------------------------------------------------


def test_the_exact_input(make_module: MakeModule) -> None:
    signature = "(x: int | None, y: bool | None, z: Limit) -> int"
    report = check(make_module, signature, "1", "2 if x is None and y == True and z == 7 else 1")
    [failed] = report.failures
    assert failed.witness
    assert failed.witness.status is WitnessStatus.CANDIDATE
    found = [(each.name, each.value) for each in failed.witness.arguments]
    assert found == [("x", None), ("y", True), ("z", 7)]
    assert failed.example == {"x": "None", "y": "True", "z": "7"}


@pytest.mark.parametrize(
    ("example", "expected"),
    [
        ({"x": "3"}, {"x": "3"}),
        ({"x": "3", "x is None": "False"}, {"x": "3"}),
        ({"x": "3", "x is None": "True", "xy": "1"}, {"x": "None", "xy": "1"}),
        ({"x is None": "False"}, {"x is None": "False"}),
        ({"x is None": "True", "x.a": "1", "x.b is None": "True"}, {"x": "None"}),
        ({"x is None": "False", "x.a": "1", "x.b is None": "True"}, {"x.a": "1", "x.b": "None"}),
        ({"x is None": "False", "x.b is None": "False"}, {"x.b is None": "False"}),
        ({"loop item is None": "True", "loop item": "4"}, {"loop item": "None"}),
    ],
)
def test_an_example_for_a_person(example: dict[str, str], expected: dict[str, str]) -> None:
    assert readable(example) == expected


CODE = """
def f(limit: int | None, used: int) -> int | None:
    if limit is None:
        return used
    return limit - used if used <= limit else 0
"""
MODEL = """
def f(limit: int | None, used: int) -> int | None:
    if limit is None:
        return None
    return limit - used if used <= limit else 0
"""


def test_the_replay(tmp_path: Path) -> None:
    project = write_case(tmp_path / "project", CODE, MODEL)
    report = report_of(project)
    (tmp_path / "report.json").write_text(json.dumps(report))
    again = report_of(project, "--only", "f", "--replay", "report.json", "--save", "saved")
    [item] = replayed(again)["inputs"]
    assert item["arguments"][0] == {
        "name": "limit",
        "kind": "positional_or_keyword",
        "type": "None",
        "value": None,
    }
    assert item["model"] == {"returned": {"type": "None", "value": None}}
    assert (item["outcome"], item["confirms_goal"]) == ("different", True)
    assert outcomes(report_of(project, "--only", "f", "--replay", "saved")) == ["different"]
    text = pyfv(project, "--only", "f", "--replay", "saved").stdout
    assert "limit=None" in text
    assert "the model returns None" in text
    (project / "implementation.py").write_text(MODEL)
    assert outcomes(report_of(project, "--only", "f", "--replay", "saved")) == ["equal"]


def test_code_that_stops_with_none(tmp_path: Path) -> None:
    """This goal is not about the result. So the proof shows the input, but no replay uses it."""
    code = "def f(x: int | None) -> int:\n    return x + 1\n"
    model = "def f(x: int | None) -> int:\n    return 0 if x is None else x + 1\n"
    project = write_case(tmp_path / "project", code, model)
    (tmp_path / "report.json").write_text(json.dumps(report_of(project)))
    [item] = replayed(report_of(project, "--only", "f", "--replay", "report.json"))["inputs"]
    assert (item["goal"], item["outcome"]) == ("`x` is not None", "no input")


def test_the_complete_command(tmp_path: Path) -> None:
    project = write_case(tmp_path, MODEL.replace("limit is None", "limit == None"), MODEL)
    found = pyfv(project)
    assert (found.returncode, found.stdout.strip()) == (0, "f: PROVED (1/1 goals)")


def test_tla(make_module: MakeModule) -> None:
    module = make_module(
        START
        + "def parameter(x: int | None) -> int:\n    return 1\n\n\n"
        + "def result(x: int) -> int | None:\n    return None\n\n\n"
        + "def both(x: int) -> int:\n    y = None if x < 0 else x\n"
        + "    return 0 if y is None else y\n"
    )
    for target in (module.parameter, module.result, module.Job):
        with pytest.raises(Untranslatable, match="has no TLA"):
            generate("M", {"Op": target})
    assert "IF" in generate("M", {"Op": module.both}).text


WAY = "positional_or_keyword"
OPTIONAL = Parameter("x", "", WAY, "int", (("ge", 3),), none_symbol="")


def test_the_generated_inputs() -> None:
    parameters = (OPTIONAL, Parameter("flag", "", WAY, "bool", none_symbol=""))
    rows = [tuple(a.value for a in row) for row in generate_inputs(parameters, Plan()).rows]
    assert rows[:5] == [(None, None), (3, None), (4, None), (None, False), (None, True)]
    assert len({*rows}) == 1_000
    assert {flag for _, flag in rows} == {None, False, True}
    assert all(x is None or (type(x) is int and x >= 3) for x, _ in rows)
    number_of_none = sum(x is None for x, _ in rows)
    assert number_of_none == 3, "only three inputs have None for x"

    small = (Parameter("x", "", WAY, "int", (("gt", 0), ("lt", 3)), none_symbol=""),)
    sample = generate_inputs(small, Plan())
    assert [row[0].value for row in sample.rows] == [None, 1, 2]
    assert (sample.size, sample.has_all) == (3, True)
    size = (Parameter("x", "", WAY, "str", choices=("S", "M"), none_symbol=""),)
    assert [row[0].value for row in generate_inputs(size, Plan()).rows] == [None, "S", "M"]

    nothing = replace(OPTIONAL, limits=(("ge", 3), ("le", 1)))
    with pytest.raises(GeneratorError, match="no value is possible for x"):
        generate_inputs((nothing,), Plan())


def test_a_simpler_input() -> None:
    parameters = (OPTIONAL, Parameter("text", "", WAY, "str", none_symbol=""))
    row: Row = (Argument("x", WAY, 700), Argument("text", WAY, "a b"))
    rounds = 0
    while rows := smaller(row, parameters):
        assert all(weight(new, parameters) < weight(row, parameters) for new in rows)
        row = rows[-1]
        rounds += 1
    assert [argument.value for argument in row] == [None, None]
    assert rounds > 2


@pytest.mark.parametrize(
    ("code", "outcome"),
    [
        ("sorted([0, x])[1] if x is not None else None", "TESTED"),
        ("sorted([0, x])[1] if x is not None else 0", "MISMATCH"),
        ("sorted([0, x])[1]", "MISMATCH"),
    ],
)
def test_the_generated_tests(tmp_path: Path, code: str, outcome: str) -> None:
    head = "def f(x: int | None) -> int | None:\n    return "
    model = head + "None if x is None else max(x, 0)\n"
    project = write_case(tmp_path, head + code + "\n", model)
    edit(
        project / "pyproject.toml",
        'model = "reference:f"',
        'model = "reference:f", require = ["test"]',
    )
    report = report_of(project)
    test = report["subjects"][0]["methods"]["test"]
    assert test["outcomes"] == [outcome]
    for finding in test["findings"]:
        assert finding["arguments"][0]["value"] is None


def test_a_model_that_returns_none(tmp_path: Path) -> None:
    """The type of the model does not permit it."""
    text = "def f(x: bool) -> int:\n    return None\n"
    project = write_case(tmp_path, text, text)
    edit(
        project / "pyproject.toml",
        'model = "reference:f"',
        'model = "reference:f", require = ["test"]',
    )
    assert report_of(project)["subjects"][0]["methods"]["test"]["outcomes"] == ["MODEL_ERROR"]


def test_the_data_of_an_argument() -> None:
    arguments = (Argument("x", WAY, None),)
    data = json.loads(json.dumps(arguments_as_data(arguments)))
    assert arguments_from(data, (OPTIONAL,)) == arguments
    with pytest.raises(WitnessError, match="x has another type than int"):
        arguments_from(data, (replace(OPTIONAL, none_symbol=None),))
    for wrong in ({"type": "int"}, {"value": "None"}, {"value": 0}, {"type": "NoneType"}):
        with pytest.raises(WitnessError):
            arguments_from([{**data[0], **wrong}], (OPTIONAL,))


@pytest.mark.parametrize(
    "wrong", [{"type": "None"}, {"type": "None", "value": "None"}, {"type": "None", "value": 0}]
)
def test_the_data_of_a_result(wrong: dict[str, object]) -> None:
    check_outcome({"returned": {"type": "None", "value": None}})
    with pytest.raises(OutcomeError):
        check_outcome({"returned": wrong})
