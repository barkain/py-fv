"""Run the code and the model with generated inputs, and compare the results.

This is a finite observation and never a proof. It does not use the translation, so it also finds
errors in Python that the proof does not support. The command cannot start it yet, because the
registration of a case has no protected plan. `docs/TESTS.md` explains the inputs and the results.
"""

import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field, replace
from math import ceil
from typing import Any

from pyfv.config import Case
from pyfv.domain import Domain, Question
from pyfv.generator import VERSION, GeneratorError, Plan, Row, Sample, generate, smaller, weight
from pyfv.inputs import Input
from pyfv.limits import SECONDS
from pyfv.outcome import RAISED, RETURNED, Data, is_comparable, is_different, shown
from pyfv.replay import CODE, MODEL, Answer, Outcome, TimeOver, TrialError, ask, run_both, run_twice
from pyfv.reporting import versions
from pyfv.snapshot import Tree
from pyfv.strict_json import read_as
from pyfv.trial import UNKNOWN
from pyfv.witness import (
    MOST_DIGITS,
    TOO_BIG,
    Exact,
    Parameter,
    WitnessError,
    arguments_as_data,
    check_arguments,
)
from pyfv.witness import problem_with as problem_of_value
from pyfv.worker import Identity

MOST_IN_JSON = 2**53  # many programs cannot read a larger number exactly
SEARCH_SECONDS = 10  # for a smaller input, after the case has already failed

# The outcomes of the method `test` in `gate`.
TESTED, MISMATCH, MODEL_ERROR = "TESTED", "MISMATCH", "MODEL_ERROR"
EXHAUSTED, ERROR = "EXHAUSTED", "ERROR"


@dataclass(frozen=True, slots=True)
class Finding:
    """One reason why the case does not pass, with the first input that shows it."""

    outcome: str
    reason: str
    arguments: Row | None = None
    model: Data | None = None
    code: Data | None = None
    original: Row | None = None  # the input of the run, if py-fv found a smaller one
    is_unstable: bool = False  # a function did not always do the same


@dataclass(frozen=True, slots=True)
class GeneratedRun:
    plan: Plan
    findings: tuple[Finding, ...]
    sample: Sample | None = None  # None if the functions did not run with all inputs
    regressions: int = 0  # the saved inputs that ran
    replay: str = "none"  # the fact for `gate`

    @property
    def outcomes(self) -> tuple[str, ...]:
        """Return the evidence for `gate`. Without an input, nothing was tested."""
        if not self.findings and self.sample and self.sample.rows:
            return (TESTED,)
        return tuple(dict.fromkeys(finding.outcome for finding in self.findings)) or (ERROR,)


class RunError(Exception):
    """The run cannot start or continue."""


@dataclass(slots=True)
class Subject:
    """One case, and everything that its functions did.

    An answer counts from the moment when it arrives, and all conclusions use the complete record.
    So a later run, another input or a failure cannot hide it.
    """

    tree: Tree
    case: Case
    domain: Domain
    saved: dict[Row, list[Input]]
    # For the model and for the code: the different outcomes of each input, and all functions of the
    # project that ran.
    outcomes: dict[str, dict[Row, list[Data]]] = field(
        default_factory=lambda: {MODEL: {}, CODE: {}}
    )
    used: dict[str, dict[str, str]] = field(default_factory=lambda: {MODEL: {}, CODE: {}})
    failures: list[Finding] = field(default_factory=list)  # runs without an answer

    @property
    def identity(self) -> Identity:
        return Identity(files=self.domain.files, functions=self.domain.functions)

    def add(self, name: str, rows: Sequence[Row], answer: Answer) -> None:
        self.used[name] |= answer.used
        for row, outcome in zip(rows, answer.outcomes, strict=True):
            known = self.outcomes[name].setdefault(row, [])
            if outcome not in known:
                known.append(outcome)

    def run_twice(self, rows: Sequence[Row], seconds: Callable[[], int]) -> bool:
        """Return True if all answers arrived."""
        runs = run_twice(self.tree, self.case, self.identity, rows, seconds, self.add)
        problems = (ran.problem for ran in runs if ran.problem)
        reason = next((text for outcome, text in problems if outcome is Outcome.FAILED), None)
        if reason is not None:
            self.fail(reason, rows)
        return reason is None

    def run_once(self, rows: Sequence[Row], seconds: Callable[[], int]) -> None:
        run_both(self.tree, self.case, self.identity, rows, seconds, self.add)

    def fail(self, reason: str, rows: Sequence[Row] = ()) -> None:
        self.failures.append(Finding(ERROR, reason, rows[0] if len(rows) == 1 else None))

    def problems(self) -> list[Finding]:
        """Return the reasons why the runs show nothing."""
        for name, used in self.used.items():
            if UNKNOWN in used:
                reason = f"{name} uses {used[UNKNOWN]}, and nobody knows if both functions use it"
                return [*self.failures, Finding(ERROR, reason)]
        used = self.used[MODEL]
        shared = {used[place] for place in used.keys() & self.used[CODE].keys()}
        if not shared:
            return self.failures
        reason = f"both functions use {', '.join(sorted(shared))}, so nothing compares it"
        return [*self.failures, Finding(ERROR, reason)]

    def findings(self) -> list[Finding]:
        """Return everything that is wrong. A function that is not stable comes first."""
        rows = self.outcomes[MODEL] | self.outcomes[CODE]
        found = [*self.problems(), *(finding for row in rows for finding in self.check(row))]
        return sorted(found, key=lambda finding: not finding.is_unstable)

    def check(self, row: Row) -> list[Finding]:
        models, codes = (self.outcomes[name].get(row, []) for name in (MODEL, CODE))
        model, code = next(iter(models), None), next(iter(codes), None)
        found = []
        for name, outcomes in ((MODEL, models), (CODE, codes)):
            if len(outcomes) > 1:  # at least one of them is not the correct one
                reason = f"{name} {shown(outcomes[0])}, and then it {shown(outcomes[1])}"
                found.append(Finding(MISMATCH, reason, row, model, code, is_unstable=True))
        for outcome in models:
            if problem := self.problem_with_model(row, outcome):
                found.append(Finding(MODEL_ERROR, problem, row, outcome, code))
        if not found and model and code and is_different(model, code):
            reason = f"the model {shown(model)}, and the code {shown(code)}"
            found.append(Finding(MISMATCH, reason, row, model, code))
        return found

    def problem_with_model(self, row: Row, model: Data) -> str | None:
        """Return the reason why nothing can agree with the model.

        The code has the same type for its result. So an equal result is also correct for its type.
        """
        if not is_comparable(model):
            return f"nothing to compare with: the model {shown(model)}"
        if problem := problem_of_value(value_of(model[RETURNED]), self.domain.result):
            return f"the model {shown(model)}, but {problem}"
        for given in self.saved.get(row, ()):
            if given.expected is not None and is_different(model, given.expected):
                return f"the model {shown(model)}, but in {given.file} it {shown(given.expected)}"
        return None


def run_tests(
    tree: Tree,
    case: Case,
    plan: Plan = Plan(),  # noqa: B008 (it never changes)
    saved: Sequence[Input] = (),
    specification: str | None = None,
) -> GeneratedRun:
    """Run all saved inputs and the complete plan. Only then a case is `TESTED`.

    `specification` is the hash of the present model. Each saved input must have the same one.
    """
    try:
        left = clock(plan.seconds)
        domain = read_domain(tree, case, left())
        sample = generate(domain.parameters, plan)
        known = regressions_in(saved, specification, domain.parameters)
    except (RunError, TrialError, GeneratorError) as error:
        return GeneratedRun(plan, (Finding(ERROR, str(error)),))

    subject = Subject(tree, case, domain, known)
    subject.run_twice([*dict.fromkeys([*known, *sample.rows])], left)
    if is_over(left):  # the last process can have a little more time than the case
        subject.fail(f"the time of {plan.seconds} seconds is over")
    is_complete = not subject.problems()
    difference = confirm(subject) if is_complete else None
    found = [*([difference] if difference else []), *subject.findings()]
    fact = "none"
    if any(finding.outcome == MISMATCH for finding in found):
        fact = "confirmed" if difference else "unavailable"
    if any(finding.is_unstable for finding in found):
        fact = "unstable"
    if not is_complete:
        return GeneratedRun(plan, first_of_each(found), replay=fact)
    if len(sample.rows) < plan.samples and not sample.has_all:
        reason = f"only {len(sample.rows)} of {plan.samples} different inputs after max_attempts"
        found.append(Finding(EXHAUSTED, reason))
    return GeneratedRun(plan, first_of_each(found), sample, len(saved), fact)


def first_of_each(findings: Sequence[Finding]) -> tuple[Finding, ...]:
    """Keep one example for each kind of problem."""
    kinds = dict[tuple[str, bool], Finding]()
    for finding in findings:
        kinds.setdefault((finding.outcome, finding.is_unstable), finding)
    return tuple(kinds.values())


def clock(seconds: int) -> Callable[[], int]:
    """Return a function that gives the rest of the time. All processes together have one limit."""
    end = time.monotonic() + seconds

    def left() -> int:
        if (rest := end - time.monotonic()) <= 0:
            raise TimeOver(f"the time of {seconds} seconds is over")
        return ceil(rest)

    return left


def is_over(left: Callable[[], int]) -> bool:
    try:
        left()
    except TimeOver:
        return True
    return False


def read_domain(tree: Tree, case: Case, seconds: int) -> Domain:
    if case.rules is not None:  # a test without them would look like a check of the rules
        raise RunError("the generated tests cannot check the rules of a case yet")
    content = ask(Question(uuid.uuid4().hex, tree, case, seconds), show=True)
    try:
        found: Domain = read_as(Domain, content.get("domain"))
    except ValueError as error:
        raise RunError(f"the answer about the types is not valid: {error}") from error
    return found


def regressions_in(
    saved: Sequence[Input], specification: str | None, parameters: Sequence[Parameter]
) -> dict[Row, list[Input]]:
    """Return the input of each file. One that cannot run stops the test, and is never ignored."""
    found = dict[Row, list[Input]]()
    for given in saved:
        if given.specification != specification:
            raise RunError(f"{given.file}: the model, a rule or a type changed since then")
        if given.arguments is None:
            raise RunError(f"{given.file}: {given.problem or 'it has no exact input'}")
        try:
            found.setdefault(check_arguments(given.arguments, parameters), []).append(given)
        except WitnessError as error:
            raise RunError(f"{given.file}: {error}") from error
    return found


def value_of(data: Data) -> Exact | None:
    value: Exact | None = data.get("value")
    if type(value) is not str or data["type"] != "int":
        return value
    if len(value.removeprefix("-")) > MOST_DIGITS:  # Python cannot always read such a number
        return -TOO_BIG if value.startswith("-") else TOO_BIG  # and each limit is nearer to zero
    return int(value)


# --- After a failure -------------------------------------------------------------------------


def confirm(subject: Subject) -> Finding | None:
    """Return the simplest input that shows the same difference again, alone in new processes."""
    found = subject.findings()
    different = [finding for finding in found if finding.outcome == MISMATCH]
    if not different or any(finding.is_unstable for finding in different):
        return None
    small = search(subject, different)
    is_complete = subject.run_twice([row_in(small)], lambda: SECONDS)
    if not is_complete or any(finding.is_unstable for finding in subject.findings()):
        return None
    first = different[0]
    return replace(small, original=None if small is first else first.arguments)


def search(subject: Subject, different: Sequence[Finding]) -> Finding:
    """Return the simplest input that shows the same kind of failure as the first one.

    Each round tries many simpler inputs in one process for each function.
    """

    def weight_of(finding: Finding) -> int:
        return weight(row_in(finding), subject.domain.parameters)

    def best_of(found: Sequence[Finding]) -> Finding | None:
        same = [f for f in found if f.outcome == MISMATCH and error_of(f) == error]
        return min(same, key=weight_of, default=None)

    error, left = error_of(different[0]), clock(SEARCH_SECONDS)
    best, found = different[0], best_of(different)
    while found:
        best = found
        rows = smaller(row_in(best), subject.domain.parameters)
        try:
            if rows:
                subject.run_once(rows, left)
        except TimeOver:  # the end of the search says nothing about the functions
            break
        except TrialError as problem:
            subject.fail(str(problem))
            break
        found = best_of([finding for row in rows for finding in subject.check(row)])
    return best


def row_in(finding: Finding) -> Row:
    assert finding.arguments is not None
    return finding.arguments


def error_of(finding: Finding) -> str | None:
    """Return which error the code raises, if it raises one. Another error is another defect."""
    return (finding.code or {}).get(RAISED)


# --- Data ------------------------------------------------------------------------------------


def as_data(tested: GeneratedRun) -> dict[str, Any]:
    """Return a form for JSON. The seed alone is not enough to run a failure again."""
    sample = tested.sample
    size = sample.size if sample else None

    def arguments(row: Row | None) -> list[dict[str, Any]] | None:
        return None if row is None else arguments_as_data(row)

    return {
        "outcomes": [*tested.outcomes],
        "replay": tested.replay,
        "plan": asdict(tested.plan),
        "versions": {"generator": VERSION, **versions()},
        "regressions": tested.regressions,
        "sample": sample
        and {
            "unique": len(sample.rows),
            "domain_size": size if size is not None and size <= MOST_IN_JSON else None,
            "edges": sample.edges,
            "attempts": sample.attempts,
            "rejected": sample.rejected,
            "duplicates": sample.duplicates,
        },
        "findings": [
            {
                "outcome": finding.outcome,
                "reason": finding.reason,
                "arguments": arguments(finding.arguments),
                "model": finding.model,
                "code": finding.code,
                "original": arguments(finding.original),
            }
            for finding in tested.findings
        ],
    }
