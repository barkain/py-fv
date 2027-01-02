"""Prove that a function returns the same result as its model."""

import ast
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from itertools import zip_longest
from types import FunctionType
from typing import Annotated, Any, get_args, get_origin

import z3

from pyfv.annotations import (
    LIMITS,
    field_types,
    function_types,
    is_record,
    item_type,
    other_than_none,
    signature,
)
from pyfv.constants import is_global, text_of_constant
from pyfv.isolation import Untranslatable, find_generated, one_proof
from pyfv.solve import Check, Problem, Status, problem_of, solve_all
from pyfv.source import (
    Module,
    class_asserts,
    class_node,
    find,
    function_node,
    location,
    object_of,
)
from pyfv.translate import (
    Env,
    Goal,
    Loop,
    Maybe,
    Record,
    Term,
    Translator,
    Value,
    all_texts,
    as_maybe,
    equal,
    fresh,
    is_plain,
    none_symbol_of,
    symbol_of,
)
from pyfv.witness import Parameter, is_short

type Function = Callable[..., Any]
type Place = tuple[tuple[int, int] | None, str]  # the file, and a name in it


@dataclass(frozen=True, slots=True)
class Translation:
    """Everything that a verdict needs. It has no object of the project."""

    problems: tuple[Problem, ...] = ()
    texts: tuple[str, ...] = ()  # the texts that have numbers in the problems
    untranslatable: str | None = None
    shared: tuple[str, ...] = ()  # what both sides use, so nothing compares it
    depends_on_code: str | None = None  # why a proof is trivial, if it is
    parameters: tuple[Parameter, ...] | None = None  # to give a refuted goal an exact input


# For example, both functions return a record without fields.
NO_GOALS = "the results have no value to compare, so nothing was proved"


@dataclass(frozen=True, slots=True)
class Report:
    checks: tuple[Check, ...]
    untranslatable: str | None = None
    shared: tuple[str, ...] = ()
    depends_on_code: str | None = None

    @property
    def ok(self) -> bool:
        is_complete = self.untranslatable is None and self.depends_on_code is None
        # Without any check, nothing was proved.
        return is_complete and {c.status for c in self.checks} == {Status.PROVED}

    @property
    def failures(self) -> tuple[Check, ...]:
        return tuple(c for c in self.checks if c.status is not Status.PROVED)

    @property
    def has_other_result(self) -> bool:
        """Return True if real inputs exist for which the code and the model differ.

        Another refuted goal does not show this. For example, a loop can start with other totals
        and still return the same result.
        """
        return any(
            check.status is Status.REFUTED and check.is_result and not check.is_inside_loop
            for check in self.checks
        )

    @property
    def verdict(self) -> str:
        if self.untranslatable:
            return "NOT TRANSLATABLE"
        if self.depends_on_code:
            return "NOT CHECKED"
        return "PROVED" if self.ok else "FAILED"

    @property
    def reason(self) -> str | None:
        """Return the reason why there are no goals."""
        if self.untranslatable:
            return self.untranslatable
        if self.depends_on_code:
            return f"{self.depends_on_code}, so the proof is trivial"
        return None if self.checks else NO_GOALS

    def lines(self, name: str) -> list[str]:
        """Describe the verdict about a case for a person."""
        if self.reason:
            return [f"{name}: {self.verdict}", f"  {self.reason}"]
        proved = len(self.checks) - len(self.failures)
        found = [f"{name}: {self.verdict} ({proved}/{len(self.checks)} goals)"]
        if self.shared:
            found.append(f"  Not compared, because both sides use it: {', '.join(self.shared)}")
        first = {(check.name, check.where): check for check in reversed(self.failures)}
        for check in reversed(first.values()):
            place = f" [{check.where}]" if check.where else ""
            answers = ", ".join(f"{solver}: {answer}" for solver, answer in check.answers.items())
            found.append(f"  {check.status}: {check.name}{place} ({answers})")
            if check.example:
                found.append("    " + ", ".join(f"{k}={v}" for k, v in check.example.items()))
        if any(check.is_inside_loop and check.example for check in self.failures):
            found.append(
                "  Note: a loop goal starts from any `total` and any `loop item`. "
                "Real inputs may never reach these values."
            )
        return found


def prove(
    code: Function, model: Function, rules: Function | None = None, *, timeout_ms: int = 20_000
) -> Report:
    """Prove that `code` and `model` agree on every input, and that `rules` hold."""
    try:
        with one_proof():  # also during the work of the solvers
            return decide(translation_of(code, model, rules), timeout_ms)
    except Untranslatable as error:
        return Report((), str(error))


def decide(translation: Translation, timeout_ms: int = 20_000) -> Report:
    """Ask the solvers. This does not need the program."""
    found = translation
    is_useful = found.untranslatable is None and found.depends_on_code is None
    problems = found.problems if is_useful else ()
    checks = solve_all(problems, found.texts, timeout_ms, found.parameters)
    return Report(tuple(checks), found.untranslatable, found.shared, found.depends_on_code)


def translation_of(code: Function, model: Function, rules: Function | None) -> Translation:
    with one_proof() as proof:
        proof.steps = 0  # each case has its own limit
        problems = tuple(problem_of(goal) for goal in goals_for(code, model, rules))
        by_code, by_model = used_by(code), used_by(model)
        by_rules = used_by(rules) if rules else {}
        shared = tuple(sorted(by_code[place] for place in by_code.keys() & by_model.keys()))
        reasons = [
            f"{user} {target.__module__}.{target.__name__}"
            for user, used, target in (
                ("the model uses", by_model, code),
                ("a rule uses", by_rules, code),
                ("the code uses its own model", by_code, model),
            )
            if place_of(target) in used
        ]
        reason = next(iter(reasons), None)
        return Translation(
            problems,
            all_texts(),
            shared=shared,
            depends_on_code=reason,
            parameters=parameters_of(model),
        )


def place_of(function: Function) -> Place:
    return place_in(Module(function.__module__), function.__name__)


def place_in(module: Module, name: str) -> Place:
    """Return the place of the source. One file can have two names, also in the file system."""
    file = module.path.stat() if module.path else None
    return (file.st_dev, file.st_ino) if file else None, name


def used_by(function: Function) -> dict[Place, str]:
    """Return the function, all functions that it can call, and their constants.

    The `assert` of a dataclass can call a function too. So look also at the types.
    """
    found: dict[Place, str] = {}
    seen, new = set[Place](), [function]
    while new:
        current = new.pop()
        module = Module(current.__module__)
        if (place := place_of(current)) in seen:
            continue
        seen.add(place)
        node: ast.AST
        if is_record(current):
            node, types = class_node(current), field_types(current)
            inside, texts = class_asserts(current)
            found |= constants_in(texts, inside)
        else:
            node, types = function_node(current), function_types(current)
            found[place] = f"{module.name}.{current.__name__}"
            found |= constants_in(node.body, module.inside(current))
        new += [record for tp in types.values() if (record := record_in(tp))]
        for call in (part for part in ast.walk(node) if isinstance(part, ast.Call)):
            with suppress(Untranslatable):  # the proof has read each call that can run
                target = object_of(find(call.func, module))
                new += [target] if type(target) is FunctionType or is_record(target) else []
    return found


def record_in(tp: Any) -> Any | None:
    """Return the dataclass of a type such as `Job | None` or `tuple[Job, ...]`."""
    if other := item_type(tp) or other_than_none(tp):
        return record_in(other)
    return tp if is_record(tp) else None


def constants_in(texts: Sequence[ast.AST], module: Module) -> dict[Place, str]:
    """Return the constants in these texts, and the constants that give their values."""
    found: dict[Place, str] = {}
    seen = set[tuple[str, str]]()  # two modules with one file can import different values
    new = [(text, module) for text in texts]
    while new:
        text, user = new.pop()
        for part in ast.walk(text):
            if isinstance(part, ast.Name | ast.Attribute) and is_global(part, user):
                with suppress(Untranslatable):  # the proof has read each constant that it needs
                    definition = find(part, user)
                    if value := text_of_constant(definition):
                        owner, name = Module(definition.module.name), definition.name
                        if (owner.name, name) not in seen:
                            seen.add((owner.name, name))
                            found[place_in(owner, name)] = f"{owner.name}.{name}"
                            new.append((value, owner))
    return found


def goals_for(code: Function, model: Function, rules: Function | None) -> list[Goal]:
    with one_proof():
        return translate(code, model, rules)


def translate(code: Function, model: Function, rules: Function | None) -> list[Goal]:
    types = function_types(model)
    require_equal_signatures(code, model)
    translator = Translator()
    inputs = {n: fresh(t, n) for n, t in types.items() if n != "return" and not item_type(t)}
    with translator.given("the inputs", *[(n, types[n], value) for n, value in inputs.items()]):
        a, b = translator.split_loop(code, inputs), translator.split_loop(model, inputs)
        if a is None and b is None:
            expected = translator.call(model, inputs)
            result = translator.call(code, inputs)
            compare(translator, "result", result, expected, is_result=True)
            require_rules(translator, rules, expected, inputs)
        elif a is not None and b is not None:
            lockstep(translator, a, b, rules, inputs)
        else:
            raise Untranslatable("only one of the code and the model has a loop")
    return translator.goals


def require_equal_signatures(code: Function, model: Function) -> None:
    for ours, theirs in zip_longest(parameters(code), parameters(model)):
        if ours != theirs:
            found = " and ".join(p[0] if p else "nothing" for p in (ours, theirs))
            reason = f"the first difference is {found}"
            if ours and theirs and ours[0] == theirs[0]:
                reason = f"{ours[0]} has another type or another kind"
            names = f"{code.__name__} and {model.__name__}"
            raise Untranslatable(f"{names} have different signatures: {reason}")


def parameters(function: Function) -> list[tuple[str, Any, Any]]:
    """Return the name and the type of each parameter, and how a caller can pass it.

    A caller can use the position, the name, or both. The last item is the result.
    """
    kinds = signature(function).parameters
    types = function_types(function).items()
    return [(name, tp, kinds[name].kind if name in kinds else None) for name, tp in types]


def parameters_of(function: Function) -> tuple[Parameter, ...]:
    """Describe the parameters for another process."""
    return tuple(
        Parameter(
            name,
            symbol_of(name),
            kind.name.lower(),
            *exact_type(other_than_none(tp) or tp),
            none_symbol=none_symbol_of(name) if other_than_none(tp) else None,
        )
        for name, tp, kind in parameters(function)
        if kind is not None
    )


def fields_of(tp: Any, path: tuple[str, ...] = ()) -> list[tuple[str, ...]]:
    """Return the path of each value in a result of this type, as in `compare`."""
    if other := other_than_none(tp):  # the complete value, and the fields of a dataclass
        return [path, *(field for field in fields_of(other, path) if field != path)]
    if not is_record(tp):
        return [path]
    return [f for name, part in field_types(tp).items() for f in fields_of(part, (*path, name))]


def exact_type(tp: Any) -> tuple[str | None, tuple[tuple[str, int], ...]]:
    """Return the name of a type and its limits. The name is None without exact values."""
    base, *found = get_args(tp) if get_origin(tp) is Annotated else (tp,)
    limits = tuple((LIMITS[type(x)], getattr(x, LIMITS[type(x)])) for x in found)
    if base is int and all(is_short(number) for _, number in limits):
        return "int", limits
    return ("bool", ()) if base is bool and not limits else (None, ())


def lockstep(t: Translator, code: Loop, model: Loop, rules: Function | None, inputs: Env) -> None:
    """Prove equality by induction over the items, with both loops side by side."""
    if code.iterable != model.iterable:
        raise Untranslatable("the loops go over different parameters")
    compare_state(t, "before the loop", code.start, model.start)
    t.is_inside_loop = True  # until the end, because the totals after the loop are unknown too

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
        compare(t, "result", code.finish(code_state), expected, is_result=True)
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
    """Create an unknown value with the same type as a loop total. `flatten` permits no other."""
    assert not isinstance(value, Maybe)
    if isinstance(value, Record):
        return fresh(value.cls, f"total {name}")
    return z3.Const(f"total {name}", value.sort())


def flatten(state: Env) -> dict[str, Term]:
    """Name each loop total, with the fields of a dataclass as separate totals."""
    flat: dict[str, Term] = {}
    for name, value in state.items():
        parts = value.fields if isinstance(value, Record) else {name: value}
        for key, part in parts.items():
            if isinstance(part, Maybe):
                raise Untranslatable(f"loop total {key} can be None, and this is not supported yet")
            if key in flat or not is_plain(part):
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


def compare(
    t: Translator,
    name: str,
    code: Value,
    model: Value,
    *,
    is_result: bool = False,
    path: tuple[str, ...] = (),
) -> None:
    if isinstance(code, Maybe) or isinstance(model, Maybe):
        a, b = as_maybe(code), as_maybe(model)
        is_record = isinstance(a.value, Record) and isinstance(b.value, Record)
        # For two objects, first compare which one is None. The fields can then assume it.
        claim = a.is_none == b.is_none if is_record else equal(a, b)
        if claim is None:
            raise Untranslatable(f"{name}: the code and the model have different types")
        t.require(name_of_goal(name), "", claim, is_result=is_result, path=path)
        if is_record:
            with t.assuming(z3.Not(b.is_none)):
                compare(t, name, a.value, b.value, is_result=is_result, path=path)
    elif isinstance(code, Record) and isinstance(model, Record) and code.cls is model.cls:
        for key in model.fields:
            ours, theirs = code.fields[key], model.fields[key]
            compare(t, f"{name}.{key}", ours, theirs, is_result=is_result, path=(*path, key))
    elif isinstance(code, Record) or isinstance(model, Record) or code.sort() != model.sort():
        raise Untranslatable(f"{name}: the code and the model have different types")
    else:
        claim = code == model
        t.require(name_of_goal(name), "", claim, is_result=is_result, path=path)


def name_of_goal(value: str) -> str:
    """Name the goal that compares one value. The complete result has the name `result`."""
    return f"{value} equals the model"


def field_in(goal: str) -> tuple[str, ...] | None:
    """Return the path that the name of a goal contains. It is None for a goal without a result."""
    _, *path = goal.removesuffix(name_of_goal("")).split(".")
    return tuple(path) if goal == name_of_goal(".".join(["result", *path])) else None


find_generated()
