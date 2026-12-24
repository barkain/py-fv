"""The math code in the README must give the answer that its comment shows."""

import re
from pathlib import Path

import pytest
import z3

from pyfv.solve import ANSWERS, ask_cvc5

README = (Path(__file__).parent.parent / "README.md").read_text()
PROBLEMS = re.findall(r"```smt2\n(.*?)```", README, re.DOTALL)


def test_readme_shows_a_proof_and_a_counterexample() -> None:
    assert [p.rsplit("; ", 1)[-1].strip() for p in PROBLEMS] == ["unsat", "sat"]


@pytest.mark.parametrize("problem", PROBLEMS)
def test_readme_math_code(problem: str) -> None:
    expected = problem.rsplit("; ", 1)[-1].strip()
    solver = z3.Solver(ctx=z3.Context())  # z3 would copy these definitions into other goals
    solver.from_string(problem)
    assert str(solver.check()) == expected
    assert ask_cvc5(problem, 5_000) is ANSWERS[expected]
