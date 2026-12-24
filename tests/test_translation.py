"""Compare the translation with real Python runs. The proofs rely on it."""

import dataclasses
import typing
from collections.abc import Callable
from contextlib import nullcontext
from typing import Any

import pytest
import z3
from annotated_types import Ge, Le
from hypothesis import given, settings
from hypothesis import strategies as st
from jobs import machine
from models import billing as billing_model
from models import checkout as checkout_model
from models import job as job_model
from shop import billing, checkout

from pyfv import isolation
from pyfv.annotations import item_type
from pyfv.isolation import one_proof
from pyfv.isolation import state as z3_state
from pyfv.translate import Env, Record, Translator, Value, text_of, text_term


@pytest.fixture(autouse=True)
def without_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests create objects of the program during a proof."""
    monkeypatch.setattr(isolation, "guard", nullcontext)


def hints(obj: Any) -> dict[str, Any]:
    """Ask Python for the types. py-fv reads them in another way."""
    return typing.get_type_hints(obj, include_extras=True)


def resolve(tp: Any) -> Any:
    while isinstance(tp, typing.TypeAliasType):
        tp = tp.__value__
    return tp


def values(tp: Any) -> Any:
    """Generate real Python values of a supported type."""
    tp = resolve(tp)
    if item := item_type(tp):
        return st.lists(values(item), max_size=4).map(tuple)
    if isinstance(tp, type) and dataclasses.is_dataclass(tp):
        fields = st.fixed_dictionaries({k: values(h) for k, h in hints(tp).items()})
        return fields.filter(lambda given: is_valid(tp, given)).map(lambda given: tp(**given))
    if typing.get_origin(tp) is typing.Literal:
        return st.sampled_from(typing.get_args(tp))
    if tp is bool:
        return st.booleans()
    limits = typing.get_args(tp)[1:]
    low: Any = next(m.ge for m in limits if isinstance(m, Ge))
    high: Any = next((m.le for m in limits if isinstance(m, Le)), None)
    if high is not None:
        return st.integers(low, high)
    return st.integers(low, 12) | st.integers(low, 1_000) | st.integers(low, 30_000)


def is_valid(tp: Any, given: dict[str, Any]) -> bool:
    try:
        tp(**given)
    except AssertionError:
        return False
    return True


def lift(value: Any) -> Value:
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return Record(type(value), {k: lift(getattr(value, k)) for k in hints(type(value))})
    if isinstance(value, bool):
        return z3.BoolVal(value, z3_state())
    return z3.IntVal(value, z3_state()) if isinstance(value, int) else text_term(value)


def simplify(value: Value) -> Value:
    if isinstance(value, Record):
        return Record(value.cls, {k: simplify(v) for k, v in value.fields.items()})
    return z3.simplify(value)


def lower(value: Value) -> Any:
    if isinstance(value, Record):
        return value.cls(**{k: lower(v) for k, v in value.fields.items()})
    simple = z3.simplify(value)
    if z3.is_bv_value(simple):
        return text_of(simple)
    return simple.as_long() if z3.is_int_value(simple) else z3.is_true(simple)


def run_translation(function: Callable[..., Any], arguments: dict[str, Any]) -> Any:
    """Run the translated function on concrete values."""
    translator = Translator()
    with one_proof():
        inputs: Env = {k: lift(v) for k, v in arguments.items() if not isinstance(v, tuple)}
        loop = translator.split_loop(function, inputs)
        if loop is None:
            return lower(translator.call(function, inputs))
        state = loop.start
        for item in arguments[loop.iterable]:
            state = {k: simplify(v) for k, v in loop.step(state, lift(item)).items()}
        return lower(loop.finish(state))


@pytest.mark.parametrize(
    "function",
    [
        checkout.checkout,
        checkout_model.bill,
        billing.additional_charge,
        billing_model.additional_charge,
        machine.step,
        job_model.step,
    ],
    ids=lambda f: f"{f.__module__}.{f.__name__}",
)
def test_translation_matches_python(function: Callable[..., Any]) -> None:
    types = {k: v for k, v in hints(function).items() if k != "return"}

    @settings(max_examples=150, deadline=None)
    @given(st.fixed_dictionaries({k: values(t) for k, t in types.items()}))
    def check(arguments: dict[str, Any]) -> None:
        assert run_translation(function, arguments) == function(**arguments)

    check()


OPERATORS = """
def f(a: int, b: int, c: bool) -> int:
    x = -a // 7 + b % 5 - (a * b) % 9
    if a < b <= 10 or not c and a != 3:
        x += min(a, b)
    elif c == (a > 2):
        pass
    else:
        return max(a, -b) if c else 1
    return x
"""


def test_operators_match_python(make_module: Callable[[str], Any]) -> None:
    function = make_module(OPERATORS).f
    numbers = range(-13, 14, 2)
    for arguments in ({"a": a, "b": b, "c": c} for a in numbers for b in numbers for c in (0, 1)):
        arguments["c"] = bool(arguments["c"])
        assert run_translation(function, arguments) == function(**arguments)
