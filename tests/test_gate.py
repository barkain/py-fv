"""The strict rules for a CI job. No check runs here: the results are only data."""

import json
import os
import subprocess
import sys
from collections.abc import Callable, Iterator, Sequence
from dataclasses import replace
from itertools import permutations, product
from pathlib import Path
from typing import Any

import pytest

from pyfv.config import Case
from pyfv.gate import (
    ACTIONS,
    APPROVALS,
    COMPARISONS,
    INTEGRITY,
    OUTCOMES,
    REPLAYS,
    Action,
    Decision,
    Evidence,
    Facts,
    Obligation,
    Reason,
    decide,
)
from pyfv.proving import Report
from pyfv.reporting import Options, Run, Subject, as_json
from pyfv.solve import Check, Status

FOLDER = Path(__file__).parent
CASES = json.loads((FOLDER / "gate_cases.json").read_text())["cases"]
REPORTS = FOLDER.parent / "docs/reports"

SUCCESS = {"prove": "PROVED", "test": "TESTED", "tlc": "CHECKED"}


def obligation(key: str, project: str = "examples") -> Obligation:
    name, method = key.split(".")
    return Obligation(project, "system" if method == "tlc" else "case", name, method)


def facts(results: dict[str, str | None], **others: Any) -> Facts:
    """Require each key. A value None means that there is no result."""
    plan = tuple(obligation(key) for key in results)
    evidence = tuple(
        Evidence(obligation(key), (outcome,)) for key, outcome in results.items() if outcome
    )
    start = Facts(plan, evidence, "valid", "unchanged", "none", "none")
    return replace(start, **others)


def outcome_of(decision: Decision) -> tuple[int, Action]:
    return decision.exit_code, decision.action


def reasons(decision: Decision) -> set[Reason]:
    return {finding.reason for finding in decision.findings}


CLEAN = facts({"billing.prove": "PROVED", "job.prove": "PROVED", "job_queue.tlc": "CHECKED"})


# --- The rules -------------------------------------------------------------------------------


@pytest.mark.parametrize("case", CASES, ids=[f"{case['id']} {case['scenario']}" for case in CASES])
def test_decision_cases(case: dict[str, Any]) -> None:
    given = case["input"]
    found = decide(
        Facts(
            tuple(obligation(key) for key in given["required"]),
            tuple(Evidence(obligation(r["key"]), (r["status"],)) for r in given["results"]),
            given["integrity"],
            given["comparison"],
            given["approval"],
            given["replay"],
        )
    )
    expected = case["expected"]
    assert outcome_of(found) == (expected["effective_exit"], expected["action"])


def in_order(given: Facts) -> tuple[int, str]:
    """Follow the rules of docs/GATE.md one after the other, without a list of findings."""
    outcomes = {item.obligation: item.outcomes[0] for item in given.evidence}
    found = set(outcomes.values())
    if given.integrity != "valid" or given.comparison == "unavailable":
        return 2, "hold"
    if outcomes.keys() != set(given.plan) or found & {"ERROR", "NOT_CHECKED"}:
        return 2, "hold"
    differences = found & {"REFUTED", "MISMATCH"}
    others = found - {"PROVED", "TESTED", "CHECKED", "REFUTED", "MISMATCH"}
    if others or given.replay in ("unstable", "unavailable", "contradicts_proof"):
        return 1, "investigate"
    if differences:
        is_repair = given.replay == "confirmed" and given.comparison == "unchanged"
        return 1, "repair" if is_repair and "PROVED" not in found else "investigate"
    if given.replay == "confirmed":
        return 1, "investigate"
    if given.comparison == "unchanged":
        return 0, "eligible"
    needed = {"reduction"} if given.comparison == "weakened" else {"owner", "reduction"}
    return 3, "eligible" if given.approval in needed else "review"


def all_facts(states: Sequence[str] = INTEGRITY) -> Iterator[Facts]:
    """Return each combination of the values, for a case with two methods and for a system."""
    proofs, tests, systems = ([*OUTCOMES[method], None] for method in ("prove", "test", "tlc"))
    plans: list[dict[str, str | None]] = [
        *({"billing.prove": a, "billing.test": b} for a, b in product(proofs, tests)),
        *({"job_queue.tlc": outcome} for outcome in systems),
    ]
    for results in plans:
        for integrity, comparison in product(states, COMPARISONS):
            for approval, replay in product(APPROVALS, REPLAYS):
                yield facts(
                    results,
                    integrity=integrity,
                    comparison=comparison,
                    approval=approval,
                    replay=replay,
                )


def test_each_combination_follows_the_order_of_the_rules() -> None:
    different = [given for given in all_facts() if outcome_of(decide(given)) != in_order(given)]
    assert different[:1] == []


def test_an_approval_never_changes_the_exit_code() -> None:
    codes: dict[Facts, set[int]] = {}
    for given in all_facts():
        codes.setdefault(replace(given, approval="none"), set()).add(decide(given).exit_code)
    assert {len(found) for found in codes.values()} == {1}


def test_an_approved_change_keeps_the_exit_code_3() -> None:
    changed = replace(CLEAN, comparison="changed")
    waiting, approved = decide(changed), decide(replace(changed, approval="owner"))
    assert outcome_of(waiting) == (3, Action.REVIEW)
    assert outcome_of(approved) == (3, Action.ELIGIBLE)
    assert Reason.NEEDS_APPROVAL in reasons(waiting)
    assert Reason.APPROVED in reasons(approved)


# --- No gap is a success ---------------------------------------------------------------------


def test_one_more_failure_never_permits_a_merge() -> None:
    """Add a check without a success to each combination of the other facts."""
    failures = [
        (method, outcome)
        for method, known in OUTCOMES.items()
        for outcome in [*known, None]
        if outcome != SUCCESS[method]
    ]
    for given, (method, outcome) in product((CLEAN, *all_facts(["valid"])), failures):
        extra = obligation(f"extra.{method}")
        evidence = (Evidence(extra, (outcome,)),) if outcome else ()
        worse = replace(given, plan=(*given.plan, extra), evidence=(*given.evidence, *evidence))
        found = decide(worse)
        assert found.action is not Action.ELIGIBLE, worse
        assert found.exit_code in (1, 2), worse


def test_only_a_complete_success_is_eligible() -> None:
    eligible = [given for given in all_facts() if decide(given).action is Action.ELIGIBLE]
    # An unchanged specification with each of 5 approvals, a change or a first version with 2 of
    # them, and a reduction with only 1. This is the same for the case and for the system.
    assert len(eligible) == 2 * (5 + 2 + 2 + 1)
    for given in eligible:
        outcomes = [item.outcomes for item in given.evidence]
        assert outcomes in ([("PROVED",), ("TESTED",)], [("CHECKED",)])
        passed = [f.obligation for f in decide(given).findings if f.reason is Reason.PASSED]
        assert passed == sorted(given.plan)  # not only the absence of a failure
        assert (given.integrity, given.replay) == ("valid", "none")
        assert given.comparison == "unchanged" or given.approval in ("owner", "reduction")


@pytest.mark.parametrize("value", [None, True, 0, "", "Valid", "valid ", "PROVED", ["valid"], {}])
@pytest.mark.parametrize("field", ["integrity", "comparison", "approval", "replay"])
def test_an_unknown_value_stops_the_change(field: str, value: Any) -> None:
    found = decide(replace(CLEAN, **{field: value}))
    assert outcome_of(found) == (2, Action.HOLD)
    assert found.findings[0].reason is Reason.INVALID_FACT


CONTAINERS: list[Callable[[list[Any]], Any]] = [
    iter,
    set,
    dict.fromkeys,
    lambda items: map(replace, items),
    lambda items: (item for item in items),
    lambda items: None,
    lambda items: "billing.prove",
]


@pytest.mark.parametrize("change", CONTAINERS)
@pytest.mark.parametrize("field", ["plan", "evidence"])
@pytest.mark.parametrize("is_empty", [False, True])
def test_only_a_list_or_a_tuple_contains_facts(
    field: str, change: Callable[[list[Any]], Any], is_empty: bool
) -> None:
    """Python can read an iterator only once. The next rule would then see an empty plan."""
    items = [] if is_empty else list(getattr(CLEAN, field))
    for others in ({}, {"evidence": ()}, {"plan": ()}):
        found = decide(replace(CLEAN, **{**others, field: change(items)}))
        assert outcome_of(found) == (2, Action.HOLD)
        assert found.findings[0].reason is Reason.INVALID_FACT


def test_a_list_is_as_good_as_a_tuple() -> None:
    lists = replace(CLEAN, plan=list(CLEAN.plan), evidence=list(CLEAN.evidence))
    assert decide(lists) == decide(CLEAN)
    assert outcome_of(decide(lists)) == (0, Action.ELIGIBLE)


@pytest.mark.parametrize(
    "outcomes",
    [(), ("proved",), ("PROVED ",), ("",), (None,), (True,), (["PROVED"],), "PROVED", None],
)
def test_an_outcome_must_have_its_exact_form(outcomes: Any) -> None:
    wrong = Evidence(CLEAN.plan[0], outcomes)
    found = decide(replace(CLEAN, evidence=(wrong, *CLEAN.evidence[1:])))
    assert outcome_of(found) == (2, Action.HOLD)
    assert Reason.INVALID_RESULT in reasons(found)


@pytest.mark.parametrize(
    "wrong",
    [
        Obligation("examples", "case", "billing", "tlc"),
        Obligation("examples", "system", "job_queue", "prove"),
        Obligation("examples", "project", "billing", "prove"),
        Obligation("examples", "case", "billing", "PROVE"),
        Obligation("examples", "case", "", "prove"),
        Obligation("", "case", "billing", "prove"),
        Obligation(None, "case", "billing", "prove"),  # type: ignore[arg-type]
        Obligation(["examples"], "case", "billing", "prove"),  # type: ignore[arg-type]
        "billing.prove",
        None,
    ],
)
def test_an_obligation_must_have_its_exact_form(wrong: Any) -> None:
    """The result has the same incorrect obligation, so both sides fit together."""
    given = replace(
        CLEAN,
        plan=(*CLEAN.plan, wrong),
        evidence=(*CLEAN.evidence, Evidence(wrong, ("PROVED",))),
    )
    found = decide(given)
    assert outcome_of(found) == (2, Action.HOLD)
    assert {Reason.INVALID_PLAN, Reason.INVALID_RESULT} <= reasons(found)


def test_the_plan_contains_each_obligation_once() -> None:
    found = decide(replace(CLEAN, plan=(*CLEAN.plan, CLEAN.plan[0])))
    assert outcome_of(found) == (2, Action.HOLD)
    assert found.findings[0].reason is Reason.INVALID_PLAN


def test_a_removed_obligation() -> None:
    """The gate does not know the old plan. The comparison must say that something is missing."""
    smaller = replace(CLEAN, plan=CLEAN.plan[:-1])
    assert decide(smaller).findings[0].reason is Reason.UNEXPECTED_RESULT
    removed = replace(smaller, evidence=CLEAN.evidence[:-1], comparison="weakened")
    assert outcome_of(decide(removed)) == (3, Action.REVIEW)
    assert outcome_of(decide(replace(removed, approval="owner"))) == (3, Action.REVIEW)
    assert outcome_of(decide(replace(removed, approval="reduction"))) == (3, Action.ELIGIBLE)


# --- Several results -------------------------------------------------------------------------


def test_the_order_of_the_facts_is_not_important() -> None:
    plan = [obligation(key) for key in ("a.prove", "a.test", "b.tlc")]
    outcomes = [("REFUTED", "OPEN"), ("MISMATCH",), ("WARNING", "VIOLATION")]
    results = [Evidence(one, found) for one, found in zip(plan, outcomes, strict=True)]
    turned = [replace(item, outcomes=item.outcomes[::-1]) for item in results]
    decisions = {
        decide(Facts(a, b, "valid", "changed", "none", "confirmed"))
        for a in permutations(plan)
        for b in (*permutations(results), *permutations(turned))
    }
    assert len(decisions) == 1


def test_findings_with_the_same_reason_have_a_fixed_order() -> None:
    names = [f"{name}.prove" for name in "hcafbdge"]
    found = decide(facts(dict.fromkeys(names))).findings[: len(names)]
    assert {finding.reason for finding in found} == {Reason.MISSING_RESULT}
    assert [finding.obligation for finding in found] == [obligation(n) for n in sorted(names)]


def test_the_order_uses_the_parts_of_an_obligation() -> None:
    """As one text, both would be `a:b:c`. Then the order would be different in each process."""
    plan = [Obligation("a", "case", "b:c", "prove"), Obligation("a:b", "case", "c", "prove")]
    script = (
        f"from pyfv.gate import *; print(decide(Facts({plan}, (), *{('valid',) * 4})).findings)"
    )
    outputs = set()
    for seed in range(8):
        environment = os.environ | {"PYTHONHASHSEED": str(seed)}
        command = [sys.executable, "-B", "-c", script]
        run = subprocess.run(command, env=environment, capture_output=True, text=True, check=True)
        outputs.add(run.stdout)
    assert len(outputs) == 1


def test_each_cause_of_a_failure_counts() -> None:
    """A proof can fail with a refuted goal and an open one. Then the repair is not safe."""
    given = facts({"billing.prove": "REFUTED"}, replay="confirmed")
    assert outcome_of(decide(given)) == (1, Action.REPAIR)
    both = Evidence(obligation("billing.prove"), ("REFUTED", "OPEN"))
    found = decide(replace(given, evidence=(both,)))
    assert outcome_of(found) == (1, Action.INVESTIGATE)
    assert {Reason.DIFFERENCE, Reason.FAILED_CHECK} <= reasons(found)


@pytest.mark.parametrize("other", ["PROVED", "OPEN", "REFUTED", "ERROR"])
def test_a_success_has_no_other_outcome(other: str) -> None:
    mixed = Evidence(obligation("billing.prove"), ("PROVED", other))
    found = decide(replace(facts({"billing.prove": "PROVED"}), evidence=(mixed,)))
    assert outcome_of(found) == (2, Action.HOLD)
    assert Reason.PASSED not in reasons(found)


def test_the_same_name_in_two_projects() -> None:
    here, there = obligation("billing.prove", "shop"), obligation("billing.test", "bank")
    passed, differs = Evidence(here, ("PROVED",)), Evidence(there, ("MISMATCH",))
    start = Facts((here, there), (passed, differs), "valid", "unchanged", "none", "confirmed")
    assert outcome_of(decide(start)) == (1, Action.REPAIR)  # not a contradiction
    same = replace(there, project="shop")
    contradiction = replace(
        start, plan=(here, same), evidence=(passed, replace(differs, obligation=same))
    )
    assert decide(contradiction).findings[0].reason is Reason.CONTRADICTION
    other = replace(passed, obligation=replace(here, project="bank"))
    assert {Reason.MISSING_RESULT, Reason.UNEXPECTED_RESULT} <= reasons(
        decide(replace(start, evidence=(other, differs)))
    )


def test_two_different_results_of_one_method() -> None:
    twice = (*CLEAN.evidence, Evidence(CLEAN.plan[0], ("REFUTED",)))
    found = decide(replace(CLEAN, evidence=twice, replay="confirmed"))
    assert outcome_of(found) == (2, Action.HOLD)
    assert {Reason.DUPLICATE_RESULT, Reason.CONTRADICTION} <= reasons(found)


def test_all_reasons_stay() -> None:
    given = facts(
        {"billing.prove": "REFUTED", "job.prove": "OPEN", "job_queue.tlc": None},
        comparison="weakened",
        approval="label",
    )
    found = decide(given)
    assert outcome_of(found) == (2, Action.HOLD)
    assert [finding.reason for finding in found.findings] == [
        Reason.MISSING_RESULT,
        Reason.NO_REPLAY,
        Reason.FAILED_CHECK,
        Reason.SPECIFICATION_CHANGED_TOO,
        Reason.DIFFERENCE,
        Reason.NEEDS_APPROVAL,
    ]
    assert found.findings[0].obligation == obligation("job_queue.tlc")


def test_each_reason_has_an_action() -> None:
    assert ACTIONS.keys() == set(Reason)
    assert set(ACTIONS.values()) == set(Action)


# --- Real reports ----------------------------------------------------------------------------


GOALS = {"proved": "PROVED", "refuted": "REFUTED", "open": "OPEN", "conflict": "CONFLICT"}


def outcomes_of(result: dict[str, Any]) -> tuple[str, ...]:
    """Return each cause of a failure. Only a complete list of proved goals is a success."""
    if result["summary"] == "NOT TRANSLATABLE":
        return ("UNSUPPORTED",)
    if result["summary"] not in ("PROVED", "FAILED"):
        return ("NOT_CHECKED",)
    found = {GOALS.get(goal["status"], "ERROR") for goal in result["goals"]}
    failures = tuple(sorted(found - {"PROVED"}))
    is_complete = result["goal_count"] == len(result["goals"]) > 0
    if not is_complete or (result["summary"] == "PROVED") != (not failures):
        return ("ERROR",)  # the parts of the report do not fit together
    return failures or ("PROVED",)


def from_report(report: dict[str, Any]) -> Facts:
    """Take the facts from a JSON report with cases. A real adapter also needs the approved plan.

    It must also look at each input before it says that a replay is confirmed.
    """
    evidence = [
        Evidence(
            Obligation(subject["project"], subject["kind"], subject["name"], "prove"),
            outcomes_of(subject["methods"]["prove"]),
        )
        for subject in report["subjects"]
    ]
    integrity = "valid" if report["scope"] == "local" else "partial"
    if not report["complete"] or report["issues"]:
        integrity = "incomplete"
    comparison = report["comparison"]["status"] if report["comparison"] else "unavailable"
    plan = tuple(item.obligation for item in evidence)
    return Facts(plan, tuple(evidence), integrity, comparison, "none", "none")


@pytest.mark.parametrize(
    ("name", "comparison", "expected"),
    [
        ("proved", "unchanged", (0, Action.ELIGIBLE)),
        ("failed", "unchanged", (1, Action.INVESTIGATE)),  # nobody ran the input yet
        ("review", "changed", (3, Action.REVIEW)),
    ],
)
def test_real_reports(name: str, comparison: str, expected: tuple[int, Action]) -> None:
    given = from_report(json.loads((REPORTS / f"{name}.json").read_text()))
    assert given.integrity == "partial"  # because of `--only`
    assert outcome_of(decide(given)) == (2, Action.HOLD)
    assert outcome_of(decide(replace(given, integrity="valid", comparison=comparison))) == expected
    if name == "failed":
        ran = replace(given, integrity="valid", comparison=comparison, replay="confirmed")
        assert outcome_of(decide(ran)) == (1, Action.REPAIR)


def test_a_report_with_an_issue() -> None:
    given = from_report(json.loads((REPORTS / "error.json").read_text()))
    assert given.integrity == "incomplete"
    assert outcome_of(decide(replace(given, comparison="unchanged"))) == (2, Action.HOLD)


def goal(status: Status) -> Check:
    return Check("result equals the model", "", status, {}, {})


@pytest.mark.parametrize(
    ("result", "outcomes", "expected"),
    [
        (Report((goal(Status.PROVED),)), ("PROVED",), (0, Action.ELIGIBLE)),
        (Report((), untranslatable="a reason"), ("UNSUPPORTED",), (1, Action.INVESTIGATE)),
        (Report((), depends_on_code="a reason"), ("NOT_CHECKED",), (2, Action.HOLD)),
        (Report(()), ("ERROR",), (2, Action.HOLD)),
        (None, ("NOT_CHECKED",), (2, Action.HOLD)),
        (
            Report((goal(Status.PROVED), goal(Status.OPEN), goal(Status.REFUTED))),
            ("OPEN", "REFUTED"),
            (1, Action.INVESTIGATE),
        ),
    ],
)
def test_a_report_without_a_proof_is_not_a_proof(
    result: Report | None, outcomes: tuple[str, ...], expected: tuple[int, Action]
) -> None:
    subject = Subject("billing", Case("a:f", "b:f"), result)
    given = from_report(json.loads(as_json(Run(Options("."), [subject], is_planned=True))))
    assert given.evidence[0].outcomes == outcomes
    complete = replace(given, integrity="valid", comparison="unchanged")
    assert outcome_of(decide(complete)) == expected


@pytest.mark.parametrize(
    "change",
    [
        {"goals": []},
        {"goal_count": 0, "goals": []},
        {"goal_count": 4},
        {"summary": "FAILED"},
        {"summary": "proved"},
        {"summary": "CHECKED"},
    ],
)
def test_a_report_with_parts_that_do_not_fit_together(change: dict[str, Any]) -> None:
    report = json.loads((REPORTS / "proved.json").read_text())
    result = report["subjects"][0]["methods"]["prove"]
    assert outcomes_of(result) == ("PROVED",)
    assert outcomes_of(result | change) in [("ERROR",), ("NOT_CHECKED",)]
    failed = [result["goals"][0] | {"status": "open"}, *result["goals"][1:]]
    assert outcomes_of(result | {"goals": failed}) == ("ERROR",)
