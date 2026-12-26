"""Put exact inputs into goals, in a process of its own.

This is a calculation, and nothing searches. But z3 stops its process if there is not enough memory.
The checker must still give its answer then, so it never does this work itself.
"""

import json
import pickle
import subprocess
import sys
from collections.abc import Iterable, Sequence
from contextlib import suppress
from itertools import groupby
from operator import itemgetter
from typing import Any

import z3

from pyfv.cli import program
from pyfv.isolation import new_state
from pyfv.solve import Problem
from pyfv.witness import Argument, Parameter, breaks

type Question = tuple[int, tuple[Argument, ...]]  # the number of a goal, and an input


class EvaluationError(RuntimeError):
    """The process of z3 gave no complete answer."""


# --- The process of the checker --------------------------------------------------------------


def broken_goals(
    problems: Sequence[Problem], parameters: Sequence[Parameter], questions: Iterable[Question]
) -> set[Question]:
    """Return each question for which the goal is false."""
    asked = sorted(dict.fromkeys(questions), key=itemgetter(0))
    if not asked:
        return set()
    texts = {number: problems[number].text for number, _ in asked}
    request = pickle.dumps((texts, tuple(parameters), asked))
    command = [sys.executable, "-I", "-c", program("evaluation")]
    run = subprocess.run(command, input=request, capture_output=True, check=False)
    if run.returncode != 0:
        lines = run.stderr.decode(errors="replace").splitlines()
        reason = f": {lines[-1]}" if lines else ""
        raise EvaluationError(f"z3 stops with the exit code {run.returncode}{reason}")
    answers = None
    with suppress(ValueError):
        answers = json.loads(run.stdout)
    if type(answers) is not list or [type(answer) for answer in answers] != [bool] * len(asked):
        raise EvaluationError("z3 gave no complete answer")
    return {question for question, is_broken in zip(asked, answers, strict=True) if is_broken}


# --- The process of z3 -----------------------------------------------------------------------


def main() -> int:
    texts, parameters, asked = pickle.loads(sys.stdin.buffer.read())
    answers = list[bool]()
    for number, questions in groupby(asked, key=itemgetter(0)):
        claims = claims_of(texts[number])
        answers += [breaks(claims, arguments, parameters) for _, arguments in questions]
        del claims  # each state needs many megabytes, so never keep two of them
    print(json.dumps(answers), flush=True)
    return 0


def claims_of(text: str) -> Any:
    solver = z3.Solver(ctx=new_state())
    solver.from_string(text)
    return solver.assertions()
