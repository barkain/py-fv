"""Compare which inputs two versions of a model permit.

A check is only about the inputs that the types of the model permit. So a smaller type makes each
later check weaker, also if the function itself does not change. The types of both versions are in
different processes. So each process describes them as text, and the solvers compare the texts.
"""

from collections.abc import Iterator
from dataclasses import dataclass

import z3

from pyfv.annotations import item_type
from pyfv.isolation import Untranslatable, one_proof, state
from pyfv.proving import parameters
from pyfv.solve import Status, problem_of, solve
from pyfv.source import load
from pyfv.translate import (
    TEXT_BITS,
    Goal,
    Record,
    Term,
    Value,
    all_texts,
    fresh,
    own_texts,
    rules_of,
)

FEWER = "The new model permits fewer inputs"
UNKNOWN = "py-fv does not know if the new model permits fewer inputs"
TIMEOUT_MS = 10_000


@dataclass(frozen=True, slots=True)
class Permitted:
    """Each value of an input, and the rules of its types."""

    values: tuple[tuple[str, str], ...]  # the name and the kind, for example ("order.paid", "Int")
    invalid: str  # SMT-LIB: true for each input that breaks a rule
    texts: tuple[str, ...]  # the numbers in `invalid` that stand for a text


def permitted_by(reference: str) -> Permitted:
    """Describe the parameters of a model. This works for each type that a check supports."""
    values, rules = list[tuple[str, str]](), list[Term]()
    with one_proof() as proof, own_texts():
        proof.names["str"] = str  # only the generated tests support it
        for name, tp, kind in parameters(load(reference)):
            if kind is None:  # the result
                continue
            item = item_type(tp)  # a rule about the items is the same for each item
            if tp is str:
                values.append((name, "str"))
                continue
            value = fresh(item or tp, name)
            values += leaves(f"{name}[]" if item else name, value)
            rules += [rule.claim for rule in rules_of(item or tp, value) if rule.assumable]
        claim = z3.And(*rules) if rules else z3.BoolVal(True, state())
        text = problem_of(Goal("the types", "", (), claim)).text
        return Permitted(tuple(values), text, all_texts())


def leaves(name: str, value: Value) -> Iterator[tuple[str, str]]:
    if isinstance(value, Record):
        yield name, "record"  # a dataclass without fields is also a parameter
        for key, part in value.fields.items():
            yield from leaves(f"{name}.{key}", part)
    else:
        yield name, str(value.sort())


def lost_inputs(old: Permitted | None, new: Permitted | None) -> str | None:
    """Return a message if the new model does not permit each input of the old one."""
    if old is None or new is None:
        return UNKNOWN
    if old == new:
        return None
    if old.values != new.values:
        return f"{UNKNOWN}, because it has other parameters or types"
    texts = tuple(dict.fromkeys(old.texts + new.texts))
    try:
        with one_proof():
            is_invalid, is_invalid_now = (formula_of(each, texts) for each in (old, new))
            goal = Goal(FEWER, "", (z3.Not(is_invalid),), z3.Not(is_invalid_now))
            problem = problem_of(goal)
        check = solve(problem, texts, TIMEOUT_MS)
    except (Untranslatable, z3.Z3Exception):
        return UNKNOWN
    if check.status is Status.PROVED:
        return None
    if check.status is not Status.REFUTED:
        return UNKNOWN
    example = ", ".join(f"{name}={value}" for name, value in check.example.items())
    return f"{FEWER}, for example not {example}" if example else FEWER


def formula_of(permitted: Permitted, texts: tuple[str, ...]) -> Term:
    """Read the formula. The same text can have another number in the other version."""
    [found] = z3.parse_smt2_string(permitted.invalid, ctx=state())
    numbers = [
        tuple(z3.BitVecVal(place, TEXT_BITS, state()) for place in (number, texts.index(text)))
        for number, text in enumerate(permitted.texts)
    ]
    return z3.substitute(found, *numbers)
