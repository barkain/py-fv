"""Each test is a finding of the eighth review of `--replay`, or another form of the mistake.

A missing value never makes another statement of a file weaker.
"""

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from projects import CASE, Json, outcomes, replayed, report_of
from test_replay import CODE, HASH, MODEL
from test_replay_review import F, returns, save
from test_replay_review_2 import write
from test_replay_review_3 import rejected
from test_replay_review_4 import codes, reasons
from test_replay_review_7 import HASHES, KEEP, record, refused, say_proved, subject_in, twins

from pyfv.inputs import Input, Reported
from pyfv.proving import Report
from pyfv.replay import Runs, facts_in, judge
from pyfv.reports import DID_NOT_RUN, Proof, check_hashes, proofs_in
from pyfv.strict_json import FormError
from pyfv.worker import Identity

__all__ = ["twins"]  # a fixture

NOTHING = {"specification": None, "program": None}
OTHER = "f" * 64


# --- 1: two names for the same functions, and one name has no hash ------------------------------


@pytest.mark.parametrize("is_first", [False, True])
@pytest.mark.parametrize("verdict", ["PROVED", "NOT TRANSLATABLE"])
def test_a_missing_hash_for_the_same_functions(
    twins: tuple[Path, Json], tmp_path: Path, verdict: str, is_first: bool
) -> None:
    project, report = twins
    subject = subject_in(report, "g")
    say_proved(report, "g")
    if verdict == "PROVED":
        subject["fingerprints"] = NOTHING
    else:
        proof = {"summary": verdict, "reason": "a reason", "goals": [], "goal_count": 0}
        subject["methods"]["prove"] |= proof
        subject["fingerprints"]["program"] = None
    if is_first:
        report["subjects"].reverse()
    write(tmp_path / "saved", report)
    assert rejected(project, HASHES)
    write(tmp_path / "all", report)
    assert codes(report_of(project, *KEEP)) == ["invalid_input"]
    assert not (tmp_path / "keep").exists()


@pytest.mark.parametrize("name", ["f", "g"])
def test_no_hash_for_a_proof_that_ran(twins: tuple[Path, Json], name: str) -> None:
    """The proof of the other name is genuine. So this is not only about a false proof."""
    _, report = twins
    subject_in(report, name)["fingerprints"] = NOTHING
    with pytest.raises(FormError, match=HASHES):
        proofs_in(report)
    subject_in(report, "f")["fingerprints"] = subject_in(report, "g")["fingerprints"] = NOTHING
    assert [proof.program for proof in proofs_in(report)] == [None, None]


def test_a_proof_that_did_not_run_has_no_hash() -> None:
    """The run can stop between two names of the same functions."""

    def proof(name: str, problem: str | None, *hashes: str | None) -> Proof:
        return Proof(name, CASE, Report(()), problem, *hashes)

    ran = proof("f", None, HASH, HASH)
    check_hashes([ran, proof("g", DID_NOT_RUN), proof("h", None, HASH, HASH)])
    reason = "the proof has no goals: a reason"
    for first, second in (
        (ran, proof("g", None)),
        (ran, proof("g", reason)),
        (ran, proof("g", reason, HASH)),
        (proof("f", reason, HASH), proof("g", reason)),  # only the specification is different
    ):
        with pytest.raises(FormError, match=HASHES):
            check_hashes([first, second])


# --- 2: a known difference without the result of the code ---------------------------------------


HELPER = """from typing import Annotated
from annotated_types import Ge


def h(x: Annotated[int, Ge(1)]) -> int:
    return x


def f(x: int) -> int:
    return h(x)
"""


@pytest.fixture
def helper(twins: tuple[Path, Json], tmp_path: Path) -> tuple[Path, str]:
    """The old report fails for x=0. Now both results are equal, but the helper forbids x=0.

    Return the project and the hash of its present program.
    """
    project, _ = twins
    write(tmp_path / "all", report_of(project, *F))
    (project / "implementation.py").write_text(HELPER)
    report = report_of(project)
    write(tmp_path / "now", report)
    [about_helper, about_result] = subject_in(report, "f")["methods"]["prove"]["goals"]
    assert about_helper["witness"]["arguments"][0]["value"] == "0"
    assert (about_helper["status"], about_result["status"]) == ("refuted", "proved")
    return project, subject_in(report, "f")["fingerprints"]["program"]


def saved_for(project: Path, folder: str, name: str, **origin: Any) -> Path:
    """Save the input x=0 of a case, with only the necessary fields and these ones."""
    save(project, 0, returns(0), "new")
    [file] = (project.parent / "new").iterdir()
    data = json.loads(file.read_text())
    references = data["origin"]["references"]
    data |= {"case": name, "origin": {"references": references, "program": None} | origin}
    file.unlink()
    return project.parent / write(project.parent / folder, data, f"{name}.json")


def reports(*programs: str) -> list[Json]:
    goals = ["result equals the model"]
    return [{"sha256": HASH, "program": program, "goals": goals} for program in programs]


@pytest.mark.parametrize("name", ["f", "g"])
@pytest.mark.parametrize("place", ["program", "code"])
def test_a_known_difference_that_python_does_not_show(
    helper: tuple[Path, str], place: str, name: str
) -> None:
    """The file does not run, but it says that exactly this program failed for x=0."""
    project, present = helper
    origins: dict[str, Json] = {
        "program": {"program": present},
        "code": {"program": present, "code": returns(1)},
    }
    file = saved_for(project, "keep", name, **origins[place])
    found = report_of(project, *KEEP)
    assert (found["exit_code"], outcomes(found)) == (1, ["contradiction"])
    assert replayed(found)["confirmation"] == "unstable"
    assert reasons(found) == (
        f"this program had a difference in keep/{file.name}, but Python does not show it"
    )


@pytest.mark.parametrize("name", ["f", "g"])
@pytest.mark.parametrize(
    "origin", [{"program": OTHER, "code": returns(1)}, {}, {"program": OTHER, "is_second": True}]
)
def test_a_report_about_a_goal_that_does_not_fail(
    helper: tuple[Path, str], origin: Json, name: str
) -> None:
    """The present program fails for x=0, but not in the goal that the file names."""
    project, present = helper
    programs = [OTHER, present] if "is_second" in origin else [present]
    origin = {key: value for key, value in origin.items() if key != "is_second"}
    file = saved_for(project, "keep", name, **origin, reports=reports(*programs))
    reason = "result equals the model: the goal does not fail for its input"
    assert refused(project, f"keep/{file.name}: {reason}")


def test_a_known_difference_that_runs(helper: tuple[Path, str]) -> None:
    project, present = helper
    options = (*F, "--replay", "keep")
    saved_for(project, "keep", "f", program=OTHER, reports=reports(present))
    assert outcomes(report_of(project, *options)) == ["contradiction"]
    saved_for(project, "keep", "f", program=OTHER, reports=reports(OTHER))
    assert outcomes(report_of(project, *options)) == ["equal"]


@pytest.mark.parametrize(("name", "expected"), [("f", ["contradiction", "equal"]), ("g", None)])
def test_a_known_difference_in_the_folder_of_replay(
    helper: tuple[Path, str], name: str, expected: list[str] | None
) -> None:
    """The old report is in the same folder. With the name `f`, both inputs run."""
    project, present = helper
    saved_for(project, "all", name, program=present)
    found = report_of(project, *F, "--replay", "all")
    assert (found["exit_code"], replayed(found)["confirmation"]) == (1, "unstable")
    assert sorted(outcomes(found)) == (expected or ["contradiction"])


@pytest.mark.parametrize("name", ["f", "g"])
def test_a_difference_of_another_program(helper: tuple[Path, str], name: str) -> None:
    project, present = helper
    saved_for(project, "keep", name, program=OTHER, reports=reports(OTHER, HASH))
    assert outcomes(report_of(project, *KEEP)) == ["equal"]
    file = saved_for(project, "keep", name, program=present, reports=reports(present))
    old = json.loads(file.read_text()) | {"specification": OTHER}
    write(project.parent / "keep", old, file.name)
    assert outcomes(report_of(project, *KEEP)) == ["equal"], "it is about another model"


def test_a_failed_goal_about_an_argument_is_no_difference(
    helper: tuple[Path, str], tmp_path: Path
) -> None:
    """The present program has a failed goal for x=0, but not about the result."""
    project, _ = helper
    write(tmp_path / "all", json.loads((tmp_path / "now" / "report.json").read_text()), "now.json")
    found = report_of(project, *KEEP)
    assert sorted(outcomes(found)) == ["equal", "no input"]
    assert "g" in {unused["case"] for unused in replayed(found)["unused_inputs"]}


@pytest.mark.parametrize("name", ["f", "g"])
def test_a_report_about_a_program_without_a_difference(
    twins: tuple[Path, Json], tmp_path: Path, name: str
) -> None:
    """All goals of the present program are true for x=0. So its report could not fail for it."""
    project, report = twins
    write(tmp_path / "all", report)
    (project / "implementation.py").write_text(MODEL)
    present = subject_in(report_of(project), "f")["fingerprints"]["program"]
    saved_for(project, "keep", name, program=OTHER, reports=reports(OTHER))
    assert outcomes(report_of(project, *KEEP)) == ["equal"]
    saved_for(project, "keep", name, program=OTHER, reports=reports(present))
    reason = "result equals the model: the goal does not fail for its input"
    assert refused(project, f"keep/{name}.json: {reason}")
    saved_for(project, "keep", name, program=present)
    assert refused(project, f"keep/{name}.json: this program has no difference for its input")


def test_a_program_that_comes_back(twins: tuple[Path, Json], tmp_path: Path) -> None:
    """A saved input names the program of the report, and the other program that ran."""
    project, report = twins
    first = (project / "implementation.py").read_text()
    write(tmp_path / "all", report)
    (project / "implementation.py").write_text(CODE.format("2 if x == 0 else x"))
    assert outcomes(report_of(project, *KEEP)) == ["different"]
    [file] = (tmp_path / "keep").iterdir()
    origin = json.loads(file.read_text())["origin"]
    assert origin["program"] != origin["reports"][0]["program"]
    for code, outcome in ((first, "different"), (MODEL, "equal")):
        (project / "implementation.py").write_text(code)
        assert outcomes(report_of(project, *F, "--replay", "keep")) == [outcome]
        assert outcomes(report_of(project, *KEEP)) == [outcome]


# --- Several statements about one input ----------------------------------------------------------


A, B = (Input("own", "f", HASH, HASH, CASE, (), goal=name, path=(name,)) for name in "ab")
SAVED = Input("other", "g", HASH, OTHER, CASE, (), expected=record(1, 2))


@pytest.mark.parametrize(
    ("others", "expected"),
    [
        ([], ["contradiction", "different"]),  # each goal of one report has its own item
        ([Input("other", "g", HASH, OTHER, CASE, (), goal="a", path=("a",))], None),
        ([Input("other", "g", OTHER, HASH, CASE, (), goal="a", path=("a",))], None),
        ([Input("other", "g", HASH, HASH, CASE, (), problem="not about the results")], None),
        ([Input("other", "g", HASH, HASH, CASE, (), goal="b", path=("b",))], None),
        ([Input("other", "g", HASH, HASH, CASE, (), expected=record(1, 2))], None),
        ([Input("other", "g", HASH, HASH, CASE, (), goal="a", path=("a",))], ["contradiction"] * 2),
        ([replace(SAVED, reported=(Reported(OTHER, HASH, (("b",),)),))], None),
        ([replace(SAVED, reported=(Reported(OTHER, OTHER, (("a",),)),))], None),
        (
            [replace(SAVED, reported=(Reported(OTHER, HASH, (("b",), ("a",))),))],
            ["contradiction"] * 2,
        ),
    ],
)
def test_two_goals_with_the_same_input(others: list[Input], expected: list[str] | None) -> None:
    """Python shows a difference in the field `b`, but not in the field `a`."""
    identity = Identity(HASH, HASH)
    facts = facts_in([A, B], others, identity)
    runs = Runs(record(1, 2), record(1, 7))
    items = [judge(given, (), runs, identity, facts) for given in (A, B)]
    assert [item.outcome for item in items] == (expected or ["contradiction", "different"])
    assert items[1].confirms_goal == (items[1].outcome == "different")


def test_the_input_must_be_the_same(helper: tuple[Path, str]) -> None:
    """Nothing runs with x=-1. So py-fv knows only that the difference is not impossible."""
    project, present = helper
    file = saved_for(project, "keep", "g", program=present)
    text = file.read_text()
    file.write_text(text.replace('"value": "0"', '"value": "-1"'))
    assert outcomes(report_of(project, *KEEP)) == ["equal"]
    file.write_text(text)
    assert outcomes(report_of(project, *KEEP)) == ["contradiction"]
