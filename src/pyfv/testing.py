"""Run the code and the model with generated inputs, and compare the results.

This is a finite observation and never a proof. It does not use the translation, so it also finds
errors in Python that the proof does not support. The command cannot start it yet, because the
registration of a case has no protected plan. `docs/TESTS.md` explains the inputs and the results.
"""

import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, replace
from math import ceil
from typing import Any

from pyfv.config import Case
from pyfv.domain import Domain, Question
from pyfv.generator import VERSION, GeneratorError, Plan, Row, Sample, generate, smaller, weight
from pyfv.inputs import Input
from pyfv.limits import SECONDS
from pyfv.outcome import RAISED, RETURNED, Data, is_comparable, is_different, shown
from pyfv.replay import Outcome, Runs, TrialError, ask, run_both, run_twice
from pyfv.reporting import versions
from pyfv.snapshot import Tree
from pyfv.strict_json import read_as
from pyfv.witness import Exact, Parameter, WitnessError, arguments_as_data, check_arguments
from pyfv.witness import problem_with as problem_of_value
from pyfv.worker import Identity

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
        identity = Identity(files=domain.files, functions=domain.functions)
        sample = generate(domain.parameters, plan)
        known = regressions_in(saved, specification, domain.parameters)
        rows = [*dict.fromkeys([*known, *sample.rows])]
        runs = run_twice(tree, case, identity, rows, left, permits_shared=False)
        for outcome, reason in (ran.problem for ran in runs if ran.problem):
            if outcome is Outcome.FAILED:  # nobody knows what the functions do
                raise RunError(reason)
    except (RunError, TrialError, GeneratorError) as error:
        return GeneratedRun(plan, (Finding(ERROR, str(error)),))

    pairs = zip(rows, runs, strict=True)
    failed = [found for row, ran in pairs if (found := check(row, ran, domain, known.get(row, ())))]
    failed.sort(key=lambda finding: not finding.is_unstable)  # it makes each other one uncertain
    findings = {finding.outcome: finding for finding in reversed(failed)}
    fact = "none"
    if MISMATCH in findings:
        findings[MISMATCH], fact = confirm(tree, case, identity, domain, failed)
    if len(sample.rows) < plan.samples and not sample.has_all:
        reason = f"only {len(sample.rows)} of {plan.samples} different inputs after max_attempts"
        findings[EXHAUSTED] = Finding(EXHAUSTED, reason)
    return GeneratedRun(plan, tuple(findings.values()), sample, len(saved), fact)


def clock(seconds: int) -> Callable[[], int]:
    """Return a function that gives the rest of the time. All processes together have one limit."""
    end = time.monotonic() + seconds

    def left() -> int:
        if (rest := end - time.monotonic()) <= 0:
            raise TrialError(f"the time of {seconds} seconds is over")
        return ceil(rest)

    return left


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


# --- One input -------------------------------------------------------------------------------


def check(row: Row, runs: Runs, domain: Domain, saved: Sequence[Input] = ()) -> Finding | None:
    model, code = runs.model, runs.code
    if runs.problem or model is None or code is None:
        outcome, reason = runs.problem or (Outcome.FAILED, "a function did not run")
        if outcome is Outcome.UNSTABLE:  # at least one of its results is not the correct one
            return Finding(MISMATCH, reason, row, model, code, is_unstable=True)
        return Finding(ERROR, reason, row)
    if problem := problem_with_model(model, domain.result):
        return Finding(MODEL_ERROR, problem, row, model, code)
    for given in saved:
        if given.expected is not None and is_different(model, given.expected):
            reason = f"the model {shown(model)}, but in {given.file} it {shown(given.expected)}"
            return Finding(MODEL_ERROR, reason, row, model, code)
    if is_different(model, code):
        reason = f"the model {shown(model)}, and the code {shown(code)}"
        return Finding(MISMATCH, reason, row, model, code)
    return None


def problem_with_model(model: Data, result: Parameter) -> str | None:
    """Return the reason why nothing can agree with the model.

    The code has the same type for its result. So an equal result is also correct for its type.
    """
    if not is_comparable(model):
        return f"nothing to compare with: the model {shown(model)}"
    problem = problem_of_value(value_of(model[RETURNED]), result)
    return problem and f"the model {shown(model)}, but {problem}"


def value_of(data: Data) -> Exact | None:
    value: Exact | None = data.get("value")
    return int(value) if value is not None and data["type"] == "int" else value


# --- After a failure -------------------------------------------------------------------------


def confirm(
    tree: Tree, case: Case, identity: Identity, domain: Domain, failed: Sequence[Finding]
) -> tuple[Finding, str]:
    """Look for a smaller input, and run it again alone. Return the finding and the replay fact."""
    [first, *_] = different = [finding for finding in failed if finding.outcome == MISMATCH]
    if first.is_unstable:
        return first, "unstable"
    small = search(tree, case, identity, domain, different)
    for found in [first] if small is first else [small, first]:
        [runs] = run_twice(tree, case, identity, [row_in(found)], lambda: SECONDS)
        if runs == Runs(found.model, found.code):  # exactly the same results, also in both runs
            original = None if found.arguments == first.arguments else first.arguments
            return replace(found, original=original), "confirmed"
    return first, "unstable"


def search(
    tree: Tree, case: Case, identity: Identity, domain: Domain, different: Sequence[Finding]
) -> Finding:
    """Return the simplest input that shows the same kind of failure as the first one.

    Each round tries many simpler inputs in one process for each function.
    """

    def weight_of(finding: Finding) -> int:
        return weight(row_in(finding), domain.parameters)

    def best_of(found: Sequence[Finding | None]) -> Finding | None:
        same = [f for f in found if f and f.outcome == MISMATCH and kind_of(f) == kind]
        return min(same, key=weight_of, default=None)

    kind, left = kind_of(different[0]), clock(SEARCH_SECONDS)
    best = different[0]
    found = best_of(different)
    while found:
        best = found
        rows = smaller(row_in(best), domain.parameters)
        try:
            ran = run_both(tree, case, identity, rows, left).outcomes if rows else []
        except TrialError:  # for example, one of these inputs never ends
            break
        found = best_of([check(r, Runs(*both), domain) for r, both in zip(rows, ran, strict=True)])
    return best


def row_in(finding: Finding) -> Row:
    assert finding.arguments is not None
    return finding.arguments


def kind_of(finding: Finding) -> tuple[bool, str | None]:
    """Return which error the code raises, if it raises one. Another error is another defect."""
    return finding.is_unstable, (finding.code or {}).get(RAISED)


# --- Data ------------------------------------------------------------------------------------


def as_data(tested: GeneratedRun) -> dict[str, Any]:
    """Return a form for JSON. The seed alone is not enough to run a failure again."""
    sample = tested.sample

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
            "domain_size": sample.size,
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
