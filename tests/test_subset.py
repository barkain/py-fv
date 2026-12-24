"""Code outside the subset must be rejected. It must never pass."""

import pytest
from conftest import MakeModule

from pyfv import Status, prove

HEADER = """
import functools
from dataclasses import dataclass
from typing import Annotated, Literal
from annotated_types import Ge, Le

type Nat = Annotated[int, Ge(0)]

@dataclass(frozen=True)
class Box:
    n: Nat

"""


@pytest.mark.parametrize(
    "source",
    [
        "def f(a: int) -> int:\n    return a / 2",
        "def f(a: int) -> int:\n    return a // -2",
        "def f(a: int, b: int) -> int:\n    return a // b",
        "def f(a: float) -> float:\n    return a",
        "def f(a: str) -> str:\n    return a",
        "def f(a: int):\n    return a",
        "def f(a: int, b: bool) -> int:\n    return a + b",
        "def f(a: int) -> int:\n    return 1 if a else 0",
        "def f(a: int) -> int:\n    return a or 1",
        "def f(a: int) -> int:\n    return round(a)",
        "def f(a: int = 1) -> int:\n    return a",
        "def f(a: int) -> int:\n    return f(a)",
        "def f(a: int) -> int:\n    if a > 0:\n        return a",
        "def f(a: int) -> int:\n    if a > 0:\n        b = 1\n    return b",
        "def f(a: int) -> int:\n    while a > 0:\n        a -= 1\n    return a",
        "def f(a: int) -> int:\n    try:\n        return a\n    finally:\n        pass",
        "def f(a: int) -> int:\n    global b\n    return a",
        "@functools.cache\ndef f(a: int) -> int:\n    return a",
        "def g(a: int) -> int:\n    return a\nf = functools.cache(g)",
        "def f(a: Box, b: Box) -> bool:\n    return a == b",
        "def f(a: Literal['x', 'y']) -> bool:\n    return a < 'y'",
        "def min(a: int, b: int) -> int:\n    return a\ndef f(a: int) -> int:\n    return min(a)",
        "@dataclass\nclass M:\n    n: int\ndef f(a: M) -> int:\n    return a.n",
        "def f(a: Annotated[int, Ge(3), Le(2)]) -> int:\n    return a",
    ],
)
def test_unsupported_function_is_rejected(make_module: MakeModule, source: str) -> None:
    function = make_module(HEADER + source).f
    report = prove(function, function)
    assert not report.ok
    assert report.untranslatable


LOOP = """
def f(items: tuple[Nat, ...]) -> int:
    total = 0
    last = 0
    for item in items:
        {body}
    {after}
"""


@pytest.mark.parametrize(
    ("body", "after"),
    [
        ("break", "return total"),
        ("return 1", "return total"),
        ("item += 1", "return total"),
        ("x = item", "return x"),
        ("total += 1", "return item"),
        ("total += 1", "return len(items)"),
        ("total += 1", "for item in items:\n        total += 1\n    return total"),
        ("total += 1\n    else:\n        total = 5", "return total"),
    ],
)
def test_unsupported_loop_is_rejected(make_module: MakeModule, body: str, after: str) -> None:
    function = make_module(HEADER + LOOP.format(body=body, after=after)).f
    assert prove(function, function).untranslatable


def test_loop_totals_must_match(make_module: MakeModule) -> None:
    loop = LOOP.replace("Nat", "int")
    code = make_module(loop.format(body="total += item", after="return total")).f
    model = make_module(
        loop.format(body="total += item\n        last = item", after="return total")
    ).f
    assert "last" in (prove(code, model).untranslatable or "")


@pytest.mark.parametrize(
    "parameters",
    [
        "b: int, a: int",
        "a: int, c: int",
        "a: int, b: bool",
        "a: int, *, b: int",
        "*, a: int, b: int",
        "a: int, b: int, /",
        "a: int, /, b: int",
    ],
)
def test_signatures_must_match(make_module: MakeModule, parameters: str) -> None:
    code = make_module(f"def f({parameters}) -> int:\n    return a").f
    model = make_module("def f(a: int, b: int) -> int:\n    return a").f
    assert "signatures" in (prove(code, model).untranslatable or "")
    assert "signatures" in (prove(model, code).untranslatable or "")
    assert prove(code, code).ok


@pytest.mark.parametrize(
    "source",
    [
        "def f(a: int) -> Nat:\n    return a",
        "def f(a: int) -> Box:\n    return Box(a)",
        "def g(n: Nat) -> int:\n    return n\ndef f(a: int) -> int:\n    return g(a)",
    ],
)
def test_types_are_proved_not_assumed(make_module: MakeModule, source: str) -> None:
    function = make_module(HEADER + source).f
    assert Status.REFUTED in {c.status for c in prove(function, function).failures}


def test_dataclass_asserts_are_proved(make_module: MakeModule) -> None:
    source = """
from dataclasses import dataclass

@dataclass(frozen=True)
class Range:
    low: int
    high: int

    def __post_init__(self) -> None:
        assert self.low <= self.high

def good(a: Range) -> Range:
    return Range(a.low - 1, a.high)

def bad(a: Range) -> Range:
    return Range(a.low + 1, a.high)
"""
    module = make_module(source)
    assert prove(module.good, module.good).ok
    assert not prove(module.bad, module.bad).ok
