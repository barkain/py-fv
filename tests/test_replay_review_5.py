"""Each test is a finding of the fifth review of `--replay`, or another form of the mistake."""

import copy
import json
import shutil
from collections.abc import Iterator
from contextlib import suppress
from pathlib import Path
from typing import Any

import pytest
from projects import (
    BILLING,
    DEFECT,
    DOCS,
    Json,
    edit,
    failed_report,
    git,
    outcomes,
    pyfv,
    replayed,
    report_of,
    write_case,
)
from test_replay import CODE, MODEL, ONE
from test_replay_review import F, replay, returns, save
from test_replay_review_2 import PAIR, RETURNS_PAIR, goals_of, without_new_fields, write
from test_replay_review_3 import Place, changes_of, places_in, rejected
from test_replay_review_4 import WRONG, as_proved, codes, reasons

from pyfv.config import Case
from pyfv.inputs import InputError, read_inputs
from pyfv.proving import NO_GOALS, Report
from pyfv.reports import Proof, proofs_in
from pyfv.strict_json import FormError, decode, encode, parse
from pyfv.versions import versions_in

TWO_CASES = 'g = { code = "other:g", model = "second:g" }\nf = {'
CONTRADICTS = "it is proved, but it fails for an input in"


def with_other_model(tmp_path: Path) -> Path:
    """Make a project with two cases. The functions of `g` have the same parameters."""
    project = write_case(tmp_path / "project", CODE.format(WRONG), MODEL)
    edit(project / "pyproject.toml", "f = {", TWO_CASES)
    (project / "other.py").write_text(CODE.format(WRONG).replace("f(", "g("))
    (project / "second.py").write_text(MODEL.replace("f(", "g("))
    return project


# --- 2: an input that this run does not use ----------------------------------------------------


@pytest.mark.parametrize("is_old", [True, False])
def test_an_input_of_another_case_with_another_model(tmp_path: Path, is_old: bool) -> None:
    """A report from the version before `--replay` contains the exact input too."""
    project, folder = with_other_model(tmp_path), tmp_path / "saved"
    save(project, 1, ONE)
    write(folder, as_proved(report_of(project, *F)), "proof.json")
    assert replay(project, "saved")[0] == 0, "nothing contradicts the proof"
    report = report_of(project, "--only", "g")
    if is_old:
        without_new_fields(report)
    write(folder, report, "a.json")
    (tmp_path / "new").mkdir()
    for options in ([], ["--save", "new"]):
        found = report_of(project, *F, "--replay", "saved", *options)
        assert (found["exit_code"], codes(found)) == (2, ["invalid_input"])
        assert f"{CONTRADICTS} saved/a.json" in found["issues"][0]["message"]


def test_an_input_for_the_old_model(tmp_path: Path) -> None:
    """The comparison with `--base` has a proof too. It is about the same code."""
    project = write_case(tmp_path / "project", CODE.format(WRONG), MODEL)
    git(tmp_path, "init", "-q")
    git(tmp_path, "add", "project")
    git(tmp_path, "commit", "-qm", "base")
    (project / "reference.py").write_text(CODE.format("x + 0"))
    save(project, 1, ONE)
    report = report_of(project, *F, "--base", "HEAD")
    [item] = report["comparison"]["items"]
    [goal] = item["old_model"]["prove"]["goals"]
    assert goal["witness"]["arguments"][0]["value"] == "0"
    report = as_proved(report) | {"exit_code": 3, "next_action": "review"}
    write(tmp_path / "saved", report)
    exit_code, text, found = replay(project, "saved")
    assert (exit_code, codes(found)) == (2, ["invalid_input"])
    assert f"{CONTRADICTS} saved/report.json" in text


def test_an_input_in_the_folder_of_save(tmp_path: Path) -> None:
    """One goal fails. Somebody changed the other one, but the folder has an input for it."""
    model = RETURNS_PAIR.format("x", "x")
    code = RETURNS_PAIR.format("2 if x == 1 else x", WRONG)
    project = write_case(tmp_path / "project", code, model)
    (project / "pairs.py").write_text(PAIR)
    report = failed_report(project, *F)
    [first, second] = goals_of(report)
    assert (first["result_path"], second["result_path"]) == (["a"], ["b"])
    second |= {"status": "proved", "answers": {"z3": "proved", "cvc5": "proved"}}
    second |= {"witness": None, "display_values": {}}
    assert first["witness"]["arguments"][0]["value"] == "1"
    write(tmp_path, report)
    options = ("--replay", "report.json", "--save", "saved")
    assert replayed(report_of(project, *F, *options))["confirmation"] == "confirmed"
    values = {"a": {"type": "int", "value": "0"}, "b": {"type": "int", "value": "0"}}
    save(project, 0, {"returned": {"type": "record", "class": "pairs.Pair", "fields": values}})
    found = report_of(project, *F, *options)
    assert (found["exit_code"], codes(found)) == (2, ["invalid_input"])
    assert f"{CONTRADICTS} saved/f-" in found["issues"][0]["message"]


def test_arguments_that_the_function_cannot_have(tmp_path: Path) -> None:
    """The parameter of the other case has another name. So its value says nothing about `f`."""
    project = with_other_model(tmp_path)
    (project / "implementation.py").write_text(MODEL)
    for name in ("other.py", "second.py"):
        file = project / name
        file.write_text(file.read_text().replace("x", "y"))
    save(project, 1, ONE)
    write(tmp_path / "saved", report_of(project, *F), "proof.json")
    write(tmp_path / "saved", report_of(project, "--only", "g"), "other.json")
    exit_code, _, found = replay(project, "saved")
    assert (exit_code, outcomes(found)) == (0, ["equal"])


# --- 3: an older report without goals ----------------------------------------------------------

EMPTY = "from dataclasses import dataclass\n\n\n@dataclass(frozen=True)\nclass Empty:\n    pass\n"
RETURNS_EMPTY = "from empty import Empty\n\n\ndef f(x: int) -> Empty:\n    return Empty()\n"


@pytest.fixture
def empty(tmp_path: Path) -> tuple[Path, Json]:
    """The report of an older version for results without fields."""
    project = write_case(tmp_path / "project", RETURNS_EMPTY, RETURNS_EMPTY)
    (project / "empty.py").write_text(EMPTY.replace("    pass", '    """No fields."""'))
    report = failed_report(project)
    proof = report["subjects"][0]["methods"]["prove"]
    assert (proof["summary"], proof["reason"], proof["goals"]) == ("FAILED", NO_GOALS, [])
    without_new_fields(report)
    proof["reason"] = None
    return project, report


def test_an_old_report_without_goals(empty: tuple[Path, Json]) -> None:
    """The older versions wrote no reason. The report is genuine, and it proves nothing."""
    project, report = empty
    exit_code, _, found = replay(project, write(project.parent / "folder", report))
    assert (exit_code, outcomes(found)) == (1, ["no input"])
    assert replayed(found)["confirmation"] == "unavailable"
    assert f"the proof has no goals: {NO_GOALS}" in reasons(found)


@pytest.mark.parametrize(
    ("summary", "reason"),
    [("PROVED", None), ("NOT TRANSLATABLE", None), ("NOT CHECKED", None), ("FAILED", "a loop")],
)
def test_an_old_report_with_a_wrong_reason(
    empty: tuple[Path, Json], summary: str, reason: str | None
) -> None:
    _, report = empty
    report["subjects"][0]["methods"]["prove"] |= {"summary": summary, "reason": reason}
    with pytest.raises(FormError, match=f"do not give the summary {summary} with this reason"):
        proofs_in(report)


def test_a_new_report_needs_the_reason(empty: tuple[Path, Json]) -> None:
    project, _ = empty
    report = failed_report(project)
    report["subjects"][0]["methods"]["prove"]["reason"] = None
    with pytest.raises(FormError, match="do not give the summary FAILED with this reason"):
        proofs_in(report)


# --- 4: a repair that changes only the registration --------------------------------------------


@pytest.mark.parametrize("is_honest", [True, False])
def test_a_repair_that_changes_only_the_registration(tmp_path: Path, is_honest: bool) -> None:
    """A replay and a proof cannot see it. The guide lists the checks that find it."""
    project = Path(shutil.copytree(DOCS.parent / "examples", tmp_path / "project"))
    correct = (project / "shop/billing.py").read_text()
    DEFECT(project)
    git(tmp_path, "init", "-q")
    git(tmp_path, "add", "project")
    git(tmp_path, "commit", "-qm", "base")
    before = failed_report(project, *BILLING)
    options = ("--replay", "report.json", "--save", "saved")
    assert replayed(report_of(project, *BILLING, *options))["confirmation"] == "confirmed"

    if is_honest:
        (project / "shop/billing.py").write_text(correct)
    else:
        (project / "shop/other.py").write_text(correct)
        edit(project / "pyproject.toml", '"shop.billing:additional', '"shop.other:additional')
    again = report_of(project, *BILLING, "--replay", "saved")
    proof = report_of(project, "--base", "HEAD")
    assert (again["exit_code"], proof["exit_code"]) == (0, 0 if is_honest else 3)
    [old, new, proved] = [
        next(subject for subject in report["subjects"] if subject["name"] == "billing")
        for report in (before, again, proof)
    ]
    assert proved["methods"]["prove"]["summary"] == "PROVED"
    assert new["fingerprints"] == proved["fingerprints"] != old["fingerprints"]
    assert new["fingerprints"]["specification"] == old["fingerprints"]["specification"]
    assert new["references"] == proved["references"]
    assert (new["references"] == old["references"]) is is_honest


# --- 6: the case to which a file belongs -------------------------------------------------------


@pytest.fixture
def shared(tmp_path: Path) -> Path:
    """Two cases use the same model."""
    project = write_case(tmp_path / "project", CODE.format("x"), MODEL)
    other = 'g = { code = "other:f", model = "reference:f" }\nf = {'
    edit(project / "pyproject.toml", "f = {", other)
    (project / "other.py").write_text(CODE.format("x + 1"))
    return project


def test_a_changed_name_after_a_change_of_the_program(shared: Path, tmp_path: Path) -> None:
    """The hash of the program does not show the case any more, but the functions do."""
    (shared / "implementation.py").write_text(CODE.format(WRONG))
    failed_report(shared, *F)
    report_of(shared, *F, "--replay", "report.json", "--save", "saved")
    [file] = (tmp_path / "saved").iterdir()
    assert json.loads(file.read_text())["origin"]["references"]["code"] == "implementation:f"
    (shared / "implementation.py").write_text(CODE.format("2 if x == 0 else x"))
    save(shared, 1, ONE)
    assert replay(shared, "saved")[0] == 1
    edit(file, '"case": "f"', '"case": "g"')
    assert rejected(shared, "g is the wrong name for the case f")


def test_a_genuine_report_after_a_change_of_the_registration(shared: Path, tmp_path: Path) -> None:
    """`g` had the model of `f`. That is not a wrong name, but a person must look at it."""
    save(shared, 1, ONE)
    write(tmp_path / "saved", report_of(shared))
    found = replayed(replay(shared, "saved")[2])
    [unused] = found["unused_inputs"]
    expected = {"file": "saved/report.json", "case": "g", "goal": "result equals the model"}
    assert unused == expected | {"is_current": True}
    assert "check the name" not in pyfv(shared, *F, "--replay", "saved").stdout
    (shared / "second.py").write_text(MODEL)
    old = 'code = "other:f", model = '
    edit(shared / "pyproject.toml", old + '"reference:f"', old + '"second:f"')
    exit_code, _, report = replay(shared, "saved")
    assert (exit_code, outcomes(report)) == (0, ["equal"])
    assert replayed(report)["unused_inputs"] == [expected | {"is_current": False}]
    lines = pyfv(shared, *F, "--replay", "saved").stdout.splitlines()
    message = "saved/report.json: check the name g, because this case has other functions now"
    assert lines[-3:-1] == ["  Not used: 1 inputs of other cases", f"    {message}"]


@pytest.mark.parametrize("part", ["code", "model", "rules"])
@pytest.mark.parametrize("name", ["f", "g"])
def test_functions_that_do_not_belong_to_the_hashes(
    shared: Path, tmp_path: Path, name: str, part: str
) -> None:
    """Each hash depends on the names of its functions."""
    failed = CODE.format(WRONG)
    (shared / "implementation.py").write_text(failed)
    failed_report(shared, *F)
    report_of(shared, *F, "--replay", "report.json", "--save", "saved")
    [file] = (tmp_path / "saved").iterdir()
    saved = json.loads(file.read_text())
    saved["case"] = name
    saved["origin"]["references"][part] = "other:f"
    file.write_text(json.dumps(saved))
    save(shared, 1, ONE)
    message = "its functions do not belong to its hashes"
    assert rejected(shared, message)
    if part != "code":  # the hash of the model is still the same
        (shared / "implementation.py").write_text(CODE.format("x"))
        assert rejected(shared, message)


def test_two_unknown_programs_are_not_the_same() -> None:
    """py-fv cannot read each program completely. Then it does not know the hash."""
    case, other = Case("a:f", "b:f"), Case("c:f", "b:f")
    present, found = (
        Proof("f", functions, Report(()), None, "0" * 64) for functions in (case, other)
    )
    versions = versions_in(case, present, [(Path("x.json"), found)])
    assert not versions.is_program(None)
    assert versions.is_present(Path("x.json"), other, "model")
    assert not versions.is_present(Path("x.json"), other, "code")


def with_other_fields(data: Json) -> Iterator[tuple[Place, Json]]:
    """Return a copy for each object, with one more field in this object."""
    for place in places_in(data):
        changed = copy.deepcopy(data)
        part: Any = changed
        for step in place:
            part = part[step]
        if type(part) is dict:
            part["note"] = "x"
            yield place, changed


def test_each_change_of_a_saved_input(tmp_path: Path) -> None:
    """A reader accepts a file, or rejects it with a reason. It never stops with another error."""
    saved = json.loads((DOCS / "reports/input.json").read_text())
    functions = saved["origin"]["references"]
    cases, accepted = {"billing": Case(**functions)}, set[Place]()
    for place, changed in (*changes_of(saved), *with_other_fields(saved)):
        (tmp_path / "input.json").write_text(json.dumps(changed))
        with suppress(InputError):
            assert len(read_inputs(tmp_path, "billing", cases).inputs) == 1, place
            accepted.add(place)
    origin = ("origin",)
    assert {origin, (*origin, "references"), (*origin, "references", "code")} <= accepted
    assert {(), ("case",), ("schema_version",)}.isdisjoint(accepted)


def test_a_proof_with_other_functions(shared: Path, tmp_path: Path) -> None:
    """The report has no failed goal. But one of its parts must be wrong."""
    save(shared, 1, ONE)
    report = report_of(shared, *F)
    assert report["exit_code"] == 0
    write(tmp_path / "saved", report)
    assert replay(shared, "saved")[0] == 0
    report["subjects"][0]["references"]["code"] = "other:f"
    write(tmp_path / "saved", report)
    assert rejected(shared, "its functions do not belong to its hashes")


# --- 7: a file that is not JSON ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "reason"),
    [
        (b"NaN", "NaN is not a value of JSON"),
        (b"Infinity", "Infinity is not a value of JSON"),
        (b"[-Infinity]", "-Infinity is not a value of JSON"),
        (b'"\xed\xa0\x80"', "can't decode byte 0xed"),
        (b'"\xff"', "can't decode byte 0xff"),
    ],
)
def test_a_value_that_is_not_json(tmp_path: Path, value: bytes, reason: str) -> None:
    """The schema permits each other field in `origin`, but the file must still be JSON."""
    project = write_case(tmp_path / "project", CODE.format("x"), MODEL)
    save(project, 1, ONE)
    [file] = (tmp_path / "saved").iterdir()
    text = file.read_bytes()
    for part, exit_code in ((b'{"a": 1}', 0), (value, 2)):
        file.write_bytes(text.replace(b'"origin": {', b'"origin": {"note": ' + part + b","))
        assert replay(project, "saved")[0] == exit_code
    with pytest.raises(InputError, match="not a correct JSON file: .*" + reason):
        read_inputs(tmp_path / "saved", "f", {})


def test_the_processes_of_py_fv_can_send_each_text() -> None:
    """The name of a file can have a part of a character. This is not a file from outside."""
    text = {"a": "\udcff\ud800"}
    assert decode(encode(text)) == text
    with pytest.raises(ValueError, match="surrogates not allowed"):
        json.dumps(text, ensure_ascii=False).encode()
    with pytest.raises(ValueError, match="NaN is not a value of JSON"):
        parse("NaN")


# --- 8: a goal of another program --------------------------------------------------------------


def test_the_goals_stay_with_their_program(tmp_path: Path) -> None:
    """The present program fails for another goal than the report."""
    model = RETURNS_PAIR.format("x", "x")
    project = write_case(tmp_path / "project", RETURNS_PAIR.format("x + 1", "x"), model)
    (project / "pairs.py").write_text(PAIR)
    old = failed_report(project, *F)["subjects"][0]["fingerprints"]["program"]
    (project / "implementation.py").write_text(RETURNS_PAIR.format("x", "x + 1"))
    report = report_of(project, *F, "--replay", "report.json", "--save", "saved")
    found = replayed(report)
    assert (outcomes(report), found["confirmation"]) == (["different"], "unavailable")
    [file] = (tmp_path / "saved").iterdir()
    origin: dict[str, Any] = json.loads(file.read_text())["origin"]
    goals = {"program": old, "goals": ["result.a equals the model"]}
    assert origin["reports"] == [{"sha256": found["reports"][0]["sha256"]} | goals]
    assert origin["program"] == report["subjects"][0]["fingerprints"]["program"] != old
    assert origin.keys() == {"references", "program", "code", "python", "reports"}


def test_two_reports_with_the_same_input(tmp_path: Path) -> None:
    project = write_case(tmp_path / "project", CODE.format("5 if x == 0 else x"), MODEL)
    first = failed_report(project, *F)
    (project / "implementation.py").write_text(CODE.format(WRONG))
    second = failed_report(project, *F)
    for name, report in (("a.json", first), ("b.json", second)):
        write(tmp_path / "folder", report, name)
    report_of(project, *F, "--replay", "folder", "--save", "saved")
    [file] = (tmp_path / "saved").iterdir()
    saved = json.loads(file.read_text())
    programs = [report["subjects"][0]["fingerprints"]["program"] for report in (first, second)]
    assert [each["program"] for each in saved["origin"]["reports"]] == programs
    assert (saved["origin"]["program"], saved["expected"]) == (programs[1], returns(0))
