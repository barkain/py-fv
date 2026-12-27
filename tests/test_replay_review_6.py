"""Tests for the mistakes that an independent check of the replay found before the next review."""

from pathlib import Path
from typing import Any

import pytest
from projects import Json, edit, failed_report, outcomes, pyfv, replayed, report_of, write_case
from test_replay import CODE, MODEL, ONE
from test_replay_review import F, replay, returns, save
from test_replay_review_2 import RETURNS_PAIR, goals_of, write
from test_replay_review_3 import rejected, with_pairs
from test_replay_review_4 import as_proved, codes, reasons
from test_replay_review_5 import CONTRADICTS

from pyfv.witness import Argument

SAME_NAME = "it is not certain that both functions use the same pairs.Pair"


# --- An exact value has a type -----------------------------------------------------------------


def test_true_is_not_one() -> None:
    values = [Argument("x", "keyword_only", value) for value in (True, 1, False, 0)]
    assert len({*values}) == 4
    assert Argument("x", "keyword_only", 1) == values[1] != "x"


def with_three_cases(tmp_path: Path) -> tuple[Path, list[Json]]:
    """Return the reports of `g(x: bool)` and `h(x: int, /)`. Both have an input that is 1."""
    project = write_case(tmp_path / "project", CODE.format("2 if x == 1 else x"), MODEL)
    cases = [f'{name} = {{ code = "code_{name}:f", model = "model_{name}:f" }}' for name in "gh"]
    edit(project / "pyproject.toml", "f = {", "\n".join([*cases, "f = {"]))
    header = {
        "g": "def f(x: bool) -> int:\n    return ",
        "h": "def f(x: int, /) -> int:\n    return ",
    }
    for name, text in header.items():
        (project / f"model_{name}.py").write_text(text + "0\n")
        (project / f"code_{name}.py").write_text(text + "3 if x else 0\n")
    (project / "code_h.py").write_text(header["h"] + "3 if x == 1 else 0\n")
    save(project, 7, returns(7))
    write(tmp_path / "saved", as_proved(report_of(project, *F)), "proof.json")
    return project, [report_of(project, "--only", name) for name in "gh"]


def test_an_input_with_an_equal_value_of_another_type(tmp_path: Path) -> None:
    """`True == 1`, so one of them could replace the other one in each order."""
    project, [of_g, of_h] = with_three_cases(tmp_path)
    values = [goals_of(report)[0]["witness"]["arguments"][0]["value"] for report in (of_g, of_h)]
    assert values == [True, "1"]
    write(tmp_path / "saved", of_g, "a.json")
    assert replay(project, "saved")[0] == 0, "f cannot have a bool"
    for name in ("b.json", "0.json"):
        write(tmp_path / "saved", of_h, name)
        assert rejected(project, f"{CONTRADICTS} saved/{name}")
        (tmp_path / "saved" / name).unlink()
    write(tmp_path / "keep", of_h, "h.json")
    found = report_of(project, *F, "--replay", "saved", "--save", "keep")
    assert (found["exit_code"], codes(found)) == (2, ["invalid_input"])


def test_two_arguments_with_the_same_name(tmp_path: Path) -> None:
    """The second one could hide the first one."""
    project, [_, of_h] = with_three_cases(tmp_path)
    [goal] = [goal for goal in goals_of(of_h) if goal["witness"]]
    [argument] = goal["witness"]["arguments"]
    goal["witness"]["arguments"].append(argument | {"value": "7"})
    goal["display_values"] = {}
    write(tmp_path / "saved", of_h, "h.json")
    assert rejected(project, "two arguments have the same name")


# --- The folder of `--save` --------------------------------------------------------------------


@pytest.fixture
def kept(tmp_path: Path) -> tuple[Path, Json, Path]:
    """The input x=7 gives equal results, and the folder has the regression x=1 of `f`."""
    project = write_case(tmp_path / "project", CODE.format("5 if x == 1 else x"), MODEL)
    edit(project / "pyproject.toml", "f = {", 'g = { code = "other:f", model = "second:f" }\nf = {')
    (project / "other.py").write_text(MODEL)
    (project / "second.py").write_text(MODEL)
    report = failed_report(project, *F)
    save(project, 7, returns(7))
    save(project, 1, ONE, "keep")
    [file] = (tmp_path / "keep").iterdir()
    return project, report, file


KEEP = (*F, "--replay", "saved", "--save", "keep")


def test_an_input_in_the_folder_of_save_that_does_not_run(kept: tuple[Path, Json, Path]) -> None:
    project, report, file = kept
    write(file.parent, report)
    found = report_of(project, *KEEP)
    assert (found["exit_code"], outcomes(found)) == (0, ["equal"])
    known: dict[str, Any] = {"case": "f", "is_current": True}
    assert replayed(found)["unused_inputs"] == [
        known | {"file": f"keep/{file.name}", "goal": None},
        known | {"file": "keep/report.json", "goal": "result equals the model"},
    ]
    text = pyfv(project, *KEEP).stdout
    assert "Not used: 2 inputs of f in the folder of --save\n" in text
    assert "of other cases" not in text


def test_one_folder_for_both_options(kept: tuple[Path, Json, Path]) -> None:
    """Each input runs, so nothing is left."""
    project, report, file = kept
    write(project.parent, report)
    found = report_of(project, *F, "--replay", "keep", "--save", "project/../keep")
    assert (outcomes(found), replayed(found)["unused_inputs"]) == (["different"], [])
    found = report_of(project, *F, "--replay", "report.json", "--save", "keep")
    assert replayed(found)["inputs"][0]["saved_as"] == f"keep/{file.name}"
    assert replayed(found)["unused_inputs"] == [], "the present run compared this file"


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        ('"case": "f"', '"case": "g"', "g is the wrong name for the case f"),
        ('"reference:f"', '"second:f"', "its functions do not belong to its hashes"),
    ],
)
def test_a_wrong_file_in_the_folder_of_save(
    kept: tuple[Path, Json, Path], old: str, new: str, message: str
) -> None:
    project, _, file = kept
    edit(file, old, new)
    found = report_of(project, *KEEP)
    assert (found["exit_code"], codes(found)) == (2, ["invalid_input"])
    assert found["issues"][0]["message"] == f"keep/{file.name}: {message}"


def test_two_results_for_the_same_input(kept: tuple[Path, Json, Path]) -> None:
    project, _, _ = kept
    save(project, 7, returns(7), "keep")
    assert report_of(project, *KEEP)["exit_code"] == 0
    [file] = [f for f in (project.parent / "keep").iterdir() if '"value": "7"' in f.read_text()]
    edit(
        file,
        '''"expected": {
    "returned": {
      "type": "int",
      "value": "7"''',
        '''"expected": {
    "returned": {
      "type": "int",
      "value": "8"''',
    )
    found = report_of(project, *KEEP)
    assert (found["exit_code"], codes(found)) == (2, ["invalid_input"])
    message = f"saved/{file.name} and keep/{file.name} have different results for one input"
    assert found["issues"][0]["message"] == message


def test_a_false_proof_in_the_folder_of_save(kept: tuple[Path, Json, Path]) -> None:
    project, report, file = kept
    file.unlink()
    write(file.parent, as_proved(report), "proof.json")
    found = report_of(project, *F, "--replay", "report.json", "--save", "keep")
    assert (found["exit_code"], codes(found)) == (2, ["invalid_input"])
    assert f"{CONTRADICTS} report.json" in found["issues"][0]["message"]


# --- One module changes another one ------------------------------------------------------------

RELOADS = "import importlib\nimport pairs\nimportlib.reload(pairs)\n"


def test_the_module_of_the_model_loads_the_class_again(tmp_path: Path) -> None:
    """Each function alone has a correct class. But in one program they are two classes."""
    project = with_pairs(tmp_path)
    same = RETURNS_PAIR.format("x", "x")
    (project / "implementation.py").write_text(same)
    assert replay(project, "saved")[0] == 0
    (project / "reference.py").write_text(RELOADS + same)
    one = {"type": "int", "value": "1"}
    values = {"type": "record", "class": "pairs.Pair", "fields": {"a": one, "b": one}}
    save(project, 1, {"returned": values}, "again")
    [subject] = report_of(project, *F)["subjects"]
    assert "Python uses another implementation.Pair" in subject["methods"]["prove"]["reason"]
    exit_code, _, report = replay(project, "again")
    assert (exit_code, outcomes(report)) == (2, ["failed"])
    assert SAME_NAME in reasons(report)


def test_the_module_of_the_model_changes_a_value(tmp_path: Path) -> None:
    """Without the module of the model, the code returns another value."""
    code = "import rates\n\n\ndef f(x: int) -> int:\n    return x * rates.rate()\n"
    project = write_case(
        tmp_path / "project", code, "import rates\nrates.rate = lambda: 1\n" + MODEL
    )
    (project / "rates.py").write_text("def rate() -> int:\n    return 2\n")
    save(project, 1, ONE)
    exit_code, _, report = replay(project, "saved")
    assert (exit_code, outcomes(report)) == (1, ["unstable"])
    assert "the code returns 2, and then it returns 1" in reasons(report)


def test_a_module_that_tests_itself(tmp_path: Path) -> None:
    """The import of the other module can call its own function."""
    project = write_case(tmp_path / "project", MODEL + "\n\nassert f(1) == 1\n", MODEL)
    (project / "reference.py").write_text(MODEL + "\n\nassert f(1) == 1\n")
    save(project, 1, ONE)
    exit_code, _, report = replay(project, "saved")
    assert (exit_code, outcomes(report)) == (0, ["equal"])


# --- A record without its fields ---------------------------------------------------------------


def test_a_record_without_its_fields(tmp_path: Path) -> None:
    project = with_pairs(tmp_path)
    code = "from pairs import Pair\n\n\ndef f(x: int) -> Pair:\n    return object.__new__(Pair)\n"
    (project / "implementation.py").write_text(code)
    exit_code, text, report = replay(project, "saved")
    assert (exit_code, outcomes(report)) == (2, ["failed"])
    assert "the code: a field of pairs.Pair has no value" in reasons(report)
    assert "Traceback" not in text
