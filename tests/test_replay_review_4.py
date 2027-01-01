"""Each test is a finding of the fourth review of `--replay`, or another form of the mistake."""

import copy
import json
import shutil
import sys
from contextlib import suppress
from dataclasses import asdict
from functools import partial
from pathlib import Path
from typing import Any, Literal

import pytest
from projects import (
    CASE,
    Json,
    edit,
    failed_report,
    outcomes,
    pyfv,
    replayed,
    report_of,
    write_case,
)
from test_replay import CODE, MODEL, ONE, X_IS_1
from test_replay_review import F, replay, save
from test_replay_review_2 import PAIR, RETURNS_PAIR, Change, goals_of, verdict, write
from test_replay_review_3 import changes_of, project_with_all_verdicts

from pyfv import checker, worker
from pyfv.config import System, read_cases
from pyfv.inputs import Input, InputError, read_inputs
from pyfv.proving import NO_GOALS
from pyfv.replay import Item, Outcome, prepare
from pyfv.snapshot import Tree
from pyfv.strict_json import FormError, decode, encode, read_as
from pyfv.witness import Parameter
from pyfv.worker import Answer, Identity

OPEN: Json = {"status": "open", "answers": {"z3": "no answer", "cvc5": "no answer"}}
OPEN |= {"witness": None, "display_values": {}}
WRONG = "1 if x == 0 else x"


def codes(report: Json) -> list[str]:
    return [issue["code"] for issue in report["issues"]]


def reasons(report: Json) -> str:
    return "\n".join(str(item["reason"]) for item in replayed(report)["inputs"])


@pytest.fixture(scope="module")
def corrected(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A project after a repair, with a saved input that gives equal results.

    `proof.json` is about another program, and `replay.json` is the report of a replay.
    """
    folder = tmp_path_factory.mktemp("corrected")
    project = write_case(folder / "project", CODE.format("x + 2"), MODEL)
    write(folder, report_of(project, *F), "proof.json")
    (project / "implementation.py").write_text(CODE.format("x + 1"))
    failed_report(project, *F)
    options = ["--replay", "report.json", "--save", "saved"]
    write(folder, report_of(project, *F, *options), "replay.json")
    (project / "implementation.py").write_text(MODEL)
    assert replay(project, "saved")[0] == 0
    return folder


@pytest.fixture(scope="module")
def all_cases(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return project_with_all_verdicts(tmp_path_factory.mktemp("all"))


@pytest.fixture
def project(corrected: Path, tmp_path: Path) -> Path:
    return Path(shutil.copytree(corrected, tmp_path / "copy")) / "project"


# --- A report that did not prove the case ------------------------------------------------------


@pytest.mark.parametrize("answers", [("proved", "no answer"), ("no answer", "no answer")])
def test_an_open_goal_next_to_a_refuted_one(tmp_path: Path, answers: tuple[str, str]) -> None:
    """The run without the change is a confirmation, because then the only failed goal has one."""
    project = write_case(
        tmp_path / "project", RETURNS_PAIR.format("x", "x + 1"), RETURNS_PAIR.format("x", "x")
    )
    (project / "pairs.py").write_text(PAIR)
    report = failed_report(project, *F)
    assert replayed(replay(project, "report.json")[2])["confirmation"] == "confirmed"
    [goal] = [goal for goal in goals_of(report) if goal["result_path"] == ["a"]]
    goal |= OPEN | {"answers": dict(zip(("z3", "cvc5"), answers, strict=True))}
    write(tmp_path, report)
    exit_code, _, report = replay(project, "report.json")
    assert (exit_code, sorted(outcomes(report))) == (1, ["different", "no input"])
    assert replayed(report)["confirmation"] == "unavailable"
    assert "the goal is open: no solver refuted it" in reasons(report)


def not_run(report: Json) -> None:
    [subject] = report["subjects"]
    subject["methods"]["prove"] = {"summary": "NOT RUN"}
    subject["fingerprints"] = {"specification": None, "program": None}
    issue = {"code": "program_error", "message": "stopped", "subjects": []}
    report |= {"complete": False, "exit_code": 2, "next_action": "hold", "issues": [issue]}


def not_checked(report: Json) -> None:
    verdict("NOT CHECKED", "the model uses the code, so the proof is trivial", 2)(report)
    subject = {"kind": "case", "name": "f"}
    issue = {"code": "not_independent", "message": "f", "subjects": [subject]}
    report |= {"issues": [issue], "next_action": "hold"}


def only_open(report: Json) -> None:
    goals_of(report)[0].update(OPEN)


def no_program(report: Json) -> None:
    verdict("NOT TRANSLATABLE", "a loop")(report)
    report["subjects"][0]["fingerprints"]["program"] = None


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (only_open, "the goal is open"),
        (no_program, "the proof has no goals: a loop"),
        (verdict("FAILED", NO_GOALS), f"the proof has no goals: {NO_GOALS}"),
        (not_checked, "the proof has no goals: the model uses the code"),
        (not_run, "the proof did not run"),
    ],
)
def test_a_report_without_a_proof_never_disappears(
    project: Path, change: Change, reason: str
) -> None:
    """Next to a regression that gives equal results, the exit code cannot be 0."""
    report = json.loads((project.parent / "proof.json").read_text())
    change(report)
    write(project.parent / "saved", report)
    exit_code, _, found = replay(project, "saved")
    assert (exit_code, sorted(outcomes(found))) == (1, ["equal", "no input"])
    assert reason in reasons(found)
    [source] = replayed(found)["reports"]
    assert Path(source["file"]).name == "report.json"


def test_a_successful_proof_next_to_a_regression(project: Path) -> None:
    report = report_of(project, *F)
    write(project.parent / "saved", report)
    exit_code, _, found = replay(project, "saved")
    assert (exit_code, outcomes(found), replayed(found)["reports"]) == (0, ["equal"], [])
    write(project.parent, report)
    run = pyfv(project, *F, "--replay", "report.json")
    assert (run.returncode, "has no failed input for f" in run.stderr) == (2, True)


@pytest.mark.parametrize("name", ["empty", "unknown", "shared"])
def test_one_change_never_hides_a_case(all_cases: Path, tmp_path: Path, name: str) -> None:
    """Change each part of a genuine report alone. The number of entries stays the same."""
    report, cases = report_of(all_cases, "--only", name), read_cases(all_cases)
    file, expected = tmp_path / "a.json", 0 if name == "shared" else 1
    accepted = 0
    for number, (place, changed) in enumerate(changes_of(report)):
        if number % 3:
            continue
        file.write_text(json.dumps(changed))
        with suppress(InputError):
            assert len(read_inputs(file, name, cases).inputs) == expected, place
            accepted += 1
    assert accepted > 100


def test_a_run_that_stopped_before_the_proof(project: Path) -> None:
    """A genuine report without any case. Only a run about another case can be without a result."""
    registration = (project / "pyproject.toml").read_text()
    (project / "pyproject.toml").write_text("[")
    report = report_of(project, *F)
    (project / "pyproject.toml").write_text(registration)
    assert (report["subjects"], codes(report)) == ([], ["invalid_registration"])
    write(project.parent / "saved", report)
    exit_code, text, found = replay(project, "saved")
    assert (exit_code, codes(found)) == (2, ["invalid_input"])
    assert "report.json: it has no result for f" in text
    report["run"]["options"]["only"] = "g"
    write(project.parent / "saved", report)
    assert replay(project, "saved")[0] == 0


def test_code_without_a_translation(tmp_path: Path) -> None:
    """A genuine report without goals."""
    project = write_case(tmp_path / "project", CODE.format("hash(x)"), MODEL)
    write(tmp_path, report_of(project, *F))
    exit_code, _, report = replay(project, "report.json")
    assert (exit_code, outcomes(report)) == (1, ["no input"])
    assert replayed(report)["confirmation"] == "unavailable"


@pytest.mark.parametrize(
    "change",
    [
        lambda result: result.pop("inputs"),
        lambda result: result.pop("confirmation"),
        lambda result: result.pop("reports"),
        lambda result: result.update(summary="EQUAL"),
        lambda result: None,
    ],
    ids=["no inputs", "no confirmation", "no reports", "an unknown summary", "no change"],
)
def test_the_report_of_a_replay_in_a_folder(project: Path, change: Any) -> None:
    """py-fv never uses it. So it must also not ignore it."""
    report = json.loads((project.parent / "replay.json").read_text())
    change(report["subjects"][0]["methods"]["replay"])
    write(project.parent / "saved", report)
    exit_code, _, found = replay(project, "saved")
    assert (exit_code, codes(found)) == (2, ["invalid_input"])


# --- An input that contradicts a proof ---------------------------------------------------------


def as_proved(report: Json) -> Json:
    """Say that all goals are proved, and change each other part of the report too."""
    found = copy.deepcopy(report)
    for goal in goals_of(found):
        goal |= {"status": "proved", "answers": {"z3": "proved", "cvc5": "proved"}}
        goal |= {"witness": None, "display_values": {}}
    found["subjects"][0]["methods"]["prove"]["summary"] = "PROVED"
    return found | {"exit_code": 0, "next_action": "run_full"}


@pytest.mark.parametrize(
    "source", ["saved input", "another program", "another case", "an older model"]
)
def test_each_known_input_must_agree_with_a_proof(tmp_path: Path, source: str) -> None:
    project = write_case(tmp_path / "project", CODE.format(WRONG), MODEL)
    folder = tmp_path / "saved"
    false_proof = as_proved(report_of(project, *F))
    save(project, 1, ONE)  # an input for which the results are equal
    if source == "saved input":
        save(project, 0, {"returned": {"type": "int", "value": "0"}})
    if source == "another program":
        (project / "implementation.py").write_text(CODE.format("5 if x == 0 else x"))
        write(folder, report_of(project, *F), "a.json")
        (project / "implementation.py").write_text(CODE.format(WRONG))
    if source == "an older model":
        (project / "reference.py").write_text(CODE.format("x + 0"))
        write(folder, report_of(project, *F), "a.json")
        (project / "reference.py").write_text(MODEL)
    if source == "another case":
        save(project, 0, {"returned": {"type": "int", "value": "0"}})
        [file] = [file for file in folder.iterdir() if '"value": "0"' in file.read_text()]
        edit(file, '"case": "f"', '"case": "g"')
        edit(file, '"implementation:f"', '"other:f"')
        text = 'g = { code = "other:f", model = "reference:f" }\nf = {'
        edit(project / "pyproject.toml", "f = {", text)
        (project / "other.py").write_text(MODEL)
    before = replay(project, "saved")
    write(folder, false_proof, "proof.json")
    exit_code, text, report = replay(project, "saved")
    expected = {"another case": 0, "an older model": 2}
    assert before[0] == expected.get(source, 1)
    assert (exit_code, codes(report)) == (2, ["invalid_input"])
    assert "it is proved, but it fails for an input in" in text


GE = "from typing import Annotated\n\nfrom annotated_types import Ge\n\n\n"
HELPER = "def helper(x: Annotated[int, Ge(1)]) -> int:\n    return x\n\n\n"
ABOVE_ZERO = "def f(x: Annotated[int, Ge(0)]) -> int:\n    return {}\n"


@pytest.fixture
def helper(tmp_path: Path) -> tuple[Path, Json]:
    """A project whose only failed goal is about the argument of a helper, and its report."""
    code = GE + HELPER + ABOVE_ZERO.format("helper(x)")
    project = write_case(tmp_path / "project", code, GE + ABOVE_ZERO.format("x"))
    report = failed_report(project, *F)
    [failed] = [goal for goal in goals_of(report) if goal["status"] == "refuted"]
    assert (failed["is_result"], failed["witness"]["status"]) == (False, "candidate")
    return project, report


def test_an_input_of_a_goal_that_is_not_about_the_results(helper: tuple[Path, Json]) -> None:
    """No replay can use it, but it is still an exact input for the model."""
    project, report = helper
    folder = project.parent / "saved"
    write(folder, report, "a.json")
    write(folder, as_proved(report), "b.json")
    exit_code, text, found = replay(project, "saved")
    assert (exit_code, codes(found)) == (2, ["invalid_input"])
    assert "it is proved, but it fails for an input in saved/a.json" in text


def test_an_input_for_an_older_model_next_to_a_genuine_proof(project: Path) -> None:
    (project / "reference.py").write_text(CODE.format("x + 1 - 1"))
    write(project.parent / "saved", report_of(project, *F))
    exit_code, _, report = replay(project, "saved")
    assert (exit_code, outcomes(report)) == (2, ["stale"])
    assert codes(report) == ["incomplete_replay"]


# --- The values for a person -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("values", "is_correct"),
    [
        ({"x": "123"}, False),
        ({"x": "00"}, False),
        ({"b": "True"}, False),
        ({"x": "0", "b": "False"}, True),
        ({"x": "0"}, True),
        ({}, True),  # z3 can leave out a value
        ({"another": "1"}, False),  # the values belong to parameters
    ],
    ids=str,
)
def test_the_shown_values_are_the_exact_ones(
    tmp_path: Path, values: dict[str, str], is_correct: bool
) -> None:
    text = "def f(x: int, b: bool) -> int:\n    return {}\n"
    code = text.format("1 if x == 0 and not b else x")
    project = write_case(tmp_path / "project", code, text.format("x"))
    report = failed_report(project, *F)
    [goal] = goals_of(report)
    assert goal["display_values"] == {"b": "False", "x": "0"}
    goal["display_values"] = values
    write(tmp_path, report)
    exit_code, found, report = replay(project, "report.json")
    assert exit_code == (1 if is_correct else 2)
    assert ("different values of" in found) is not is_correct
    assert codes(report) == ([] if is_correct else ["invalid_input"])


# --- The answer of the first process -----------------------------------------------------------


@pytest.fixture(scope="module")
def answer(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Json]:
    """A project, and the content of a genuine answer with a case and a system."""
    project = write_case(tmp_path_factory.mktemp("answer") / "project", CODE.format("x + 1"), MODEL)
    (project / "s.tla").write_text("---- MODULE s ----\nCONSTANT F(_)\n====\n")
    system = System("s.tla", {"F": "reference:f"})
    tree = Tree(project, project, frozenset(), (str(project), *sys.path), project)
    content: list[Json] = []

    def keep(data: bytes) -> Json:
        content.append(decode(data))
        return content[-1]

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(worker, "decode", keep)
        worker.run(tree, read_cases(project), {"s": system}, compare=False)
    found = content[0]  # the other processes give the same answers
    failed_report(project, *F)
    return project, found


def test_an_answer_becomes_exactly_its_objects(answer: tuple[Path, Json]) -> None:
    """Change each part alone. The reader rejects the answer, or it loses nothing."""
    file = {"path": "a.py", "digest": "0", "package": "", "is_installed": False}
    described: Json = {"files": {"a": file}, "problem": None, "code": None}
    described |= {"files_of_code": {}, "installed": ["a"], "outside": ["a"]}
    described["permitted"] = {"values": [["x", "Int"]], "invalid": "a", "texts": ["a"]}
    genuine = answer[1] | {"described": {"case f": described}}
    assert decode(encode(asdict(read_as(Answer, genuine)))) == genuine
    results = []
    for place, changed in changes_of(genuine):
        try:
            found = read_as(Answer, changed)
        except FormError:
            results.append(False)
            continue
        results.append(True)
        assert json.dumps(asdict(found)) == json.dumps(changed), place
    assert results.count(False) > 1_000
    assert results.count(True) > 100  # another text is possible


@pytest.mark.parametrize("is_replay", [False, True])
@pytest.mark.parametrize(
    "change",
    [
        {},
        [],
        None,
        {"error": 1},
        {"error": "stopped", "cases": {}},
        {"cases": ...},
        {"cases": None},
        {"cases": {}},
        {"cases": {"f": {}}},
        {"cases": {"f": None}},
        {"identities": {}},
        {"systems": []},
        {"described": None},
    ],
    ids=str,
)
def test_an_answer_that_is_not_complete(
    answer: tuple[Path, Json],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    change: Any,
    is_replay: bool,
) -> None:
    """The checker still writes a report."""
    project, content = answer
    if change and "error" not in change:
        content = {**content, "systems": {}, **change}
        content = {name: value for name, value in content.items() if value is not ...}
    else:
        content = change
    monkeypatch.setattr(worker, "decode", lambda _: content)
    options = [str(project), *F, "--format", "json"]
    options += ["--replay", str(project.parent / "report.json")] if is_replay else []
    assert checker.main(options, sys.path, []) == 2
    report = json.loads(capsys.readouterr().out)
    assert codes(report) == ["program_error"]


def test_an_answer_with_another_system(
    answer: tuple[Path, Json],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The run was only about `f`, so nobody asked for the system."""
    project, content = answer
    monkeypatch.setattr(worker, "decode", lambda _: content)
    assert checker.main([str(project), *F, "--format", "json"], sys.path, []) == 2
    assert codes(json.loads(capsys.readouterr().out)) == ["program_error"]


def test_the_types_that_a_reader_knows() -> None:
    read = partial(read_as, tuple[tuple[str, int], ...] | None)
    assert read([["a", 1]]) == (("a", 1),)
    assert read(None) is None
    wrong_pairs: list[Any] = [["a", 1, 2], ["a"], ["a", True], ["a", "1"], ("a", 1)]
    for data in [*([pair] for pair in wrong_pairs), {}, "", 0]:
        with pytest.raises(FormError):
            read(data)
    with pytest.raises(FormError):  # nobody checks this type, so nothing has it
        read_as(Literal["a"], "a")


# --- A known change of the model ---------------------------------------------------------------


def test_another_model_is_more_important_than_a_missing_input(helper: tuple[Path, Json]) -> None:
    project, report = helper
    exit_code, _, found = replay(project, "report.json")
    assert (exit_code, outcomes(found)) == (1, ["no input"])
    edit(project / "reference.py", "return x", "return x + 0")
    exit_code, _, found = replay(project, "report.json")
    assert (exit_code, outcomes(found)) == (2, ["stale"])
    no_program(report)
    write(project.parent, report)
    exit_code, _, found = replay(project, "report.json")
    assert (exit_code, outcomes(found)) == (2, ["stale"])


def test_no_hash_is_not_a_known_hash() -> None:
    """A report of an older version has no hash, and an unreadable model has none too."""
    given = Input("report.json", "f", None, None, CASE, (X_IS_1,))
    ready = prepare(
        given, Identity(parameters=(Parameter("x", "x", "positional_or_keyword", "int"),))
    )
    assert isinstance(ready, Item)
    assert ready.outcome is Outcome.STALE
