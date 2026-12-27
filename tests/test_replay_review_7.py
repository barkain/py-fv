"""Each test is a finding of the seventh review of `--replay`, or another form of the mistake.

A hash says what a file is about, and never the name of the case.
"""

import copy
import json
from collections.abc import Iterator
from contextlib import nullcontext
from itertools import cycle
from pathlib import Path
from typing import Any

import pytest
from projects import CASE, DOCS, SCHEMA, Json, edit, outcomes, replayed, report_of, write_case
from test_replay import CODE, HASH, MODEL, ONE
from test_replay_review import F, replay, returns, save
from test_replay_review_2 import GOALS, goals_of, write
from test_replay_review_3 import places_in, project_with_all_verdicts, rejected
from test_replay_review_4 import WRONG, as_proved, codes, reasons
from test_replay_review_5 import CONTRADICTS

from pyfv.config import read_cases
from pyfv.inputs import Found, Input, InputError, check_reports
from pyfv.proving import Report, Translation
from pyfv.replay import Runs, facts_in, judge
from pyfv.reports import Proof, arguments_of, check_proofs, proofs_in
from pyfv.solve import Check, Problem, Status
from pyfv.strict_json import FormError
from pyfv.witness import Argument, Parameter
from pyfv.worker import Identity

TWO_CODES = 'g = { code = "implementation:g", model = "reference:f" }\nf = {'
HASHES = "the fingerprints of two cases do not agree with their functions"


# --- 1: a second name for the same program -----------------------------------------------------


@pytest.fixture
def twins(tmp_path: Path) -> tuple[Path, Json]:
    """`f` and `g` have the same functions. Return the project and its report about both."""
    project = write_case(tmp_path / "project", CODE.format(WRONG), MODEL)
    same = 'g = { code = "implementation:f", model = "reference:f" }\nf = {'
    edit(project / "pyproject.toml", "f = {", same)
    return project, report_of(project)


def subject_in(report: Json, name: str) -> Json:
    found: list[Json] = [subject for subject in report["subjects"] if subject["name"] == name]
    [subject] = found
    return subject


def say_proved(report: Json, name: str) -> None:
    """Change the complete proof of one case, but no other part of the report."""
    alone = as_proved({"subjects": [subject_in(report, name)]})["subjects"][0]
    subject_in(report, name)["methods"] = alone["methods"]


def test_a_genuine_report_with_two_names(twins: tuple[Path, Json], tmp_path: Path) -> None:
    project, report = twins
    assert subject_in(report, "f")["fingerprints"] == subject_in(report, "g")["fingerprints"]
    write(tmp_path / "all", report)
    found = replayed(report_of(project, *F, "--replay", "all", "--save", "saved"))
    assert (found["confirmation"], len(found["inputs"]), len(found["reports"])) == (
        "confirmed",
        1,
        1,
    )
    assert [unused["case"] for unused in found["unused_inputs"]] == ["g"]
    [file] = (tmp_path / "saved").iterdir()
    [origin] = json.loads(file.read_text())["origin"]["reports"]
    assert origin["goals"] == ["result equals the model"]


@pytest.mark.parametrize("is_alone", [False, True])
@pytest.mark.parametrize(("proved", "selected"), [("g", "f"), ("f", "g")])
def test_a_false_proof_with_another_name(
    twins: tuple[Path, Json], tmp_path: Path, proved: str, selected: str, is_alone: bool
) -> None:
    project, report = twins
    if is_alone:  # each case has its own file
        write(tmp_path / "all", as_proved(report_of(project, "--only", proved)), "a.json")
        report = report_of(project, "--only", selected)
    else:
        say_proved(report, proved)
    write(tmp_path / "all", report, "b.json")
    found = report_of(project, "--only", selected, "--replay", "all", "--save", "saved")
    assert (found["exit_code"], codes(found)) == (2, ["invalid_input"])
    place = f"all/{'a' if is_alone else 'b'}.json: {proved}: result equals the model"
    assert f"{place}: {CONTRADICTS} all/b.json" in found["issues"][0]["message"]
    assert not (tmp_path / "saved").exists()


def test_a_false_proof_with_another_name_in_the_folder_of_save(
    twins: tuple[Path, Json], tmp_path: Path
) -> None:
    project, _ = twins
    write(tmp_path / "keep", as_proved(report_of(project, "--only", "g")), "g.json")
    write(tmp_path / "all", report_of(project, *F))
    found = report_of(project, *F, "--replay", "all", "--save", "keep")
    assert (found["exit_code"], codes(found)) == (2, ["invalid_input"])


def test_other_goals_with_another_name(twins: tuple[Path, Json], tmp_path: Path) -> None:
    project, report = twins
    subject_in(report, "g")["methods"]["prove"]["goals"][0]["where"] = "x"
    write(tmp_path / "saved", report)
    assert replay(project, "saved")[0] == 1, "nobody compares this text"
    goal = subject_in(report, "g")["methods"]["prove"]["goals"][0]
    goal |= {"is_result": False, "result_path": None, "name": "another goal"}
    write(tmp_path / "saved", report)
    assert rejected(project, f"g: {GOALS}")


@pytest.mark.parametrize("name", ["program", "specification"])
def test_other_hashes_for_the_same_functions(
    twins: tuple[Path, Json], tmp_path: Path, name: str
) -> None:
    """With another hash, the false proof would be about a version that nobody knows."""
    project, report = twins
    say_proved(report, "g")
    subject_in(report, "g")["fingerprints"][name] = "0" * 64
    write(tmp_path / "saved", report)
    assert rejected(project, HASHES)


@pytest.mark.parametrize("name", ["code", "model", "rules"])
def test_other_functions_for_the_same_hashes(twins: tuple[Path, Json], name: str) -> None:
    _, report = twins
    assert len(proofs_in(report)) == 2
    subject_in(report, "g")["references"][name] = "another:f"
    with pytest.raises(FormError, match=HASHES):
        proofs_in(report)


def test_two_names_for_each_kind_of_verdict(tmp_path: Path) -> None:
    """py-fv really gives equal hashes to equal functions, also without a proof."""
    project = project_with_all_verdicts(tmp_path)
    text = (project / "pyproject.toml").read_text()
    lines = [line for line in text.splitlines() if " = { code = " in line]
    again = "\n".join(f"second_{line}" for line in lines)
    (project / "pyproject.toml").write_text(text + again + "\n")
    report = report_of(project)  # `report_of` also reads the report again
    for subject in report["subjects"]:
        if not (name := subject["name"]).startswith("second_"):
            other = subject_in(report, f"second_{name}")
            assert subject["fingerprints"] == other["fingerprints"]
            assert subject["methods"] == other["methods"]
    assert len(report["subjects"]) == 2 * len(lines) > 10


def test_several_cases_without_a_hash(tmp_path: Path) -> None:
    """py-fv cannot translate two different functions. A missing hash is not an equal hash."""
    text = CODE.format("x") + "\n\n" + CODE.format("x").replace("def f", "def g")
    project = write_case(
        tmp_path / "project", text.replace("return x", "print(x)\n    return x"), MODEL
    )
    edit(project / "pyproject.toml", "f = {", TWO_CODES)
    report = report_of(project)
    assert [s["fingerprints"]["program"] for s in report["subjects"]] == [None, None]
    assert [proof.program for proof in proofs_in(report)] == [None, None]


def test_a_genuine_proof_after_a_change_of_the_registration(
    twins: tuple[Path, Json], tmp_path: Path
) -> None:
    """`g` was proved, so its name can hide no input. Now `f` has the functions of `g`."""
    project, _ = twins
    (project / "other.py").write_text(MODEL)
    old = 'g = { code = "implementation:f"'
    edit(project / "pyproject.toml", old, 'g = { code = "other:f"')
    write(tmp_path / "saved", report_of(project))
    edit(project / "pyproject.toml", 'f = { code = "implementation:f"', 'f = { code = "other:f"')
    edit(project / "pyproject.toml", 'g = { code = "other:f"', old)
    exit_code, _, found = replay(project, "saved")
    assert (exit_code, outcomes(found)) == (0, ["equal"])


def without_answer(report: Json) -> Json:
    """Return the report of a run in which the time was over."""
    found = copy.deepcopy(report)
    goal = {"status": "open", "answers": {"z3": "no answer", "cvc5": "proved"}}
    goals_of(found)[0].update(goal, witness=None, display_values={})
    found["subjects"][0]["methods"]["prove"]["summary"] = "FAILED"
    return found


def test_a_goal_without_an_answer_is_no_contradiction(tmp_path: Path) -> None:
    project = write_case(tmp_path / "project", MODEL, MODEL)
    proved = report_of(project, *F)
    write(tmp_path / "saved", proved, "a.json")
    failed = without_answer(proved) | {"exit_code": 1, "next_action": "investigate"}
    write(tmp_path / "saved", failed, "b.json")
    exit_code, _, found = replay(project, "saved")
    assert (exit_code, outcomes(found)) == (1, ["no input"])


def without_exact_input(report: Json) -> Json:
    found = copy.deepcopy(report)
    reason = "a parameter has no exact value"
    goals_of(found)[0]["witness"] = {"status": "incomplete", "reason": reason, "arguments": []}
    return found


@pytest.mark.parametrize("name", ["f", "g"])
def test_a_proof_and_a_refuted_goal_without_an_input(
    twins: tuple[Path, Json], tmp_path: Path, name: str
) -> None:
    project, _ = twins
    write(tmp_path / "saved", without_exact_input(report_of(project, *F)), "a.json")
    exit_code, _, found = replay(project, "saved")
    assert (exit_code, outcomes(found)) == (1, ["no input"])
    write(tmp_path / "saved", as_proved(report_of(project, "--only", name)), "b.json")
    message = "it is proved, but it is refuted in saved/a.json: f"
    assert rejected(project, f"saved/b.json: {name}: result equals the model: {message}")


# --- What the model returned, and what the program did -----------------------------------------


def saved_for(project: Path, name: str, expected: Json, folder: str, **origin: Any) -> Path:
    """Save the input x=1 of a case. `f` and `g` have the same hash of the model."""
    save(project, 1, expected, "new")
    [file] = (project.parent / "new").iterdir()
    data = json.loads(file.read_text())
    data["case"] = name
    data["origin"] |= origin
    file.unlink()
    return project.parent / write(project.parent / folder, data, f"{name}.json")


def test_two_results_for_one_input_with_two_names(twins: tuple[Path, Json], tmp_path: Path) -> None:
    project, _ = twins
    saved_for(project, "f", ONE, "saved")
    file = saved_for(project, "g", ONE, "saved")
    assert (replay(project, "saved")[0], file.name) == (0, "g.json")
    file = saved_for(project, "g", returns(7), "saved")
    assert rejected(project, "saved/f.json and saved/g.json have different results for one input")
    old = json.loads(file.read_text()) | {"specification": "0" * 64}
    write(tmp_path / "saved", old, "g.json")
    assert replay(project, "saved")[0] == 0, "another model can return another value"


@pytest.mark.parametrize("name", ["f", "g"])
def test_another_result_in_a_file_that_does_not_run(
    twins: tuple[Path, Json], tmp_path: Path, name: str
) -> None:
    """A report has no result of the model. So only the run can show this."""
    project, _ = twins
    (project / "implementation.py").write_text(CODE.format("5 if x == 1 else x"))
    write(tmp_path / "all", report_of(project, *F))
    (project / "implementation.py").write_text(MODEL)
    options = (*F, "--replay", "all", "--save", "keep")
    file = saved_for(project, name, ONE, "keep")
    assert outcomes(report_of(project, *options)) == ["equal"]
    saved_for(project, name, returns(7), "keep")
    found = report_of(project, *options)
    assert (found["exit_code"], outcomes(found)) == (1, ["unstable"])
    assert reasons(found) == f"the model returns 1, but in keep/{file.name} it returns 7"
    old = json.loads(file.read_text()) | {"specification": "0" * 64}
    write(tmp_path / "keep", old, file.name)
    assert outcomes(report_of(project, *options)) == ["equal"], "it is about another model"


def test_a_difference_of_this_program_with_another_name(
    twins: tuple[Path, Json], tmp_path: Path
) -> None:
    """The file of `g` says that exactly this program had a difference for x=1."""
    project, _ = twins
    (project / "implementation.py").write_text(MODEL)
    program = report_of(project, *F)["subjects"][0]["fingerprints"]["program"]
    saved_for(project, "f", ONE, "saved")
    saved_for(project, "g", ONE, "saved", program="0" * 64)
    assert replay(project, "saved")[0] == 0
    saved_for(project, "g", ONE, "saved", program=program)
    assert rejected(project, "saved/g.json: this program has no difference for its input")


def test_a_program_without_a_hash(twins: tuple[Path, Json]) -> None:
    """py-fv cannot translate the code. Files without a hash are not about this program."""
    project, _ = twins
    (project / "implementation.py").write_text(MODEL.replace("return x", "print(x)\n    return x"))
    for name in "fg":  # two versions of the code without a hash can have different results
        saved_for(project, name, ONE, "saved", program=None, code=returns(ord(name)))
    write(project.parent / "saved", report_of(project, "--only", "g"))
    exit_code, _, found = replay(project, "saved")
    assert (exit_code, outcomes(found)) == (0, ["equal"])


def test_another_result_in_the_file_of_the_input(twins: tuple[Path, Json]) -> None:
    project, _ = twins
    saved_for(project, "f", returns(7), "saved")
    exit_code, _, found = replay(project, "saved")
    assert (exit_code, outcomes(found)) == (1, ["unstable"])
    assert reasons(found) == "the model returns 1, but in saved/f.json it returns 7"


def record(first: int, second: int) -> Json:
    fields = {"a": returns(first)["returned"], "b": returns(second)["returned"]}
    return {"returned": {"type": "record", "class": "pairs.Pair", "fields": fields}}


@pytest.mark.parametrize(
    ("path", "code", "known", "expected"),
    [
        (("a",), record(1, 2), None, "contradiction"),
        (("a",), record(1, 7), None, "contradiction"),  # the field of the goal is equal
        (("b",), record(1, 7), None, "different"),
        ((), record(1, 7), record(1, 7), "different"),
        ((), record(1, 7), record(1, 8), "unstable"),
        ((), record(1, 2), record(1, 7), "contradiction"),  # not only another result
    ],
)
def test_what_the_same_program_did_before(
    path: tuple[str, ...], code: Json, known: Json | None, expected: str
) -> None:
    source = Input("own", "f", HASH, HASH, CASE, (), goal="a goal", path=path)
    other = Input("other", "g", HASH, HASH, CASE, (), expected=record(1, 2), code=known)
    identity = Identity(HASH, HASH)
    facts = facts_in([source], [other], identity)
    item = judge(source, (), Runs(record(1, 2), code), identity, facts)
    assert item.outcome == expected
    if expected == "unstable":
        assert "in other it returns Pair(a=1, b=8)" in (item.reason or "")


# --- A statement in a file whose input does not run --------------------------------------------


@pytest.fixture
def wrong(twins: tuple[Path, Json]) -> tuple[Path, str]:
    """The code returns 2 for x=1. Return the project and the hash of its program."""
    project, _ = twins
    (project / "implementation.py").write_text(CODE.format("2 if x == 1 else x"))
    report = report_of(project, *F)
    write(project.parent / "all", report)
    return project, report["subjects"][0]["fingerprints"]["program"]


KEEP = (*F, "--replay", "all", "--save", "keep")


def refused(project: Path, message: str) -> bool:
    report = report_of(project, *KEEP)
    [issue] = report["issues"]
    return (report["exit_code"], issue["code"]) == (2, "invalid_input") and (
        message in issue["message"]
    )


@pytest.mark.parametrize("name", ["f", "g"])
def test_a_difference_that_the_program_does_not_have(wrong: tuple[Path, str], name: str) -> None:
    """The input x=1 breaks the goal, and x=5 does not."""
    project, program = wrong
    file = saved_for(project, name, ONE, "keep", program=program, code=returns(2))
    assert replayed(report_of(project, *KEEP))["confirmation"] == "confirmed"
    text = file.read_text()
    changed = json.loads(text) | {"expected": returns(5)}
    changed["arguments"][0]["value"] = "5"
    write(project.parent / "keep", changed, file.name)
    message = f"keep/{name}.json: this program has no difference for its input"
    assert refused(project, message)
    changed["origin"]["program"] = "0" * 64
    write(project.parent / "keep", changed, file.name)
    assert replayed(report_of(project, *KEEP))["confirmation"] == "confirmed"


def test_a_saved_difference_that_runs(wrong: tuple[Path, str]) -> None:
    """No goal of this program is false for x=5. But a proof can be wrong, so Python decides."""
    project, program = wrong
    file = saved_for(project, "f", returns(5), "saved", program=program, code=returns(6))
    data = json.loads(file.read_text())
    data["arguments"][0]["value"] = "5"
    file.write_text(json.dumps(data))
    exit_code, _, found = replay(project, "saved")
    assert (exit_code, outcomes(found)) == (1, ["contradiction"])


GOAL = "(declare-const x Int)\n(declare-const y Int)\n(assert (= x {}))"
X = Parameter("x", "x", "positional_or_keyword", "int")
X_IS_1 = (Argument("x", "positional_or_keyword", 1),)


def goals(*values: str) -> Translation:
    """Each goal says that `x` is not this value. So the input x=1 does not decide the value `y`."""
    problems = tuple(Problem(f"not {value}", "", GOAL.format(value)) for value in values)
    return Translation(problems, parameters=(X,))


@pytest.mark.parametrize(
    ("values", "is_correct"),
    [
        ((), True),
        ("y", True),
        ("17", True),
        ("71", True),
        ("y7", True),
        ("7", False),
        ("78", False),
    ],
)
def test_the_goals_of_a_saved_difference(tmp_path: Path, values: str, is_correct: bool) -> None:
    """One false goal is enough. Without a goal, or if a goal is not decided, nobody knows it."""
    project = write_case(tmp_path / "project", MODEL, MODEL)
    specification, program = "1" * 64, "2" * 64
    found = Found((), (Input("a", "f", specification, program, CASE, X_IS_1, expected=ONE),))
    identity = Identity(specification, program, (X,))
    expected: Any = nullcontext()
    if not is_correct:
        expected = pytest.raises(InputError, match="^a: this program has no difference")
    with expected:
        check_reports(found, "f", read_cases(project), identity, goals(*values))


@pytest.mark.parametrize(("value", "is_correct"), [("y", True), ("7", True), ("1", False)])
def test_a_proved_goal_with_an_input_that_does_not_decide_it(value: str, is_correct: bool) -> None:
    check = Check(f"not {value}", "", Status.PROVED, {}, {})
    proof = Proof("f", CASE, Report((check,)))
    expected: Any = nullcontext()
    if not is_correct:
        expected = pytest.raises(FormError, match="it is proved, but it fails for an input in b")
    with expected:
        check_proofs([("a", proof)], {X_IS_1: "b"}, {}, goals(value))


@pytest.mark.parametrize("name", ["f", "g"])
@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"name": "y"}, "x: another name than in the model"),
        ({"type": "bool", "value": True}, "x has another type"),
    ],
)
def test_arguments_that_the_model_cannot_have(
    wrong: tuple[Path, str], name: str, change: Json, message: str
) -> None:
    project, program = wrong
    file = saved_for(project, name, ONE, "keep", program=program, code=returns(2))
    data = json.loads(file.read_text())
    data["arguments"][0] |= change
    write(project.parent / "keep", data | {"specification": "0" * 64}, file.name)
    assert outcomes(report_of(project, *KEEP)) == ["different"], "another model can have them"
    data["origin"]["program"] = None
    write(project.parent / "keep", data, file.name)
    assert refused(project, f"keep/{name}.json: {message}")


@pytest.mark.parametrize("name", ["f", "g"])
def test_another_specification_for_the_same_program(wrong: tuple[Path, str], name: str) -> None:
    project, _ = wrong
    report = report_of(project, "--only", name)
    report["subjects"][0]["fingerprints"]["specification"] = "0" * 64
    write(project.parent / "all", report, "b.json")
    assert refused(project, "all/b.json: this program has another specification")
    report["subjects"][0]["fingerprints"]["program"] = "0" * 64
    write(project.parent / "all", report, "b.json")
    codes_found = codes(report_of(project, *KEEP))
    assert codes_found == (["incomplete_replay"] if name == "f" else []), "it is another version"


@pytest.mark.parametrize("name", ["f", "g"])
def test_another_result_of_the_same_program(wrong: tuple[Path, str], name: str) -> None:
    project, program = wrong
    saved_for(project, name, ONE, "keep", program=program, code=returns(99))
    found = report_of(project, *KEEP)
    assert (found["exit_code"], outcomes(found)) == (1, ["unstable"])
    assert reasons(found) == f"the code returns 2, but in keep/{name}.json it returns 99"
    saved_for(project, "f" if name == "g" else "g", ONE, "all", program=program, code=returns(2))
    assert refused(project, "have different results for one input")
    saved_for(project, name, ONE, "keep", program="0" * 64, code=returns(99))
    assert outcomes(report_of(project, *KEEP))[0] == "different", "it is another program"


@pytest.mark.parametrize("place", ["expected", "origin.code"])
def test_a_result_with_an_unknown_field(twins: tuple[Path, Json], place: str) -> None:
    """The schema permits it, but then two equal results could look different."""
    project, _ = twins
    note = ONE | {"note": 1}
    saved_for(project, "g", ONE, "saved")
    assert replay(project, "saved")[2]["issues"][0]["code"] == "nothing_checked"
    if place == "expected":
        saved_for(project, "g", note, "saved")
    else:
        saved_for(project, "g", ONE, "saved", code=note)
    assert rejected(project, f"saved/g.json: {place}: expected a returned value or a raised error")


@pytest.mark.parametrize("name", ["f", "g"])
def test_a_saved_difference_with_two_equal_results(wrong: tuple[Path, str], name: str) -> None:
    """The input x=1 breaks the goal of this program, but no report with this input is here."""
    project, program = wrong
    report = without_exact_input(report_of(project, *F))
    write(project.parent / "all", report)
    file = saved_for(project, name, ONE, "keep", program=program, code=returns(2))
    assert outcomes(report_of(project, *KEEP)) == ["no input"]
    saved_for(project, name, ONE, "keep", program=program, code=ONE)
    assert refused(project, f"keep/{name}.json: both results are equal")
    data = json.loads(file.read_text()) | {"specification": "0" * 64}
    write(project.parent / "keep", data, file.name)
    reason = "a person renewed the file for another model, and then the old model came back"
    assert outcomes(report_of(project, *KEEP)) == ["no input"], reason


# --- A normal history ----------------------------------------------------------------------------


def renew(project: Path, file: Path, case: str, expected: Json, parameter: str = "x") -> None:
    """Change a saved input for the present model, as the guide says. `origin` stays old."""
    subject = subject_in(report_of(project, "--only", case), case)
    data = json.loads(file.read_text())
    data |= {"specification": subject["fingerprints"]["specification"], "expected": expected}
    data["arguments"][0]["name"] = parameter
    data["origin"]["references"] = subject["references"]
    file.write_text(json.dumps(data))


@pytest.mark.parametrize("parameter", ["x", "y"])
def test_a_model_that_comes_back(tmp_path: Path, parameter: str) -> None:
    """A person renewed the regression for another model. Then the old model came back."""
    code = CODE.format("2 if x == 1 else x")
    project = write_case(tmp_path / "project", code, MODEL)
    write(tmp_path / "all", report_of(project, *F))
    [first] = replayed(report_of(project, *KEEP))["inputs"]
    file = tmp_path / first["saved_as"]
    new = MODEL.replace("return x", "return x + 6").replace("x", parameter)
    for module in ("implementation.py", "reference.py"):
        (project / module).write_text(new)
    renew(project, file, "f", returns(7), parameter)
    text = file.read_text()
    assert outcomes(report_of(project, *F, "--replay", "keep")) == ["equal"]
    (project / "implementation.py").write_text(code)
    (project / "reference.py").write_text(MODEL)
    for ending in ("-2", "-2"):  # the second time, the folder has this input
        found = report_of(project, *KEEP)
        [item] = replayed(found)["inputs"]
        assert (item["outcome"], replayed(found)["confirmation"]) == ("different", "confirmed")
        assert item["saved_as"] == f"keep/{file.stem}{ending}.json"
    assert file.read_text() == text
    assert outcomes(report_of(project, *F, "--replay", "keep")) == ["different", "stale"]


def test_a_new_model_for_one_of_two_names(twins: tuple[Path, Json]) -> None:
    """The renewed file of `f` still has the program of both cases, but it is not about `g`."""
    project, _ = twins
    (project / "implementation.py").write_text(CODE.format("2 if x == 1 else x"))
    program = report_of(project, *F)["subjects"][0]["fingerprints"]["program"]
    for name in "fg":
        saved_for(project, name, ONE, "saved", program=program, code=returns(2))
    (project / "newer.py").write_text(MODEL.replace("return x", "return x + 1"))
    old = 'f = { code = "implementation:f", model = "reference:f" }'
    edit(project / "pyproject.toml", old, old.replace("reference", "newer"))
    renew(project, project.parent / "saved/f.json", "f", returns(2))
    for name in "fg":
        report = report_of(project, "--only", name, "--replay", "saved")
        assert outcomes(report) == ["equal" if name == "f" else "different"]
        assert [each["case"] for each in replayed(report)["unused_inputs"]] == ["gf"[name == "g"]]


def test_a_model_that_raises_an_error_now(tmp_path: Path) -> None:
    """The saved input says that the present model returned a value."""
    record = "    x: int\n\n    def __post_init__(self) -> None:\n        assert self.x < 1\n"
    head = "from kinds import P\n\n\ndef f(x: int) -> P:\n    return P(x)\n"
    project = write_case(tmp_path / "project", head, head)
    start = "from dataclasses import dataclass\n\n\n@dataclass(frozen=True)\nclass P:\n"
    (project / "kinds.py").write_text(start + record)
    value = {"type": "record", "class": "kinds.P", "fields": {"x": ONE["returned"]}}
    save(project, 1, {"returned": value})
    exit_code, _, found = replay(project, "saved")
    assert (exit_code, outcomes(found)) == (1, ["unstable"])
    message = "the model raises AssertionError, but in saved/f"
    assert reasons(found).startswith(message)


def test_a_goal_about_a_helper_is_no_difference(tmp_path: Path) -> None:
    """A goal about an argument can fail for x=0, although both results are equal."""
    head = "from typing import Annotated\nfrom annotated_types import Ge\n"
    helper = "def helper(x: Annotated[int, Ge(1)]) -> int:\n    return x\n"
    text = "def f(x: Annotated[int, Ge(0)]) -> int:\n    return {}\n"
    model = head + text.format("x")
    project = write_case(tmp_path / "project", head + helper + text.format("helper(x)"), model)
    write(tmp_path / "saved", report_of(project, *F))
    save(project, 0, returns(0))
    exit_code, _, found = replay(project, "saved")
    assert (exit_code, sorted(outcomes(found))) == (1, ["equal", "no input"])


# --- 2: a field that py-fv does not know --------------------------------------------------------


@pytest.fixture(scope="module")
def with_system(tmp_path_factory: pytest.TempPathFactory) -> str:
    """The text of a genuine report about a case and a system."""
    folder = tmp_path_factory.mktemp("system") / "project"
    project = write_case(folder, CODE.format(WRONG), MODEL)
    with (project / "pyproject.toml").open("a") as file:
        file.write(
            '[tool.pyfv.systems]\ns = { spec = "s.tla", operators = { F = "reference:f" } }\n'
        )
    return json.dumps(report_of(project))


@pytest.mark.parametrize("value", ["N/A", None, {}, {"summary": "PROVED", "goals": "x"}])
@pytest.mark.parametrize(("kind", "method"), [("system", "prove"), ("case", "tlc")])
def test_a_method_of_the_wrong_kind(with_system: str, kind: str, method: str, value: Any) -> None:
    report = json.loads(with_system)
    subject = next(subject for subject in report["subjects"] if subject["kind"] == kind)
    subject["methods"]["another method"] = value
    assert proofs_in(report), "a later version can have more methods"
    subject["methods"][method] = value
    with pytest.raises(FormError, match=f"{subject['name']}: a {kind} has only the method"):
        proofs_in(report)


def fields_in(schema: Any) -> Iterator[str]:
    """Return the name of each field in a schema."""
    for part in schema.values() if isinstance(schema, dict) else schema:
        if isinstance(part, dict | list):
            yield from fields_in(part)
    if isinstance(schema, dict) and isinstance(schema.get("properties"), dict):
        yield from schema["properties"]


@pytest.mark.parametrize("name", ["failed", "review", "error", "system"])
def test_a_known_field_in_a_wrong_place(with_system: str, name: str) -> None:
    """A field is free only in a place where nobody reads it. The rest is a normal error."""
    is_system, file = name == "system", DOCS / f"reports/{name}.json"
    report = json.loads(with_system if is_system else file.read_text())
    proofs, arguments = proofs_in(report), arguments_of(report)
    values = cycle(["N/A", 1, [], {}, None, [1], {"x": 1}, True])
    results = set()
    for place in places_in(report):
        owner: Any = report
        for part in place:
            owner = owner[part]
        if not isinstance(owner, dict):
            continue
        for field in sorted({*fields_in(SCHEMA)} - owner.keys()):
            owner[field] = next(values)
            try:
                same = (proofs_in(report), arguments_of(report)) == (proofs, arguments)
                assert same, (place, field)
                results.add("free")
            except FormError:
                results.add("error")
            del owner[field]
    assert results == {"free", "error"}
