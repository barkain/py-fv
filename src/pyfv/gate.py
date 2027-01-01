"""Decide what can happen to a change: strict rules for a protected CI job.

This module only applies rules to facts. It runs no check, reads no file and calls no service. The
option `--gate` uses it, and `facts` collects the facts. `docs/GATE.md` describes the rules.

Nothing passes by silence. A result is a success only if it is the one positive outcome of its
method, and a value that the rules do not know stops the change.
"""

from collections import Counter
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Any


class Action(StrEnum):
    """What happens next. Only ELIGIBLE permits a merge."""

    HOLD = "hold"  # evidence is missing or not valid
    INVESTIGATE = "investigate"  # a person must find the reason of a failure
    REPAIR = "repair"  # the code is wrong for a known input, so an agent can try to correct it
    REVIEW = "review"  # an owner must approve a changed specification
    ELIGIBLE = "eligible"


class Reason(StrEnum):
    INVALID_FACT = "invalid_fact"
    INVALID_PLAN = "invalid_plan"
    INVALID_RESULT = "invalid_result"
    MISSING_RESULT = "missing_result"
    UNEXPECTED_RESULT = "unexpected_result"
    DUPLICATE_RESULT = "duplicate_result"
    NOT_CHECKED = "not_checked"
    REPORT_NOT_VALID = "report_not_valid"
    BASE_UNAVAILABLE = "base_unavailable"
    CONTRADICTION = "contradiction"
    UNSTABLE_REPLAY = "unstable_replay"
    NO_REPLAY = "no_replay"
    FAILED_CHECK = "failed_check"
    SPECIFICATION_CHANGED_TOO = "specification_changed_too"
    DIFFERENCE = "difference"
    NEEDS_APPROVAL = "needs_approval"
    PASSED = "passed"
    UNCHANGED = "unchanged"
    APPROVED = "approved"


# The order is important: the first action with a finding is the decision.
REASONS: dict[Action, tuple[Reason, ...]] = {
    Action.HOLD: (
        Reason.INVALID_FACT,
        Reason.INVALID_PLAN,
        Reason.INVALID_RESULT,
        Reason.MISSING_RESULT,
        Reason.UNEXPECTED_RESULT,
        Reason.DUPLICATE_RESULT,
        Reason.NOT_CHECKED,
        Reason.REPORT_NOT_VALID,
        Reason.BASE_UNAVAILABLE,
    ),
    Action.INVESTIGATE: (
        Reason.CONTRADICTION,
        Reason.UNSTABLE_REPLAY,
        Reason.NO_REPLAY,
        Reason.FAILED_CHECK,
        Reason.SPECIFICATION_CHANGED_TOO,
    ),
    Action.REPAIR: (Reason.DIFFERENCE,),
    Action.REVIEW: (Reason.NEEDS_APPROVAL,),
    Action.ELIGIBLE: (Reason.PASSED, Reason.UNCHANGED, Reason.APPROVED),
}
ACTIONS = {reason: action for action, reasons in REASONS.items() for reason in reasons}
RANKS = {reason: rank for rank, reason in enumerate(ACTIONS)}

METHODS = {"case": ("prove", "test"), "system": ("tlc",)}

# What each outcome of a method means. No other outcome is valid.
NOT_RUN = {"ERROR": Reason.NOT_CHECKED, "NOT_CHECKED": Reason.NOT_CHECKED}
OUTCOMES: dict[str, dict[str, Reason]] = {
    "prove": NOT_RUN
    | {
        "PROVED": Reason.PASSED,
        "REFUTED": Reason.DIFFERENCE,
        "OPEN": Reason.FAILED_CHECK,
        "CONFLICT": Reason.CONTRADICTION,
        "UNSUPPORTED": Reason.FAILED_CHECK,
    },
    "test": NOT_RUN
    | {
        "TESTED": Reason.PASSED,
        "MISMATCH": Reason.DIFFERENCE,
        "EXHAUSTED": Reason.FAILED_CHECK,
        "MODEL_ERROR": Reason.FAILED_CHECK,
    },
    "tlc": NOT_RUN
    | {
        "CHECKED": Reason.PASSED,
        "VIOLATION": Reason.FAILED_CHECK,
        "WARNING": Reason.FAILED_CHECK,
        "ZERO_STATES": Reason.FAILED_CHECK,
        "OPEN": Reason.FAILED_CHECK,
        "UNSUPPORTED": Reason.FAILED_CHECK,
    },
}

INTEGRITY = ("valid", "partial", "incomplete", "stale")
CHANGED = ("changed", "weakened", "bootstrap")
COMPARISONS = ("unchanged", "unavailable", *CHANGED)
APPROVALS = ("none", "label", "stale", "owner", "reduction")
REPLAYS = ("none", "confirmed", "unavailable", "unstable", "contradicts_proof")


@dataclass(frozen=True, slots=True, order=True)
class Obligation:
    """One method that must succeed for one case or system."""

    project: str  # the path from the root of the repository
    kind: str
    name: str
    method: str


@dataclass(frozen=True, slots=True)
class Evidence:
    """The result of one method, with each different cause of a failure.

    A failed proof can contain a refuted goal and also an open one. Then both outcomes belong here.
    """

    obligation: Obligation
    outcomes: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Facts:
    """Everything that the decision needs. A trusted program must collect it.

    The facts can come from another process, so `decide` checks the form of each field.
    """

    plan: tuple[Obligation, ...] | list[Obligation]
    evidence: tuple[Evidence, ...] | list[Evidence]
    integrity: str  # does the report describe this version, completely?
    comparison: str  # of the specification with the approved one
    approval: str  # of exactly this change of the specification
    replay: str  # of the inputs for which the code and the model differ


@dataclass(frozen=True, slots=True)
class Finding:
    reason: Reason
    detail: str
    obligation: Obligation | None = None

    @property
    def action(self) -> Action:
        return ACTIONS[self.reason]


@dataclass(frozen=True, slots=True)
class Decision:
    """The exit code describes the checks. It does not depend on an approval."""

    exit_code: int
    action: Action
    findings: tuple[Finding, ...]  # all of them, and the most important one is the first


def decide(facts: Facts) -> Decision:
    found = {*about_facts(facts)}
    # Copy both containers one time. Python can read an iterator only once, so another rule would
    # see an empty plan.
    facts = replace(facts, plan=copy_of(facts.plan), evidence=copy_of(facts.evidence))
    found |= {*about_plan(facts), *about_evidence(facts), *about_change(facts)}
    findings = tuple(sorted(found, key=order))
    action = findings[0].action
    match action:
        case Action.HOLD:
            exit_code = 2
        case Action.INVESTIGATE | Action.REPAIR:
            exit_code = 1
        case _:
            exit_code = 0 if facts.comparison == "unchanged" else 3
    return Decision(exit_code, action, findings)


def order(finding: Finding) -> tuple[int, bool, Obligation | None, str]:
    """Sort by the importance, and then by the parts of the obligation."""
    return RANKS[finding.reason], finding.obligation is None, finding.obligation, finding.detail


def copy_of[T](items: Sequence[T]) -> tuple[T, ...]:
    """Copy a list or a tuple. `about_facts` rejects another object, so its copy can be empty."""
    return tuple(items) if is_container(items) else ()


def about_facts(facts: Facts) -> Iterator[Finding]:
    for name, items in (("plan", facts.plan), ("evidence", facts.evidence)):
        if not is_container(items):
            detail = f"{name} must be a list or a tuple, and not {type(items).__name__}"
            yield Finding(Reason.INVALID_FACT, detail)
    for name, value, known in (
        ("integrity", facts.integrity, INTEGRITY),
        ("comparison", facts.comparison, COMPARISONS),
        ("approval", facts.approval, APPROVALS),
        ("replay", facts.replay, REPLAYS),
    ):
        if not is_one_of(value, known):
            yield Finding(Reason.INVALID_FACT, f"{name} has the unknown value {value!r}")
    if is_one_of(facts.integrity, INTEGRITY) and facts.integrity != "valid":
        yield Finding(Reason.REPORT_NOT_VALID, f"the report is {facts.integrity}")


def about_plan(facts: Facts) -> Iterator[Finding]:
    if not facts.plan:
        yield Finding(Reason.INVALID_PLAN, "no check is required")
    for obligation in facts.plan:
        if not is_valid(obligation):
            yield Finding(Reason.INVALID_PLAN, f"this obligation is not valid: {obligation!r}")
    for obligation, number in Counter(filter(is_valid, facts.plan)).items():
        if number > 1:
            yield Finding(Reason.INVALID_PLAN, "the plan contains it more than once", obligation)


def about_evidence(facts: Facts) -> Iterator[Finding]:
    plan = {obligation for obligation in facts.plan if is_valid(obligation)}
    valid = [item for item in facts.evidence if has_valid_form(item)]
    if len(valid) != len(facts.evidence):
        yield Finding(Reason.INVALID_RESULT, "a result does not have the correct form")

    numbers = Counter(item.obligation for item in valid)
    for obligation in plan - numbers.keys():
        yield Finding(Reason.MISSING_RESULT, "there is no result", obligation)
    for obligation, number in numbers.items():
        if obligation not in plan:
            yield Finding(Reason.UNEXPECTED_RESULT, "the plan does not contain it", obligation)
        if number > 1:
            yield Finding(Reason.DUPLICATE_RESULT, "there is more than one result", obligation)
    for item in valid:
        yield from about_outcomes(item)
    yield from about_differences(facts, valid)


def about_outcomes(item: Evidence) -> Iterator[Finding]:
    known = OUTCOMES[item.obligation.method]
    for outcome in item.outcomes:
        reason = known.get(outcome, Reason.INVALID_RESULT)
        if reason is Reason.PASSED and len(item.outcomes) > 1:  # a success has no other outcome
            reason = Reason.INVALID_RESULT
        yield Finding(reason, f"the outcome is {outcome}", item.obligation)


def about_differences(facts: Facts, evidence: Sequence[Evidence]) -> Iterator[Finding]:
    """Look at the inputs for which the code and the model differ."""
    different = [
        item.obligation
        for item in evidence
        if any(is_difference(item.obligation.method, outcome) for outcome in item.outcomes)
    ]
    proved = {
        (item.obligation.project, item.obligation.name)
        for item in evidence
        if item.obligation.method == "prove" and "PROVED" in item.outcomes
    }
    for obligation in different:
        if (obligation.project, obligation.name) in proved:
            detail = "the code and the model differ, and a proof says that they are equal"
            yield Finding(Reason.CONTRADICTION, detail, obligation)
        if is_one_of(facts.comparison, CHANGED):  # the code or the specification can be wrong
            detail = "the check fails, and the specification also changed"
            yield Finding(Reason.SPECIFICATION_CHANGED_TOO, detail, obligation)

    match facts.replay:
        case "contradicts_proof":
            yield Finding(Reason.CONTRADICTION, "a saved input contradicts a proof")
        case "unstable":
            yield Finding(Reason.UNSTABLE_REPLAY, "an input does not always give the same results")
        case "unavailable":
            yield Finding(Reason.NO_REPLAY, "an input cannot run")
        case "none" if different:
            yield Finding(Reason.NO_REPLAY, "no replay confirms the difference")
        case "confirmed" if not different:
            detail = "a replay confirms a difference, and no result contains it"
            yield Finding(Reason.CONTRADICTION, detail)


def about_change(facts: Facts) -> Iterator[Finding]:
    """Look at the change of the specification. An approval never changes a failed check."""
    if facts.comparison == "unchanged":
        yield Finding(Reason.UNCHANGED, "the specification did not change")
    elif facts.comparison == "unavailable":
        detail = "a part of the comparison with the base version is missing"
        yield Finding(Reason.BASE_UNAVAILABLE, detail)
    elif is_one_of(facts.comparison, CHANGED):
        # A reduction also contains the normal approval, but not the other way round.
        enough = ("reduction",) if facts.comparison == "weakened" else ("owner", "reduction")
        if is_one_of(facts.approval, enough):
            yield Finding(Reason.APPROVED, f"the approval is {facts.approval}")
        else:
            detail = f"the comparison is {facts.comparison}, and the approval is {facts.approval}"
            yield Finding(Reason.NEEDS_APPROVAL, detail)


def is_difference(method: str, outcome: str) -> bool:
    return OUTCOMES[method].get(outcome) is Reason.DIFFERENCE


def is_container(value: Any) -> bool:
    return isinstance(value, (list, tuple))


def is_one_of(value: Any, known: Sequence[str]) -> bool:
    return isinstance(value, str) and value in known


def is_valid(obligation: Any) -> bool:
    if not isinstance(obligation, Obligation):
        return False
    parts = (obligation.project, obligation.kind, obligation.name, obligation.method)
    if not all(isinstance(part, str) and part for part in parts):
        return False
    return obligation.method in METHODS.get(obligation.kind, ())


def has_valid_form(item: Any) -> bool:
    return (
        isinstance(item, Evidence)
        and is_valid(item.obligation)
        and isinstance(item.outcomes, tuple)
        and len(item.outcomes) > 0
        and all(isinstance(outcome, str) for outcome in item.outcomes)
    )
