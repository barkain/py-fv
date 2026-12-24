"""Decide goals with two independent solvers.

A goal counts as proved only if z3 and cvc5 both prove it. A wrong "proved" answer therefore
needs the same mistake in two separate programs.
"""

from dataclasses import dataclass
from enum import StrEnum

import cvc5
import z3

from pyfv.isolation import new_state
from pyfv.translate import Goal, Term, shown_name, text_of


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
    example: dict[str, str]  # values that break the claim


# The solvers look for values that break the claim, so "unsat" means proved.
ANSWERS = {"unsat": Answer.PROVED, "sat": Answer.REFUTED}


def solve(goal: Goal, timeout_ms: int) -> Check:
    # Each goal gets its own z3 state. Otherwise earlier goals change the search order, and the
    # same goal can sometimes run out of time.
    state = new_state()
    solver = z3.Solver(ctx=state)
    solver.set("timeout", timeout_ms)
    solver.add(*[p.translate(state) for p in (*goal.premises, z3.Not(goal.claim))])
    first = ANSWERS.get(str(solver.check()), Answer.UNKNOWN)
    example: dict[str, str] = {}
    if first is Answer.REFUTED:
        found = solver.model()
        example = {shown_name(d): show(found[d]) for d in sorted(found.decls(), key=str)}
    second = ask_cvc5(solver.to_smt2(), timeout_ms)
    status = combine(first, second)
    return Check(goal.name, goal.where, status, {"z3": first, "cvc5": second}, example)


def show(value: Term) -> str:
    return f'"{text_of(value)}"' if z3.is_bv_value(value) else str(value)


def combine(first: Answer, second: Answer) -> Status:
    answers = {first, second}
    if answers == {Answer.PROVED}:
        return Status.PROVED
    if answers == {Answer.PROVED, Answer.REFUTED}:
        return Status.CONFLICT
    return Status.REFUTED if Answer.REFUTED in answers else Status.OPEN


def ask_cvc5(problem: str, timeout_ms: int) -> Answer:
    """Solve one SMT-LIB problem. Anything except one clear answer counts as no answer."""
    solver = cvc5.Solver(cvc5.TermManager())
    solver.setLogic("ALL")
    solver.setOption("tlimit-per", str(timeout_ms))
    parser = cvc5.InputParser(solver)
    parser.setStringInput(cvc5.InputLanguage.SMT_LIB_2_6, problem, "goal")
    symbols = parser.getSymbolManager()
    output: list[str] = []
    try:
        while not (command := parser.nextCommand()).isNull():
            if text := str(command.invoke(solver, symbols)).strip():
                output.append(text)
    except RuntimeError:  # cvc5 could not read the problem
        return Answer.UNKNOWN
    return ANSWERS.get(output[0], Answer.UNKNOWN) if len(output) == 1 else Answer.UNKNOWN
