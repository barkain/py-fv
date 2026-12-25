import itertools
import time

import pytest

import pyfv.solve
from pyfv import second
from pyfv.solve import Answer, Problem, Status, ask_cvc5, combine, solve

HEAD = "(declare-fun x () Int)"
TRUE_CLAIM = Problem("claim", "", f"{HEAD}(assert (> x 1))(assert (not (> (* x x) x)))(check-sat)")
FALSE_CLAIM = Problem("claim", "", f"{HEAD}(assert (> x 0))(assert (not (> (* x x) x)))(check-sat)")


def test_both_solvers_must_prove_a_goal() -> None:
    proved = {
        pair for pair in itertools.product(Answer, repeat=2) if combine(*pair) is Status.PROVED
    }
    assert proved == {(Answer.PROVED, Answer.PROVED)}


def test_true_and_false_claims() -> None:
    assert solve(TRUE_CLAIM, (), 5_000).status is Status.PROVED
    refuted = solve(FALSE_CLAIM, (), 5_000)
    assert refuted.status is Status.REFUTED
    assert set(refuted.answers.values()) == {Answer.REFUTED}
    assert refuted.example == {"x": "1"}


@pytest.mark.parametrize(
    ("problem", "wrong", "status"),
    [
        (FALSE_CLAIM, Answer.PROVED, Status.CONFLICT),
        (TRUE_CLAIM, Answer.REFUTED, Status.CONFLICT),
        (TRUE_CLAIM, Answer.UNKNOWN, Status.OPEN),
    ],
)
def test_one_wrong_solver_cannot_pass_a_goal(
    monkeypatch: pytest.MonkeyPatch, problem: Problem, wrong: Answer, status: Status
) -> None:
    monkeypatch.setattr(pyfv.solve, "ask_cvc5", lambda problem, timeout_ms: wrong)
    assert solve(problem, (), 5_000).status is status


@pytest.mark.parametrize(
    "problem",
    [
        "",
        "(assert false)",
        "(this is not smt-lib)",
        "(assert (= x 1))(check-sat)",
        "(assert false)(check-sat)(check-sat)",
    ],
)
def test_unclear_cvc5_output_is_never_a_proof(problem: str) -> None:
    assert ask_cvc5(problem, 1_000) is Answer.UNKNOWN


def test_cvc5_answers_in_the_right_order() -> None:
    problems = [p.text for p in (TRUE_CLAIM, FALSE_CLAIM)]
    broken = "(this is not smt-lib)"
    answers = list(second.ask([problems[0], broken, problems[1], problems[0]], 5_000))
    assert answers == ["unsat", "", "sat", "unsat"]
    assert list(second.ask([], 5_000)) == []


@pytest.mark.parametrize(
    "problem",
    ["time.sleep(60)", "os._exit(0)", "print('unsat')", "print([0, 'unsat'])", "print(1)"],
)
def test_cvc5_never_works_longer_than_its_limit(
    monkeypatch: pytest.MonkeyPatch, problem: str
) -> None:
    """cvc5 can ignore its own limit. Then a new process continues with the next goal."""
    fake = "import json, os, sys, time\n"
    fake += "for number, text in json.load(sys.stdin): exec(text)\n"
    monkeypatch.setattr(second, "program", lambda *_: fake)
    monkeypatch.setattr(second, "EXTRA_TIME", 1)
    right = "print(json.dumps([number, 'unsat']), flush=True)"
    start = time.monotonic()
    assert list(second.ask([right, problem, right], 100)) == ["unsat", "", "unsat"]
    assert time.monotonic() - start < 20
