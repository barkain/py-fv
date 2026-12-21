"""Prove that a function returns the same result as its model."""

import inspect
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

import z3

from pyfv.translate import (
    Env,
    Goal,
    Loop,
    Record,
    Term,
    Translator,
    Untranslatable,
    Value,
    check_annotations,
    fresh,
    item_type,
    type_rules,
)


class Status(StrEnum):
    PROVED = "proved"
    REFUTED = "refuted"
    OPEN = "open"  # the solver gave no answer in time


@dataclass(frozen=True, slots=True)
class Check:
    name: str
    where: str
    status: Status
    example: dict[str, str]  # inputs that break the claim


@dataclass(frozen=True, slots=True)
class Report:
    checks: tuple[Check, ...]
    untranslatable: str | None = None

    @property
    def ok(self) -> bool:
        return self.untranslatable is None and all(c.status is Status.PROVED for c in self.checks)

    @property
    def failures(self) -> tuple[Check, ...]:
        return tuple(c for c in self.checks if c.status is not Status.PROVED)


type Function = Callable[..., Any]


def prove(
    code: Function, model: Function, rules: Function | None = None, *, timeout_ms: int = 20_000
) -> Report:
    """Prove that `code` and `model` agree on every input, and that `rules` hold."""
    try:
        goals = goals_for(code, model, rules)
    except Untranslatable as error:
        return Report((), str(error))
    return Report(tuple(solve(goal, timeout_ms) for goal in goals))


def goals_for(code: Function, model: Function, rules: Function | None) -> list[Goal]:
    types = check_annotations(model)
    if list(types.items()) != list(check_annotations(code).items()):
        raise Untranslatable(f"{code.__name__} and {model.__name__} have different signatures")
    translator = Translator()
    inputs = {n: fresh(t, n) for n, t in types.items() if n != "return" and not item_type(t)}
    premises = [rule for name, value in inputs.items() for rule in type_rules(types[name], value)]
    with translator.assuming(*premises):
        translator.check_possible("the inputs")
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


def lockstep(t: Translator, code: Loop, model: Loop, rules: Function | None, inputs: Env) -> None:
    """Prove equality by induction over the items, with both loops side by side."""
    if code.iterable != model.iterable:
        raise Untranslatable("the loops go over different parameters")
    compare_state(t, "before the loop", code.start, model.start)

    state = {name: like(value, name) for name, value in model.start.items()}
    known = [r for v in state.values() if isinstance(v, Record) for r in type_rules(v.cls, v)]
    totals = flatten(state)
    code_state = {name: rebuild(value, name, totals) for name, value in code.start.items()}

    item = fresh(model.item_type, "item")
    with t.assuming(*known, *type_rules(model.item_type, item)):
        t.check_possible("the loop")
        compare_state(t, "each item", code.step(code_state, item), model.step(state, item))
    with t.assuming(*known):
        expected = model.finish(state)
        compare(t, "result", code.finish(code_state), expected)
        require_rules(t, rules, expected, inputs)


def require_rules(t: Translator, rules: Function | None, result: Value, inputs: Env) -> None:
    if rules is None:
        return
    first, *others = inspect.signature(rules).parameters
    if unknown := [name for name in others if name not in inputs]:
        raise Untranslatable(f"{rules.__name__}: unknown parameters {', '.join(unknown)}")
    claim = t.call(rules, {first: result, **{name: inputs[name] for name in others}})
    if isinstance(claim, Record) or claim.sort() != z3.BoolSort():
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


def solve(goal: Goal, timeout_ms: int) -> Check:
    solver = z3.Solver()
    solver.set("timeout", timeout_ms)
    solver.add(*goal.premises, z3.Not(goal.claim))
    answer = solver.check()
    if answer == z3.unsat:
        return Check(goal.name, goal.where, Status.PROVED, {})
    if answer == z3.unknown:
        return Check(goal.name, goal.where, Status.OPEN, {})
    found = solver.model()
    example = {str(d): str(found[d]) for d in sorted(found.decls(), key=str)}
    return Check(goal.name, goal.where, Status.REFUTED, example)
