"""Each test is a finding of the tenth review of `--replay`, or another form of the mistake.

A file and a hash are each about one version of a function. So an equal hash connects all files.
"""

import copy
import hashlib
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from projects import Json, outcomes, replayed, report_of, write_case
from test_replay import CODE, HASH, MODEL, X_IS_1
from test_replay_review import F, returns
from test_replay_review_2 import write
from test_replay_review_4 import WRONG, codes
from test_replay_review_7 import KEEP, refused, subject_in
from test_replay_review_9 import NO_HASH, NOT_THERE, RULES, write_cases

from pyfv.config import Case
from pyfv.inputs import Found, Input, Source, inputs_without_run
from pyfv.proving import Report
from pyfv.reports import Proof
from pyfv.solve import Answer, Check, Status
from pyfv.versions import WRONG_FUNCTIONS, versions_in
from pyfv.witness import Witness, WitnessStatus
from pyfv.worker import Identity

CASES = {
    "f": "implementation:f reference:f",
    "same_code": "implementation:f second:f",
    "same_model": "other:f reference:f",
    "with_rules": "implementation:f reference:f rules:r",
    "same_rules": "other:f reference:f rules:r",
    "far": "other:f second:f",  # only another case connects it with `f`
}
OTHER = "1" * 64
type Change = Callable[[Json], object]


@pytest.fixture(scope="module")
def genuine(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, dict[str, Json]]:
    """Return a project, a report about all cases, and one report for each case."""
    project = write_case(tmp_path_factory.mktemp("a") / "project", CODE.format(WRONG), MODEL)
    for name, text in (("other", MODEL), ("second", MODEL), ("rules", RULES)):
        (project / f"{name}.py").write_text(text)
    write_cases(project, **CASES)
    return project, {"": report_of(project)} | {n: report_of(project, "--only", n) for n in CASES}


@pytest.fixture
def linked(genuine: tuple[Path, dict[str, Json]], tmp_path: Path) -> tuple[Path, dict[str, Json]]:
    """The folder `all` has the complete report. Each test has its own files."""
    first, reports = genuine
    project = tmp_path / "project"
    project.mkdir()
    for file in (*first.glob("*.py"), first / "pyproject.toml"):
        (project / file.name).write_text(file.read_text())
    write(tmp_path / "all", reports[""])
    return project, copy.deepcopy(reports)


def goals_for(report: Json, name: str) -> list[Json]:
    found: list[Json] = subject_in(report, name)["methods"]["prove"]["goals"]
    return found


def refute(goal: Json, value: Any, kind: str = "int") -> None:
    argument = {"name": "x", "kind": "positional_or_keyword", "type": kind, "value": value}
    witness = {"status": "candidate", "reason": None, "arguments": [argument]}
    goal |= {"status": "refuted", "answers": {"z3": "refuted", "cvc5": "refuted"}}
    goal |= {"display_values": {}, "witness": witness}


def finish(report: Json) -> Json:
    """Calculate the summaries and the end of the report again."""
    results = []
    for subject in report["subjects"]:
        proof = subject["methods"]["prove"]
        proof["goal_count"] = len(proof["goals"])
        results.append(all(goal["status"] == "proved" for goal in proof["goals"]))
        if proof["goals"]:
            proof["summary"] = "PROVED" if results[-1] else "FAILED"
    is_ok = all(results)
    return report | {
        "exit_code": 0 if is_ok else 1,
        "next_action": "run_full" if is_ok else "investigate",
    }


def is_confirmed(project: Path) -> bool:
    report = report_of(project, *KEEP)
    return (codes(report), replayed(report)["confirmation"]) == ([], "confirmed")


# --- 1: a proof without a hash next to a present hash -------------------------------------------


@pytest.mark.parametrize("hashes", [NO_HASH, {}])
def test_an_older_proof_in_a_report_about_the_present_program(
    linked: tuple[Path, dict[str, Json]], tmp_path: Path, hashes: Json
) -> None:
    """The other case shows the version of both functions. Before, the result was `equal`."""
    project, reports = linked
    report_of(project, *F, "--replay", "all", "--save", "saved")
    (project / "implementation.py").write_text(MODEL)
    now = report_of(project)
    write(tmp_path / "keep", now)
    replay = (*F, "--replay", "saved", "--save", "keep")
    assert outcomes(report_of(project, *replay)) == ["equal"]
    mixed = copy.deepcopy(now)
    old = subject_in(reports[""], "f")
    subject_in(mixed, "f")["methods"] = old["methods"]
    subject_in(mixed, "f")["fingerprints"] = old["fingerprints"] | hashes
    # Each other case with this code has a correct new proof.
    write(tmp_path / "keep", finish(mixed), "mixed.json")
    report = report_of(project, *replay)
    assert (report["exit_code"], codes(report)) == (2, ["invalid_input"])
    reason = "f: result equals the model: the goal does not fail for its input"
    assert reason in report["issues"][0]["message"]


def test_a_correct_proof_without_a_hash(
    linked: tuple[Path, dict[str, Json]], tmp_path: Path
) -> None:
    """Another version of Python can fail to read all files of one case. Nothing here is false."""
    project, reports = linked
    for name in ("f", "with_rules"):
        report = copy.deepcopy(reports[""])
        subject_in(report, name)["fingerprints"] = dict(NO_HASH)
        write(tmp_path / "keep", report, f"{name}.json")
    assert is_confirmed(project)


def test_a_known_difference_without_a_hash() -> None:
    """The first proof shows the version. So the failed goal of the second one is a known fact."""
    answers = {"z3": Answer.REFUTED, "cvc5": Answer.REFUTED}
    witness = Witness(WitnessStatus.CANDIDATE, None, (X_IS_1,))
    goal = Check("the goal", "", Status.REFUTED, answers, {}, is_result=True, witness=witness)
    failed = Report((goal,))
    case, with_rules = Case("a:f", "b:f"), Case("a:f", "b:f", "rules:r")
    first = Proof("f", case, failed, None, HASH, OTHER)
    proofs = [first, Proof("g", with_rules, failed)]
    versions = versions_in(case, first, [(Path("report.json"), proof) for proof in proofs])
    runs = Input("report.json", "f", HASH, OTHER, case, (X_IS_1,), goal=goal.name)
    reports = tuple(Source("report.json", OTHER, proof) for proof in proofs)
    identity = Identity(HASH, OTHER)
    [given] = inputs_without_run(Found((runs,), (), reports), versions, identity)
    assert (given.case, given.problem, given.failed_fields(identity)) == ("g", None, [()])


# --- 2: a file without a proof --------------------------------------------------------------------


def save_with(project: Path, content: Json, name: str) -> Path:
    """Save the failed input of `f`, and say that it comes from the file `name`."""
    assert is_confirmed(project)
    [file] = (project.parent / "keep").iterdir()
    write(project.parent / "keep", content, name)
    saved = json.loads(file.read_text())
    digest = hashlib.sha256((project.parent / "keep" / name).read_bytes()).hexdigest()
    saved["origin"]["reports"][0]["sha256"] = digest
    file.write_text(json.dumps(saved))
    return file


def test_a_report_without_a_case(linked: tuple[Path, dict[str, Json]], tmp_path: Path) -> None:
    project, _ = linked
    report = report_of(project, "--only", "missing")
    assert (codes(report), report["subjects"]) == (["no_match"], [])
    file = save_with(project, report, "empty.json")
    assert refused(project, f"keep/{file.name}: keep/empty.json {NOT_THERE}")
    (tmp_path / "keep" / "empty.json").unlink()
    assert is_confirmed(project), "without this file, nobody can know it"


def test_a_saved_input_that_is_not_a_report(linked: tuple[Path, dict[str, Json]]) -> None:
    project, _ = linked
    references = dict(zip(("code", "model", "rules"), (*CASES["f"].split(), None), strict=True))
    other = {
        "schema_version": 1,
        "case": "f",
        "specification": "1" * 64,
        "arguments": [{"name": "x", "kind": "positional_only", "type": "int", "value": "3"}],
        "expected": returns(3),
        "origin": {"references": references, "program": None},
    }
    file = save_with(project, other, "other.json")
    assert refused(project, f"keep/{file.name}: keep/other.json {NOT_THERE}")


# --- 3: two answers for one result ----------------------------------------------------------------


def to_result(goal: Json) -> None:
    goal |= {"name": "result equals the model", "is_result": True, "result_path": []}
    goal["where"] = None


def test_a_goal_of_the_rules_that_becomes_a_result(
    linked: tuple[Path, dict[str, Json]], tmp_path: Path
) -> None:
    project, reports = linked
    report = reports[""]
    [first, last] = goals_for(report, "with_rules")
    assert (first["status"], last["status"], last["name"]) == ("refuted", "proved", "model rules")
    to_result(last)
    write(tmp_path / "all", report)
    assert refused(project, "with_rules: a goal of its rules is about the result")


# --- 4: one hash for two different functions ------------------------------------------------------


def test_one_hash_with_two_functions(tmp_path: Path) -> None:
    """The registration of `g` changed. Its old report cannot have the new hash."""
    project = write_case(tmp_path / "project", CODE.format(WRONG), MODEL)
    (project / "other.py").write_text(MODEL)
    (project / "rules.py").write_text(RULES)
    write_cases(project, f=CASES["f"], g=CASES["same_rules"])
    old = report_of(project, "--only", "g")
    write_cases(project, f=CASES["f"], g=CASES["with_rules"])
    new = report_of(project)
    write(tmp_path / "all", new)
    write(tmp_path / "keep", old, "old.json")
    assert is_confirmed(project)
    fingerprints = subject_in(old, "g")["fingerprints"]
    fingerprints["program"] = subject_in(new, "g")["fingerprints"]["program"]
    write(tmp_path / "keep", old, "old.json")
    assert refused(project, f"keep/old.json: {WRONG_FUNCTIONS}")


def saved_from(project: Path, name: str, report: Json) -> Json:
    """Return a saved input of the case for x=0, with the hashes of this report."""
    hashes = subject_in(report, name)["fingerprints"]
    references = subject_in(report, name)["references"]
    return {
        "schema_version": 1,
        "case": name,
        "specification": hashes["specification"],
        "arguments": goals_for(report, name)[0]["witness"]["arguments"],
        "expected": returns(0),
        "origin": {"references": references, "program": hashes["program"]},
    }


def test_the_hashes_of_a_saved_input(linked: tuple[Path, dict[str, Json]], tmp_path: Path) -> None:
    """The report shows what each hash is about, also for another case."""
    project, reports = linked
    data = saved_from(project, "with_rules", reports[""])
    hashes = subject_in(reports[""], "with_rules")["fingerprints"]
    write(tmp_path / "keep", data, "saved.json")
    assert is_confirmed(project)
    changes: list[Change] = [
        lambda saved: saved["origin"]["references"].update(code="other:f"),
        lambda saved: saved["origin"]["references"].update(model="second:f"),
        lambda saved: saved["origin"].update(program=hashes["specification"]),
        lambda saved: saved.update(specification=hashes["program"]),
    ]
    for change in changes:
        changed = copy.deepcopy(data)
        change(changed)
        write(tmp_path / "keep", changed, "saved.json")
        assert refused(project, f"keep/saved.json: {WRONG_FUNCTIONS}")


def test_an_input_that_somebody_renewed(
    linked: tuple[Path, dict[str, Json]], tmp_path: Path
) -> None:
    """Its program is history. So this hash can be about another model than the new one."""
    project, reports = linked
    data = saved_from(project, "with_rules", reports[""])
    data["specification"] = "1" * 64
    data["origin"]["references"]["model"] = "second:f"
    write(tmp_path / "keep", data, "saved.json")
    assert is_confirmed(project)


# --- Other statements about the functions of the case ---------------------------------------------


@pytest.mark.parametrize("name", ["same_code", "same_model", "far"])
def test_a_wrong_type_in_another_file(
    linked: tuple[Path, dict[str, Json]], tmp_path: Path, name: str
) -> None:
    """The file does not have a hash of `f`. The complete report connects the functions."""
    project, reports = linked
    write(tmp_path / "keep", reports[name], "other.json")
    assert is_confirmed(project)
    refute(goals_for(reports[name], name)[0], True, "bool")
    write(tmp_path / "keep", finish(reports[name]), "other.json")
    [issue] = report_of(project, *KEEP)["issues"]
    assert issue["message"].endswith("x has another type than int")
    (tmp_path / "keep" / "other.json").unlink()
    write(tmp_path / "all", reports["f"])
    write(tmp_path / "keep", finish(reports[name]), "other.json")
    is_known = name == "same_model"  # it has the same `specification` as `f`
    assert codes(report_of(project, *KEEP)) == (["invalid_input"] if is_known else [])
