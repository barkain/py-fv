"""A smaller type of an input makes each later check weaker, so a person must see it."""

import random
from itertools import product

import pytest
from conftest import MakeModule

from pyfv.permits import FEWER, UNKNOWN, Permitted, lost_inputs, permitted_by
from pyfv.solve import Check, Status

START = """
from dataclasses import dataclass
from typing import Annotated, Literal

from annotated_types import Ge, Gt, Le, Lt

"""
RECORD = (
    START
    + """
def is_small(x: int) -> bool:
    return x < 10


@dataclass(frozen=True)
class Row:
    kind: Literal["a", "b"]
    size: Annotated[int, Ge(0)]

    def __post_init__(self) -> None:
        assert self.kind == "a" or is_small(self.size)


@dataclass(frozen=True)
class Table:
    row: Row
    is_open: bool


"""
)


def permitted(make: MakeModule, types: str, start: str = START) -> Permitted:
    """Describe a function with these parameters. The proof does not support its body."""
    module = make(f"{start}def f({types}) -> int:\n    while True:\n        pass\n")
    return permitted_by(f"{module.__name__}:f")


@pytest.mark.parametrize(
    ("old", "new", "lost"),
    [
        ("x: int", "x: int", None),
        ("x: int", "x: Annotated[int, Ge(0)]", FEWER),
        ("x: Annotated[int, Ge(0)]", "x: int", None),
        ("x: Annotated[int, Gt(0)]", "x: Annotated[int, Ge(1)]", None),
        ("x: Annotated[int, Ge(0), Lt(9)]", "x: Annotated[int, Ge(0), Le(7)]", FEWER),
        ("x: Annotated[int, Ge(3), Le(1)]", "x: Annotated[int, Ge(5), Le(1)]", None),
        ('x: Literal["a", "b"]', 'x: Literal["b", "a"]', None),
        ('x: Literal["a", "b"]', 'x: Literal["b"]', FEWER),
        ('x: Literal["b"]', 'x: Literal["a", "b"]', None),
        ('x: Literal["a"], y: Literal["b"]', 'x: Literal["b"], y: Literal["a"]', FEWER),
        ("x: tuple[Annotated[int, Ge(0)], ...]", "x: tuple[Annotated[int, Ge(1)], ...]", FEWER),
        ("x: tuple[Annotated[int, Ge(1)], ...]", "x: tuple[Annotated[int, Ge(0)], ...]", None),
        ("x: str, y: int", "x: str, y: int", None),
        ("x: str, y: int", "x: str, y: Annotated[int, Ge(0)]", FEWER),
        ("x: int, y: int", "x: int, y: bool", UNKNOWN),
        ("x: int", "x: tuple[int, ...]", UNKNOWN),
        ("x: str", 'x: Literal["a"]', UNKNOWN),
        ("x: int", "x: int, y: int", UNKNOWN),
        ("x: int", "y: int", UNKNOWN),
        ("", "", None),
        ("", "x: int", UNKNOWN),
    ],
)
def test_two_types(make_module: MakeModule, old: str, new: str, lost: str | None) -> None:
    found = lost_inputs(permitted(make_module, old), permitted(make_module, new))
    assert (found is None) if lost is None else (found or "").startswith(lost)


@pytest.mark.parametrize(
    ("old", "new", "lost"),
    [
        ("x < 10", "x < 11", None),
        ("x < 10", "x < 9", 'table.row.kind="b", table.row.size=9'),
        ('"a", "b"]', '"b", "a"]', None),
        ('"a", "b"]', '"a", "b", "c"]', None),
        ("Ge(0)", "Ge(1)", "row.size=0"),
        ('self.kind == "a" or ', "", 'row.kind="a"'),
        ("(x: int)", "(x: Annotated[int, Le(5)])", None),  # Python does not check this limit
        ("is_open: bool", "is_open: int", UNKNOWN),
        ("is_open: bool", "is_open: bool\n    more: bool", UNKNOWN),
    ],
)
def test_the_rules_of_a_dataclass(
    make_module: MakeModule, old: str, new: str, lost: str | None
) -> None:
    assert old in RECORD
    before = permitted(make_module, "table: Table", RECORD)
    after = permitted(make_module, "table: Table", RECORD.replace(old, new))
    found = lost_inputs(before, after)
    assert (found is None) if lost is None else lost in (found or "")


@pytest.mark.parametrize(
    ("old", "new", "lost"),
    [
        ("x: tuple[Tag, ...]", "", UNKNOWN),
        ("x: Tag", "", UNKNOWN),
        ("x: Tag", "x: tuple[Tag, ...]", UNKNOWN),
        ("x: Tag", "x: int", UNKNOWN),
        ("x: Tag", "y: Tag", UNKNOWN),
        ("x: Tag", "x: Tag", None),
        ("x: Row", "x: Open", UNKNOWN),
    ],
)
def test_a_dataclass_without_fields(
    make_module: MakeModule, old: str, new: str, lost: str | None
) -> None:
    start = (
        f'{START}@dataclass(frozen=True)\nclass Tag:\n    """A mark."""\n\n\n'
        "@dataclass(frozen=True)\nclass Row:\n    tag: Tag\n    size: int\n\n\n"
        "@dataclass(frozen=True)\nclass Open:\n    size: int\n\n\n"
    )
    found = lost_inputs(permitted(make_module, old, start), permitted(make_module, new, start))
    assert (found is None) if lost is None else (found or "").startswith(lost)


def test_an_unknown_type_is_perhaps_smaller(make_module: MakeModule) -> None:
    known = permitted(make_module, "x: int")
    assert lost_inputs(None, known) == lost_inputs(known, None) == UNKNOWN


@pytest.mark.parametrize("status", [Status.OPEN, Status.CONFLICT])
def test_solvers_without_an_answer(
    make_module: MakeModule, monkeypatch: pytest.MonkeyPatch, status: Status
) -> None:
    check = Check("", "", status, {}, {})
    monkeypatch.setattr("pyfv.permits.solve", lambda *_: check)
    old, new = (permitted(make_module, f"x: Annotated[int, Ge({n})]") for n in (1, 0))
    assert lost_inputs(old, new) == UNKNOWN


def test_the_order_of_the_texts(make_module: MakeModule) -> None:
    """Each version has its own numbers for the texts."""
    texts = ("a", "b", "c")
    for old, new in product(product(texts, repeat=2), repeat=2):
        before, after = (
            permitted(make_module, f'x: Literal["{one}", "{two}"]') for one, two in (old, new)
        )
        assert (lost_inputs(before, after) is None) == ({*old} <= {*new}), (old, new)


def test_random_limits(make_module: MakeModule) -> None:
    """Compare the solvers with all numbers near the limits."""
    draw, numbers = random.Random(0), range(-3, 8)
    checks = {
        "Ge": lambda x, n: x >= n,
        "Gt": lambda x, n: x > n,
        "Le": lambda x, n: x <= n,
        "Lt": lambda x, n: x < n,
    }
    seen = set[bool]()
    for _ in range(30):
        chosen = [
            [(draw.choice([*checks]), draw.randint(-1, 5)) for _ in range(draw.randint(1, 2))]
            for _ in range(2)
        ]
        valid = [
            {x for x in numbers if all(checks[k](x, n) for k, n in limits)} for limits in chosen
        ]
        old, new = (
            permitted(
                make_module, f"x: Annotated[int, {', '.join(f'{k}({n})' for k, n in limits)}]"
            )
            for limits in chosen
        )
        is_same = valid[0] <= valid[1]
        assert (lost_inputs(old, new) is None) == is_same, chosen
        seen.add(is_same)
    assert seen == {True, False}


def test_all_parameters_are_there(make_module: MakeModule) -> None:
    found = permitted(make_module, "a: int, /, b: str, *, c: Table, d: tuple[bool, ...]", RECORD)
    names = [name for name, _ in found.values]
    assert names == ["a", "b", "c", "c.row", "c.row.kind", "c.row.size", "c.is_open", "d[]"]
