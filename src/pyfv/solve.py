"""Decide goals with two independent solvers.

A goal counts as proved only if z3 and cvc5 both prove it. A wrong "proved" answer therefore
needs the same mistake in two separate programs.
"""

from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from enum import StrEnum

import z3

from pyfv import second
from pyfv.isolation import Untranslatable, new_state, state
from pyfv.translate import NONE, Goal, Term, is_member, member_name, shown_name, text_of
from pyfv.witness import Parameter, Witness, WitnessStatus, witness_of


class Answer(StrEnum):
    PROVED = "proved"
    REFUTED = "refuted"
    UNKNOWN = "no answer"


class Status(StrEnum):
    PROVED = "proved"  # both solvers proved it
    REFUTED = "refuted"  # a solver found values that break it, and none proved it
    OPEN = "open"  # at least one solver gave no answer
    CONFLICT = "conflict"  # the solvers contradict each other, so one of them is wrong


@dataclass(frozen=True, slots=True)
class Check:
    name: str
    where: str
    status: Status
    answers: dict[str, Answer]
    example: dict[str, str]  # values that break the claim, for a person
    is_inside_loop: bool = False
    is_result: bool = False
    witness: Witness | None = None  # the same for a program, if a solver refuted the goal
    path: tuple[str, ...] = ()  # the field of the result, or the complete result


# The solvers look for values that break the claim, so "unsat" means proved.
ANSWERS = {"unsat": Answer.PROVED, "sat": Answer.REFUTED}


@dataclass(frozen=True, slots=True)
class Problem:
    """A goal as SMT-LIB text. It has no object of the project, so another process can solve it."""

    name: str
    where: str
    text: str  # "unsat" means proved
    is_inside_loop: bool = False
    is_result: bool = False
    path: tuple[str, ...] = ()


def problem_of(goal: Goal) -> Problem:
    """Write a goal as text, and read it again, because z3 could make a mistake in the text."""
    terms = [*goal.premises, z3.Not(goal.claim)]
    solver = z3.Solver(ctx=state())
    solver.add(*terms)
    text = solver.to_smt2()
    again = z3.parse_smt2_string(text, ctx=state())
    check = z3.Solver(ctx=state())
    check.set("timeout", 10_000)
    pairs = zip(terms, again, strict=False)
    check.add(z3.Or(z3.BoolVal(False, state()), *(a != b for a, b in pairs if not a.eq(b))))
    if len(again) != len(terms) or check.check() != z3.unsat:
        raise Untranslatable(f"z3 cannot write this goal as text: {goal.name}")
    return Problem(goal.name, goal.where, text, goal.is_inside_loop, goal.is_result, goal.path)


def solve_all(
    problems: Sequence[Problem],
    texts: Sequence[str],
    timeout_ms: int,
    parameters: Sequence[Parameter] | None = None,
) -> list[Check]:
    # cvc5 starts with the next problem while z3 works on this one.
    others = second.ask([problem.text for problem in problems], timeout_ms)
    return [
        solve(problem, texts, timeout_ms, ANSWERS.get(text, Answer.UNKNOWN), parameters)
        for problem, text in zip(problems, others, strict=True)
    ]


def solve(
    problem: Problem,
    texts: Sequence[str],
    timeout_ms: int,
    other: Answer | None = None,
    parameters: Sequence[Parameter] | None = None,
) -> Check:
    """Solve one problem. `other` is the answer of cvc5, if it is already known."""
    # Each goal gets its own z3 state. Otherwise earlier goals change the search order, and the
    # same goal can sometimes run out of time.
    solver = z3.Solver(ctx=new_state())
    solver.set("timeout", timeout_ms)
    solver.from_string(problem.text)
    first = ANSWERS.get(str(solver.check()), Answer.UNKNOWN)
    # The status comes only from the two answers. An error while z3 gives its values, for example
    # without enough memory, must not remove it.
    example: dict[str, str] = {}
    found = None
    if first is Answer.REFUTED:
        with suppress(z3.Z3Exception):
            found = solver.model()
            declared = sorted(found.decls(), key=str)
            example = readable({shown_name(d): show(found[d], texts) for d in declared})
    other = other or ask_cvc5(problem.text, timeout_ms)
    answers = {"z3": first, "cvc5": other}
    status = combine(first, other)
    witness = None
    if Answer.REFUTED in answers.values():
        try:
            claims, is_inside_loop = solver.assertions(), problem.is_inside_loop
            witness = witness_of(claims, found, parameters, is_inside_loop=is_inside_loop)
        except z3.Z3Exception as error:
            witness = Witness(WitnessStatus.UNAVAILABLE, f"z3 stops with an error: {error}")
    parts = (problem.is_inside_loop, problem.is_result, witness, problem.path)
    return Check(problem.name, problem.where, status, answers, example, *parts)


def readable(example: dict[str, str]) -> dict[str, str]:
    """Show `x=None` instead of `x is None=True`, and then no other part of `x`."""

    def is_part(name: str, owner: str) -> bool:
        return f"{name}.".startswith(f"{owner}.")

    conditions = {name: name.removesuffix(NONE) for name in example if name.endswith(NONE)}
    values = {name: value for name, value in example.items() if name not in conditions}
    empty = {owner for name, owner in conditions.items() if example[name] == "True"}
    for owner in empty:
        values = {name: value for name, value in values.items() if not is_part(name, owner)}
        if not any(is_part(owner, other) for other in empty - {owner}):
            values[owner] = "None"
    for name, owner in sorted(conditions.items(), reverse=True):  # first the fields of an object
        is_shown = any(is_part(part, owner) for part in values)  # so it is not None
        if not is_shown and not any(is_part(owner, other) for other in empty):
            values[name] = "False"
    return dict(sorted(values.items()))


def show(value: Term, texts: Sequence[str]) -> str:
    if z3.is_expr(value) and is_member(value):
        return member_name(value)
    return f'"{text_of(value, texts)}"' if z3.is_bv_value(value) else str(value)


def combine(first: Answer, second: Answer) -> Status:
    answers = {first, second}
    if answers == {Answer.PROVED}:
        return Status.PROVED
    if answers == {Answer.PROVED, Answer.REFUTED}:
        return Status.CONFLICT
    return Status.REFUTED if Answer.REFUTED in answers else Status.OPEN


def ask_cvc5(problem: str, timeout_ms: int) -> Answer:
    """Solve one SMT-LIB problem. Anything except one clear answer counts as no answer."""
    [text] = second.ask([problem], timeout_ms)
    return ANSWERS.get(text, Answer.UNKNOWN)
