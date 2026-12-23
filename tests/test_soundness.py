"""Incorrect programs that py-fv once accepted. Each one must fail, now and later."""

import pytest
from conftest import MakeModule

from pyfv import Status, prove

HEADER = """
from dataclasses import dataclass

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
    assert prove(model, model).ok


def test_a_constructor_inside_an_assert_is_checked(make_module: MakeModule) -> None:
    make = make_module(HEADER + INNER + "def f(n: int) -> Outer:\n    return Outer(n)").f
    with pytest.raises(AssertionError):
        make(-1)

    report = prove(make, make)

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
    report = prove(f, f)
    assert report.ok, report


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
            "cannot find the source",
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
    report = prove(f, f)
    assert reason in (report.untranslatable or ""), report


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
        accepted = prove(module.f, module.f).ok
        assert not (accepted and choice == "True")
