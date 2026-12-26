"""Each test is a finding of the seventh review of `--replay`, or another form of the mistake.

A hash says what a file is about, and never the name of the case.
"""

import copy
import json
from collections.abc import Iterator
from itertools import cycle
from pathlib import Path
from typing import Any

import pytest
from projects import DOCS, SCHEMA, Json, edit, outcomes, replayed, report_of, write_case
from test_replay import CODE, MODEL, ONE
from test_replay_review import F, replay, returns, save
from test_replay_review_2 import GOALS, goals_of, write
from test_replay_review_3 import places_in, project_with_all_verdicts, rejected
from test_replay_review_4 import WRONG, as_proved, codes, reasons
from test_replay_review_5 import CONTRADICTS

from pyfv.reports import arguments_of, proofs_in
from pyfv.strict_json import FormError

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
    saved_for(project, "g", returns(7), "saved")
    assert rejected(project, "saved/f.json and saved/g.json expect different results")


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
    exit_code, _, found = replay(project, "saved")
    assert (exit_code, outcomes(found)) == (1, ["contradiction"])
    assert "this program had a difference in saved/g.json" in reasons(found)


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
