"""Prove that a function returns the same result as its model."""

import ast
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from types import FunctionType
from typing import Any

import z3

from pyfv.annotations import function_types, item_type, signature
from pyfv.isolation import Untranslatable, one_proof
from pyfv.solve import Check, Status, solve
from pyfv.source import Module, find, function_node, location, object_of
from pyfv.translate import (
    Env,
    Goal,
    Loop,
    Record,
    Term,
    Translator,
    Value,
    fresh,
)


@dataclass(frozen=True, slots=True)
class Report:
    checks: tuple[Check, ...]
    untranslatable: str | None = None
    shared: tuple[str, ...] = ()  # functions that both sides call, so nothing compares them
    depends_on_code: str | None = None  # the code, if the model uses it. Then a proof is trivial

    @property
    def ok(self) -> bool:
        is_complete = self.untranslatable is None and self.depends_on_code is None
        return is_complete and all(c.status is Status.PROVED for c in self.checks)

    @property
    def failures(self) -> tuple[Check, ...]:
        return tuple(c for c in self.checks if c.status is not Status.PROVED)


type Function = Callable[..., Any]


def prove(
    code: Function, model: Function, rules: Function | None = None, *, timeout_ms: int = 20_000
) -> Report:
    """Prove that `code` and `model` agree on every input, and that `rules` hold."""
    try:
        with one_proof():
            goals = goals_for(code, model, rules)
            shared = used_functions(code) & used_functions(model)
    except Untranslatable as error:
        return Report((), str(error))
    return Report(tuple(solve(goal, timeout_ms) for goal in goals), shared=tuple(sorted(shared)))


def used_functions(function: Function) -> set[str]:
    """Return the names of the function and of all functions that it can call."""
    found: set[str] = set()
    new = [function]
    while new:
        current = new.pop()
        module = Module(current.__module__)
        if (name := f"{module.name}.{current.__name__}") in found:
            continue
        found.add(name)
        for node in ast.walk(function_node(current)):
            if isinstance(node, ast.Call):
                with suppress(Untranslatable):  # the proof has read each call that can run
                    target = object_of(find(node.func, module))
                    new += [target] if type(target) is FunctionType else []
    return found


def goals_for(code: Function, model: Function, rules: Function | None) -> list[Goal]:
    with one_proof():
        return translate(code, model, rules)


def translate(code: Function, model: Function, rules: Function | None) -> list[Goal]:
    types = function_types(model)
    same_types = list(types.items()) == list(function_types(code).items())
    if not same_types or kinds(code) != kinds(model):
        raise Untranslatable(f"{code.__name__} and {model.__name__} have different signatures")
    translator = Translator()
    inputs = {n: fresh(t, n) for n, t in types.items() if n != "return" and not item_type(t)}
    with translator.given("the inputs", *[(n, types[n], value) for n, value in inputs.items()]):
        a, b = translator.split_loop(code, inputs), translator.split_loop(model, inputs)
        if a is None and b is None:
            expected = translator.call(model, inputs)
            compare(translator, "result", translator.call(code, inputs), expected)
            require_rules(translator, rules, expected, inputs)
        elif a is not None and b is not None:
            lockstep(translator, a, b, rules, inputs)
        else:
            raise Untranslatable("only one of the code and the model has a loop")
    return translator.goals


def kinds(function: Function) -> list[Any]:
    """Return how a caller can pass each parameter: by position, by name, or both."""
    return [parameter.kind for parameter in signature(function).parameters.values()]


def lockstep(t: Translator, code: Loop, model: Loop, rules: Function | None, inputs: Env) -> None:
    """Prove equality by induction over the items, with both loops side by side."""
    if code.iterable != model.iterable:
        raise Untranslatable("the loops go over different parameters")
    compare_state(t, "before the loop", code.start, model.start)

    state = {name: like(value, name) for name, value in model.start.items()}
    # Each constructor call has the rules of its class as goals, so the totals keep the rules.
    known = [(f"total {n}", v.cls, v) for n, v in state.items() if isinstance(v, Record)]
    totals = flatten(state)
    code_state = {name: rebuild(value, name, totals) for name, value in code.start.items()}

    # The space makes the name different from every parameter. Equal names are one variable.
    item = fresh(model.item_type, "loop item")
    with t.given("the loop", *known, ("loop item", model.item_type, item)):
        compare_state(t, "each item", code.step(code_state, item), model.step(state, item))
    with t.given("the loop totals", *known):
        expected = model.finish(state)
        compare(t, "result", code.finish(code_state), expected)
        require_rules(t, rules, expected, inputs)


def require_rules(t: Translator, rules: Function | None, result: Value, inputs: Env) -> None:
    if rules is None:
        return
    names = list(signature(rules).parameters)
    if not names:
        raise Untranslatable(f"{rules.__name__} needs a parameter for the result")
    first, *others = names
    if unknown := [name for name in others if name not in inputs]:
        raise Untranslatable(f"{rules.__name__}: unknown parameters {', '.join(unknown)}")
    values = {first: result, **{name: inputs[name] for name in others}}
    where = location(function_node(rules), Module(rules.__module__))
    claim = t.checked_call(rules, values, where, rules.__name__)
    if isinstance(claim, Record) or not z3.is_bool(claim):
        raise Untranslatable(f"{rules.__name__} must return a bool")
    t.require("model rules", rules.__name__, claim)


def like(value: Value, name: str) -> Value:
    """Create an unknown value with the same type as a loop total."""
    if isinstance(value, Record):
        return fresh(value.cls, f"total {name}")
    return z3.Const(f"total {name}", value.sort())


def flatten(state: Env) -> dict[str, Term]:
    """Name each loop total, with the fields of a dataclass as separate totals."""
    flat: dict[str, Term] = {}
    for name, value in state.items():
        parts = value.fields if isinstance(value, Record) else {name: value}
        for key, part in parts.items():
            if key in flat or isinstance(part, Record):
                raise Untranslatable(f"loop total {key} is nested or used twice")
            flat[key] = part
    return flat


def rebuild(value: Value, name: str, totals: dict[str, Term]) -> Value:
    names = list(value.fields) if isinstance(value, Record) else [name]
    if missing := [n for n in names if n not in totals]:
        raise Untranslatable(f"the model has no loop total named {', '.join(missing)}")
    if isinstance(value, Record):
        return Record(value.cls, {n: totals[n] for n in names})
    return totals[name]


def compare_state(t: Translator, name: str, code: Env, model: Env) -> None:
    a, b = flatten(code), flatten(model)
    if a.keys() != b.keys():
        names = ", ".join(sorted(a.keys() ^ b.keys()))
        raise Untranslatable(f"the loop totals differ between the code and the model: {names}")
    for key in b:
        compare(t, f"{name}: {key}", a[key], b[key])


def compare(t: Translator, name: str, code: Value, model: Value) -> None:
    if isinstance(code, Record) and isinstance(model, Record) and code.cls is model.cls:
        for key in model.fields:
            compare(t, f"{name}.{key}", code.fields[key], model.fields[key])
    elif isinstance(code, Record) or isinstance(model, Record) or code.sort() != model.sort():
        raise Untranslatable(f"{name}: the code and the model have different types")
    else:
        t.require(f"{name} equals the model", "", code == model)
