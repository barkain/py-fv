"""One report for each rule of `reports.py`, in the form of the schema. It breaks only this rule.

Without the exact reason, a test can pass although its rule does not exist: another rule or the
schema then rejects the report.
"""

import copy
import json
import re
from pathlib import Path
from typing import Any

import pytest
from projects import DOCS, Json

from pyfv.inputs import InputError, read_inputs
from pyfv.proving import NO_GOALS
from pyfv.reports import arguments_of, proofs_in
from pyfv.schema import INPUT, REPORT, check, check_form
from pyfv.strict_json import FormError

MISSING = object()
CASE, PROOF = "subjects.0", "subjects.0.methods.prove"
FAILED = f"{PROOF}.goals.2"  # in `failed.json`
OPTIONS, UNCHANGED, ITEM = "run.options", "comparison.items.0", "comparison.items.1"
OLD_MODEL = f"{ITEM}.old_model"
NOT_RUN: Json = {"summary": "NOT RUN"}
SKIPPED: Json = {"summary": "SKIPPED"}
NO_HASHES: Json = {"specification": None, "program": None}
ISSUE: Json = {"code": "program_error", "message": "x", "subjects": []}
STOPPED: Json = {"complete": False, "issues": [ISSUE], "exit_code": 2, "next_action": "hold"}
CHECKED: Json = {
    "summary": "CHECKED",
    "outcome": "CHECKED",
    "states": 1,
    "checks_deadlock": True,
    "details": [],
    "omitted_details": 0,
}
SYSTEM: Json = {
    "project": "examples",
    "kind": "system",
    "name": "queue",
    "references": {"spec": "a.tla", "operators": {}},
    "required": ["tlc"],
    "methods": {"tlc": CHECKED},
}
ONLY_SYSTEM: Json = {"subjects": [SYSTEM], f"{OPTIONS}.only": "queue"}


def report_in(name: str) -> Any:
    return json.loads((DOCS / f"reports/{name}.json").read_text())


def compared(name: str, summary: str, *, needs_approval: bool = True, **parts: Any) -> Json:
    item = {"kind": "case", "name": name, "summary": summary, "needs_approval": needs_approval}
    return item | {"details": [], "omitted_details": 0, "lost": [], "old_model": None} | parts


def changed(name: str, changes: Json) -> Json:
    """Return a published report with other values at some places. `a.0.b` is a place."""
    report = report_in(name)
    for place, value in changes.items():
        *path, last = [int(step) if step.isdigit() else step for step in place.split(".")]
        part = report
        for step in path:
            part = part[step]
        if value is MISSING:
            del part[last]
        else:
            part[last] = json.loads(json.dumps(value))
    result: Json = report
    return result


CONTRADICTIONS: list[tuple[str, str, Json]] = [
    ("run.options is not complete", "failed", {f"{OPTIONS}.save": MISSING}),
    ("the option --save needs --replay", "failed", {f"{OPTIONS}.save": "x"}),
    ("billing: the run was only about job", "failed", {f"{OPTIONS}.only": "job"}),
    ("billing: it belongs to another project", "failed", {f"{CASE}.project": "x"}),
    (
        "billing: the methods are not the required ones",
        "failed",
        {f"{CASE}.methods.replay": report_in("replay")["subjects"][0]["methods"]["replay"]},
    ),
    ("billing: fingerprints is not correct", "failed", {f"{CASE}.fingerprints": MISSING}),
    (
        "billing: it has results, but it did not run",
        "failed",
        {PROOF: NOT_RUN | {"reason": "x"}, f"{CASE}.fingerprints": NO_HASHES} | STOPPED,
    ),
    ("billing: it has hashes, but it did not run", "failed", {PROOF: NOT_RUN} | STOPPED),
    ("queue: the summary is not correct", "proved", ONLY_SYSTEM),
    (
        "queue: the summary is not correct",
        "proved",
        ONLY_SYSTEM | {f"{CASE}.methods.tlc": SKIPPED, f"{OPTIONS}.tla": True},
    ),
    (
        "queue: only a complete search has states",
        "proved",
        ONLY_SYSTEM | {f"{CASE}.methods.tlc.states": None, f"{OPTIONS}.tla": True},
    ),
    *(
        (
            "queue: outcome is not correct",
            "proved",
            ONLY_SYSTEM | {f"{CASE}.methods.tlc.{key}": value, f"{OPTIONS}.tla": True},
        )
        for key, value in [("outcome", MISSING), ("outcome", "VIOLATION"), ("summary", "FAILED")]
    ),
    ("checkout: lost is not correct", "review", {f"{UNCHANGED}.lost": MISSING}),
    ("checkout: lost is not correct", "review", {f"{UNCHANGED}.lost": ["a proof"]}),
    (
        "the issue program_error names a case or a system without a result",
        "proved",
        STOPPED
        | {"complete": True}
        | {"issues": [ISSUE | {"subjects": [{"kind": "case", "name": "x"}]}]},
    ),
    (
        "the issues do not agree with the summary NOT CHECKED",
        "proved",
        STOPPED
        | {f"{PROOF}.summary": "NOT CHECKED", f"{PROOF}.reason": "x"}
        | {f"{PROOF}.goals": [], f"{PROOF}.goal_count": 0, "complete": True},
    ),
    (
        "result equals the model: the name of the goal and result_path do not agree",
        "failed",
        {f"{FAILED}.result_path": ["price"]},
    ),
    ("scope is not correct", "proved", {f"{OPTIONS}.only": None}),
    (
        "scope is not correct",
        "proved",
        ONLY_SYSTEM | {f"{CASE}.methods.tlc": SKIPPED, "scope": "local"},
    ),
    ("exit_code must be 2", "proved", ONLY_SYSTEM | {f"{CASE}.methods.tlc": SKIPPED}),
    (
        "billing: the goals do not give the summary NOT TRANSLATABLE with this reason",
        "proved",
        {f"{PROOF}.summary": "NOT TRANSLATABLE", f"{PROOF}.reason": NO_GOALS}
        | {f"{PROOF}.goals": [], f"{PROOF}.goal_count": 0},
    ),
    (
        "the issues do not agree with the exit code",
        "proved",
        {PROOF: NOT_RUN, f"{CASE}.fingerprints": NO_HASHES} | STOPPED | {"issues": []},
    ),
    ("comparison.status is not correct", "review", {"comparison.status": "unchanged"}),
    (
        "comparison.items is not correct",
        "review",
        {"comparison.status": "unavailable", "comparison.commit": None},
    ),
    ("comparison.commit is not correct", "review", {"comparison.commit": None}),
    ("comparison.needs_approval is not correct", "review", {"comparison.needs_approval": False}),
    ("billing: agrees is not correct", "review", {f"{OLD_MODEL}.agrees": False}),
    ("billing: kind is not correct", "review", {f"{ITEM}.kind": "system"}),
    ("billing: needs_approval is not correct", "review", {f"{ITEM}.needs_approval": False}),
    (
        "billing: only a changed model has an old model",
        "review",
        {f"{ITEM}.summary": "CASE REMOVED", f"{ITEM}.details": []},
    ),
    ("billing: details is not correct", "review", {f"{ITEM}.details": []}),
    ("checkout: details is not correct", "review", {f"{UNCHANGED}.details": ["x"]}),
    (
        "comparison.items has a case or a system two times",
        "review",
        {UNCHANGED: compared("billing", "NEW CASE", needs_approval=False, details=["x"])},
    ),
    (
        "comparison.items does not agree with the subjects",
        "review",
        {ITEM: compared("billing", "CASE REMOVED")},
    ),
    (
        "comparison.items does not agree with the subjects",
        "review",
        {f"{OPTIONS}.only": None, "scope": "local"},
    ),
]


@pytest.mark.parametrize("name", ["failed", "proved", "review"])
def test_a_published_report(name: str) -> None:
    assert [proof.name for proof in proofs_in(report_in(name))] == ["billing"]


def test_a_field_that_the_schema_does_not_have() -> None:
    saved = report_in("input")
    check_form(saved, INPUT)
    with pytest.raises(FormError, match="^note is not a known field$"):
        check_form(saved | {"note": "x"}, INPUT)


@pytest.mark.parametrize("version", [0, 2, "1", None])
def test_a_file_of_another_version(tmp_path: Path, version: Any) -> None:
    """Only the version is important then, and not the first field that this py-fv misses."""
    (tmp_path / "x.json").write_text(json.dumps({"schema_version": version}))
    with pytest.raises(InputError, match="x.json: schema_version must be 1$"):
        read_inputs(tmp_path, "f", {})


def test_data_with_two_forms() -> None:
    """`oneOf` accepts exactly one form, and `anyOf` accepts more."""
    forms = [{"type": "integer"}, {"enum": [1, 2]}]
    check(3, {"oneOf": forms}, REPORT, ())
    check(1, {"anyOf": forms}, REPORT, ())
    with pytest.raises(FormError, match="has more than one form"):
        check(1, {"oneOf": forms}, REPORT, ())


def test_the_reason_belongs_to_the_nearest_form() -> None:
    """A proof has two forms. This one has goals, so only the summary is wrong."""
    report = changed("failed", {f"{PROOF}.summary": "GOOD"})
    with pytest.raises(FormError) as error:
        check_form(report, REPORT)
    names = '"PROVED" or "FAILED" or "NOT TRANSLATABLE" or "NOT CHECKED"'
    assert str(error.value) == f"subjects[0].methods.prove.summary must be {names}"


def test_a_report_of_a_project_without_cases() -> None:
    """The comparison is the only result, for example after a person removed each case."""
    item = report_in("review")["comparison"]["items"][1]
    item |= {"summary": "CASE REMOVED", "details": [], "old_model": None}
    other = compared("old: job", "CHANGED IN ANOTHER PROJECT", kind="project", details=["x"])
    changes = {"subjects": [], "comparison.items": [item, other], f"{OPTIONS}.only": None}
    assert proofs_in(changed("review", changes | {"scope": "local"})) == []


def test_two_changes_in_another_project() -> None:
    """A case and a system of another project can have the same name."""
    item = compared("old: job", "CHANGED IN ANOTHER PROJECT", kind="project", details=["x"])
    report = report_in("review")
    report["comparison"]["items"] += [item, item]
    assert len(proofs_in(report)) == 1


def goals_in(report: Json) -> list[Json]:
    [subject] = report["subjects"]
    found: list[Json] = subject["methods"]["prove"]["goals"]
    return found


def older(report: Json, *fields: str) -> list[Json]:
    """Remove the parts that an older version did not write. Return the goals of the old model."""
    for option in ("replay", "save"):
        del report["run"]["options"][option]
    del report["subjects"][0]["fingerprints"]
    old: list[Json] = report["comparison"]["items"][1]["old_model"]["prove"]["goals"]
    for goal in (*goals_in(report), *old):
        for field in ("result_path", *fields):
            del goal[field]
    return old


@pytest.mark.parametrize("field", ["is_result", "witness"])
def test_a_goal_between_two_versions(field: str) -> None:
    """One version added both fields."""
    report = report_in("review")
    older(report, field)
    with pytest.raises(FormError, match="is_result or witness is missing$"):
        proofs_in(report)


def test_only_a_candidate_is_an_exact_input() -> None:
    report = report_in("failed")
    assert [[a.value for a in found] for found in arguments_of(report)] == [[2, 1]]
    [goal] = [each for each in goals_in(report) if each["witness"]]
    goal["witness"] = {"status": "unavailable", "reason": "no values", "arguments": []}
    assert arguments_of(report) == []


def test_the_arguments_of_a_changed_witness() -> None:
    """The other parts of the report show the names, and the arguments of the other goals."""
    report = report_in("failed")
    goal = goals_in(report)[-1]
    price, paid = goal["witness"]["arguments"]
    for arguments in ([], [price], [price, paid | {"name": "x"}]):
        goal["witness"]["arguments"] = arguments
        with pytest.raises(FormError, match="display_values and the witness have different values"):
            proofs_in(report)
    goal["witness"]["arguments"], goal["display_values"] = [price, paid], {}
    assert proofs_in(report), "z3 can leave out a value"
    other = copy.deepcopy(goal)
    goals_in(report).append(other)
    report["subjects"][0]["methods"]["prove"]["goal_count"] += 1
    is_true = {"type": "bool", "value": True}
    changes = [paid | {"kind": "keyword_only"}, paid | is_true, paid | {"name": "x"}]
    for arguments in ([], *([price, change] for change in changes)):
        other["witness"]["arguments"] = arguments
        with pytest.raises(FormError, match="^billing: the goals have different parameters$"):
            proofs_in(report)
    reason = "paid has no exact value"
    other["witness"] = {"status": "incomplete", "reason": reason, "arguments": []}
    other["display_values"] = {"price": "2"}
    assert proofs_in(report), "only a candidate has all values"


def test_the_field_of_the_result_and_the_version() -> None:
    """Exactly the reports with the option `--replay` name the field."""
    new, old = report_in("proved"), report_in("review")
    del goals_in(new)[0]["result_path"]
    first, *_ = older(old)
    first["result_path"] = []
    for report in (new, old):
        with pytest.raises(FormError, match="result_path is missing or not correct$"):
            proofs_in(report)


def test_older_reports_with_an_old_model() -> None:
    """Only the first reports do not say which goals are about the results."""
    report = report_in("review")
    older(report)
    assert len(proofs_in(report)) == 1
    old = report["comparison"]["items"][1]["old_model"]
    old["agrees"] = False
    with pytest.raises(FormError, match="^billing: agrees is not correct$"):
        proofs_in(report)
    report = report_in("review")
    goal, *_ = older(report, "is_result", "witness")
    goal |= {"status": "refuted", "answers": {"z3": "refuted", "cvc5": "refuted"}}
    old = report["comparison"]["items"][1]["old_model"]
    old["agrees"], old["prove"]["summary"] = False, "FAILED"
    assert len(proofs_in(report)) == 1


@pytest.mark.parametrize(
    ("reason", "name", "changes"),
    CONTRADICTIONS,
    ids=[f"{number} {reason}" for number, (reason, _, _) in enumerate(CONTRADICTIONS)],
)
def test_a_report_that_contradicts_itself(reason: str, name: str, changes: Json) -> None:
    report = changed(name, changes)
    check_form(report, REPORT)
    with pytest.raises(FormError, match=f"^{re.escape(reason)}$"):
        proofs_in(report)
