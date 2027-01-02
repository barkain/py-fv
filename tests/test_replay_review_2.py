"""Each test is a finding of the second review of `--replay`, or another form of the mistake."""

import json
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from projects import (
    BILLING,
    CASE,
    DOCS,
    Json,
    edit,
    failed_report,
    outcomes,
    read,
    replayed,
    report_of,
    validate,
    write_case,
)
from test_replay import CODE, HASH, MODEL, ONE
from test_replay_review import HEAD, F, replay, returns, save

from pyfv.evaluation import EvaluationError
from pyfv.inputs import InputError, check_reports
from pyfv.proving import NO_GOALS, Translation
from pyfv.solve import Problem
from pyfv.witness import Parameter
from pyfv.worker import Identity

type Change = Callable[[Json], None]


def write(folder: Path, content: Json, name: str = "report.json") -> str:
    folder.mkdir(exist_ok=True)
    (folder / name).write_text(json.dumps(content))
    return f"{folder.name}/{name}"


def goals_of(report: Json) -> list[Json]:
    goals: list[Json] = report["subjects"][0]["methods"]["prove"]["goals"]
    return goals


# --- A witness that does not break its goal ----------------------------------------------------


PAIR = "from dataclasses import dataclass\n\n\n@dataclass(frozen=True)\nclass Pair:\n"
PAIR += "    a: int\n    b: int\n"
RETURNS_PAIR = "from pairs import Pair\n\n\ndef f(x: int) -> Pair:\n    return Pair({}, {})\n"


@pytest.fixture
def pair(tmp_path: Path) -> tuple[Path, Json]:
    """Both fields are different. The goal of the second one assumes that the first one is equal."""
    code = RETURNS_PAIR.format("1 if x == 0 else x", "x + 1")
    project = write_case(tmp_path / "project", code, RETURNS_PAIR.format("x", "x"))
    (project / "pairs.py").write_text(PAIR)
    return project, failed_report(project)


def test_an_input_that_does_not_break_its_goal(pair: tuple[Path, Json], tmp_path: Path) -> None:
    project, report = pair
    first, second = goals_of(report)
    assert replayed(replay(project, "report.json")[2])["confirmation"] == "confirmed"
    assert first["witness"]["arguments"][0]["value"] == "0"
    assert second["witness"]["arguments"][0]["value"] != "0"
    second["witness"]["arguments"][0]["value"] = "0"
    second["display_values"] = {"x": "0"}
    exit_code, message, found = replay(project, write(tmp_path / "changed", report))
    assert (exit_code, found["issues"][0]["code"]) == (2, "invalid_input")
    assert "result.b equals the model: the goal does not fail for its input" in message


def test_a_proved_goal_that_an_input_breaks(tmp_path: Path) -> None:
    """A person changes the status, both answers and the witness of a goal."""
    helper = "def helper(x: Annotated[int, Ge(1)]) -> int:\n    return x\n"
    text = "def f(x: Annotated[int, Ge(0)]) -> int:\n    return {}\n"
    code = HEAD + helper + text.format("helper(x) + 1 if x == 0 else x")
    project = write_case(tmp_path / "project", code, HEAD + text.format("x"))
    report = failed_report(project)
    assert replayed(replay(project, "report.json")[2])["confirmation"] == "unavailable"
    answers = {"z3": "proved", "cvc5": "proved"}
    goals_of(report)[0] |= {
        "status": "proved",
        "answers": answers,
        "witness": None,
        "display_values": {},
    }
    exit_code, message, _ = replay(project, write(tmp_path / "changed", report))
    assert exit_code == 2
    assert "helper(x) type" in message


# --- A report that py-fv never writes ----------------------------------------------------------


def goal(**parts: Any) -> Change:
    return lambda report: goals_of(report)[-1].update(parts)


def witness(**parts: Any) -> Change:
    return lambda report: goals_of(report)[-1]["witness"].update(parts)


def proof(**parts: Any) -> Change:
    return lambda report: report["subjects"][0]["methods"]["prove"].update(parts)


def subject(**parts: Any) -> Change:
    return lambda report: report["subjects"][0].update(parts)


def top(**parts: Any) -> Change:
    return lambda report: report.update(parts)


def without(*path: str) -> Change:
    def change(report: Json) -> None:
        places = {
            "report": report,
            "proof": report["subjects"][0]["methods"]["prove"],
            "goal": goals_of(report)[-1],
            "witness": goals_of(report)[-1]["witness"],
        }
        del places[path[0]][path[1]]

    return change


def verdict(summary: str, reason: str, exit_code: int = 1) -> Change:
    """A correct report without goals has this form, but only with a reason."""

    def change(report: Json) -> None:
        proof(summary=summary, reason=reason, goals=[], goal_count=0)(report)
        report["exit_code"] = exit_code

    return change


def several(*changes: Change) -> Change:
    def change(report: Json) -> None:
        for one in changes:
            one(report)

    return change


CASE_G = {"code": "a:g", "model": "b:g", "rules": None}
SYSTEM_G: Json = {"spec": "a.tla", "operators": {}}


def and_another(kind: str, summary: str) -> Change:
    """Add a case or a system without a result."""
    is_case = kind == "case"
    method = "prove" if is_case else "tlc"
    found: Json = {
        "project": "project",
        "kind": kind,
        "name": "g",
        "references": CASE_G if is_case else SYSTEM_G,
        "required": [method],
        "methods": {method: {"summary": summary}},
    }
    if is_case:
        found["fingerprints"] = {"specification": None, "program": None}
    return lambda report: report["subjects"].append(found)


def without_new_fields(report: Json) -> None:
    """Make a report as from the version before `--replay`."""
    del report["subjects"][0]["fingerprints"]
    for name in ("replay", "save"):
        del report["run"]["options"][name]
    for each in goals_of(report):
        del each["result_path"]


def option(**parts: Any) -> Change:
    return lambda report: report["run"]["options"].update(parts)


def as_system(summary: str, **result: Any) -> Change:
    """Put a system in place of the case."""

    def change(report: Json) -> None:
        and_another("system", summary)(report)
        report["subjects"] = report["subjects"][1:]
        report["subjects"][0]["methods"]["tlc"].update(result)

    return change


ARGUMENT = {"name": "x", "kind": "positional_or_keyword", "type": "int", "value": "0"}
PROVED = goal(
    status="proved", answers={"z3": "proved", "cvc5": "proved"}, witness=None, display_values={}
)
NO_INPUT: Json = {"status": "unavailable", "reason": "x", "arguments": []}
DONE = top(next_action="run_full")
ALL_PROVED = several(PROVED, proof(summary="PROVED"), top(exit_code=0), DONE)
OTHER_CASE = and_another("case", "NOT RUN")
ISSUE: Json = {"code": "program_error", "message": "x", "subjects": []}
STOPPED = top(complete=False, issues=[ISSUE], exit_code=2, next_action="hold")
UNKNOWN = {"z3": "no answer", "cvc5": "refuted"}
NO_VALUES = witness(**NO_INPUT)
ITEM: Json = {"kind": "case", "name": "f", "summary": "MODEL CHANGED", "needs_approval": True}
ITEM |= {"details": ["reference.py"], "omitted_details": 0, "lost": [], "old_model": None}
COMPARED: Json = {"status": "changed", "commit": "0" * 40, "needs_approval": True, "items": [ITEM]}
REPLAY = {"prove": {"summary": "NOT RUN"}, "replay": {"summary": "SAME RESULTS"}}
DETAILS: Json = {"details": [], "omitted_details": 0}
CHECKED = several(
    as_system("CHECKED", outcome="CHECKED", states=1, checks_deadlock=True, **DETAILS),
    option(tla=True),
)
FINGERPRINTS = {"specification": HASH, "program": None}

INVALID: dict[str, Change] = {
    "only cvc5 refuted it": goal(answers=UNKNOWN, display_values={}),
    "values without z3": several(goal(answers=UNKNOWN, display_values={"x": "0"}), NO_VALUES),
    "an open goal": goal(answers={"z3": "no answer", "cvc5": "no answer"}, status="open"),
    "a proved goal with a witness": several(PROVED, goal(witness=NO_INPUT)),
    "only one solver": goal(answers={"z3": "refuted"}),
    "three solvers": goal(answers={"z3": "refuted", "cvc5": "refuted", "x": "proved"}),
    "summary PROVED": proof(summary="PROVED"),
    "all goals proved": PROVED,
    "summary NOT TRANSLATABLE": proof(summary="NOT TRANSLATABLE", reason="x"),
    "summary NOT CHECKED": proof(summary="NOT CHECKED", reason="x"),
    "summary NOT RUN": several(proof(summary="NOT RUN"), STOPPED),
    "another status": goal(status="proved"),
    "an unknown summary": proof(summary="failed"),
    "an unknown summary with a reason": verdict("failed", "x"),
    "a reason for a failure": proof(reason="x"),
    "no goals, and a summary": proof(goals=[], goal_count=0),
    "another number of goals": proof(goal_count=2),
    "no goals": without("proof", "goals"),
    "no summary": without("proof", "summary"),
    "no goal_count": without("proof", "goal_count"),
    "no not_compared": without("proof", "not_compared"),
    "not_compared with a number": proof(not_compared=[1]),
    "an unknown witness": witness(status="certain", reason="x", arguments=[]),
    "an unavailable witness": witness(status="unavailable", reason="x"),
    "a reason for a candidate": witness(reason="x"),
    "a witness without a reason": witness(status="unavailable", arguments=[]),
    "an argument without a type": witness(arguments=[{"name": "x", "value": "0"}]),
    "an argument with a new field": witness(arguments=[ARGUMENT | {"limit": 1}]),
    "an argument with a wrong name": witness(arguments=[ARGUMENT | {"name": 1}]),
    "an argument of another type": witness(arguments=[ARGUMENT | {"type": "float"}]),
    "an argument as a number": witness(arguments=[ARGUMENT | {"value": 0}]),
    "a number as a bool": witness(arguments=[ARGUMENT | {"type": "bool", "value": 0}]),
    "an intermediate witness": witness(status="intermediate", reason="x", arguments=[]),
    "a loop with an input": goal(is_inside_loop=True),
    "no reason": without("witness", "reason"),
    "no witness": without("goal", "witness"),
    "a refuted goal without a witness": goal(witness=None),
    "no result_path": without("goal", "result_path"),
    "a path without a result": goal(is_result=False),
    "a result without a path": goal(result_path=None),
    "a path with a number": goal(result_path=[1]),
    "no is_result": without("goal", "is_result"),
    "no display_values": without("goal", "display_values"),
    "a value as a number": goal(display_values={"x": 1}),
    "a hash as a number": subject(fingerprints={"specification": 1, "program": HASH}),
    "a hash with more": subject(fingerprints={"specification": HASH, "program": HASH + "0"}),
    "no hash of the program": subject(fingerprints=FINGERPRINTS),
    "no hash of the model": subject(fingerprints={"specification": None, "program": HASH}),
    "a hash without a translation": verdict("NOT TRANSLATABLE", "x"),
    "no exit code": without("report", "exit_code"),
    "exit code 0": top(exit_code=0),
    "exit code 2": top(exit_code=2, next_action="hold"),
    "exit code 3": top(exit_code=3, next_action="review"),
    "a text as exit code": top(exit_code="1"),
    "exit code 1 with an issue": top(issues=[ISSUE]),
    "another action": top(next_action="none"),
    "an unknown scope": top(scope="all"),
    "not complete": top(complete=False),
    "complete without a result": several(ALL_PROVED, OTHER_CASE),
    "only a skipped system": several(as_system("SKIPPED"), top(scope="partial", exit_code=0), DONE),
    "a failed system": CHECKED,
    "a comparison without a base": several(
        PROVED, proof(summary="PROVED"), top(comparison=COMPARED, exit_code=3, next_action="review")
    ),
    "a base without a comparison": option(base="main"),
    "an option of a replay": option(replay="x"),
    "a replay without its option": several(
        subject(methods=REPLAY), top(scope="replay", exit_code=0, next_action="run_full")
    ),
    "a replay with goals": several(
        lambda report: report["subjects"][0]["methods"].update(replay=REPLAY["replay"]),
        option(replay="x"),
        top(scope="replay", exit_code=0, next_action="run_full"),
    ),
    "a replay of a system": several(
        subject(
            kind="system",
            required=["tlc"],
            methods={"tlc": {"summary": "NOT RUN"}, "replay": REPLAY["replay"]},
        ),
        option(replay="x"),
        top(scope="replay", exit_code=0, next_action="run_full"),
    ),
    "a field of a saved input": top(case="f"),
    "a proof and a replay": lambda report: report["subjects"][0]["methods"].update(replay={}),
    "an unknown kind": subject(kind="Case"),
    "another method": subject(required=["replay"]),
    "no references": subject(references={}),
    "two times": lambda report: report["subjects"].append(report["subjects"][0]),
}
VALID: dict[str, tuple[int, Change]] = {  # the number of inputs
    "no change": (1, several()),
    "only cvc5 refuted it": (
        1,
        several(goal(answers=UNKNOWN, display_values={}), NO_VALUES),
    ),
    "a loop": (1, several(goal(is_inside_loop=True), NO_VALUES)),
    "not translatable": (
        1,
        several(verdict("NOT TRANSLATABLE", "x"), subject(fingerprints=FINGERPRINTS)),
    ),
    "a conflict": (1, goal(answers={"z3": "refuted", "cvc5": "proved"}, status="conflict")),
    "an older version": (1, without_new_fields),
    "an issue": (1, top(issues=[ISSUE], exit_code=2, next_action="hold")),
    "another case without a result": (1, several(STOPPED, OTHER_CASE)),
    "a proved case": (0, ALL_PROVED),
    "a skipped system": (
        0,
        several(ALL_PROVED, and_another("system", "SKIPPED"), top(scope="partial")),
    ),
    "a changed model": (
        0,
        several(
            PROVED,
            proof(summary="PROVED"),
            option(base="main"),
            top(comparison=COMPARED, exit_code=3, next_action="review"),
        ),
    ),
    "an accepted model": (
        0,
        several(
            PROVED,
            proof(summary="PROVED"),
            option(base="main", accept_model_changes=True),
            top(comparison=COMPARED, exit_code=0, next_action="review"),
        ),
    ),
    "no goals": (1, verdict("FAILED", NO_GOALS)),
    "only a system": (0, several(CHECKED, option(only="g"), top(exit_code=0), DONE)),
}


@pytest.fixture(scope="module")
def incorrect(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, str]:
    """A project with a failed goal, and its report."""
    folder = tmp_path_factory.mktemp("incorrect")
    project = write_case(folder / "project", CODE.format("x + 1"), MODEL)
    return project, json.dumps(failed_report(project))


@pytest.mark.parametrize("change", INVALID.values(), ids=INVALID.keys())
def test_a_report_that_py_fv_never_writes(
    incorrect: tuple[Path, str], tmp_path: Path, change: Change
) -> None:
    report = json.loads(incorrect[1])
    change(report)
    path = write(tmp_path / "folder", report)
    with pytest.raises(InputError, match="report.json"):
        read(tmp_path / path, "f", "g")


@pytest.mark.parametrize(("inputs", "change"), VALID.values(), ids=VALID.keys())
def test_a_report_that_py_fv_can_write(
    incorrect: tuple[Path, str], tmp_path: Path, inputs: int, change: Change
) -> None:
    report = json.loads(incorrect[1])
    change(report)
    path = write(tmp_path / "folder", report)
    validate(report)
    assert len(read(tmp_path / path, "f", "g").inputs) == inputs


GOALS, FUNCTIONS = "its goals are not the goals of this program", "its functions do not belong"
NAMES = {"code": "implementation:f", "model": "reference:f", "rules": None}
CONTRADICTIONS: dict[str, tuple[str, Change]] = {
    "another not_compared": (GOALS, proof(not_compared=["reference.core"])),
    "another code": (FUNCTIONS, subject(references=NAMES | {"code": "a:f"})),
    "a rule": (FUNCTIONS, subject(references=NAMES | {"rules": "a:f"})),
    "another goal": (GOALS, goal(name="model rules", is_result=False, result_path=None)),
    "another field": (GOALS, goal(name="result.a equals the model", result_path=["a"])),
    "another name": ("the name of the goal and result_path", goal(name="result")),
    "another path": ("the name of the goal and result_path", goal(result_path=["a"])),
    "a goal inside a loop": (GOALS, several(goal(is_inside_loop=True), NO_VALUES)),
    "a candidate without arguments": ("expected 1 arguments", witness(arguments=[])),
    "another parameter": ("x: another name", witness(arguments=[ARGUMENT | {"name": "y"}])),
    "another kind": ("x: another kind", witness(arguments=[ARGUMENT | {"kind": "keyword_only"}])),
    "another type": (
        "x has another type than int",
        witness(arguments=[ARGUMENT | {"type": "bool", "value": True}]),
    ),
}


@pytest.mark.parametrize(("reason", "change"), CONTRADICTIONS.values(), ids=CONTRADICTIONS.keys())
def test_a_report_that_contradicts_the_program(
    incorrect: tuple[Path, str], tmp_path: Path, reason: str, change: Change
) -> None:
    project, text = incorrect
    report = json.loads(text)
    change(report)
    path = tmp_path / "changed.json"
    path.write_text(json.dumps(report))
    exit_code, message, found = replay(project, str(path))
    assert (exit_code, [issue["code"] for issue in found["issues"]]) == (2, ["invalid_input"])
    assert "changed.json: " in message
    assert reason in message


def test_an_old_report_for_code_without_a_translation(tmp_path: Path) -> None:
    """Both have no hash of the program. That does not make them equal."""
    project = write_case(tmp_path / "project", CODE.format("x + 1"), MODEL)
    report = failed_report(project)
    without_new_fields(report)
    code = "def f(x: int) -> int:\n    print(x)\n    return x\n"
    (project / "implementation.py").write_text(code)
    exit_code, _, found = replay(project, write(tmp_path / "old", report))
    assert (exit_code, outcomes(found)) == (1, ["no input"])


def test_an_error_of_z3_confirms_nothing(incorrect: tuple[Path, str], tmp_path: Path) -> None:
    path = tmp_path / write(tmp_path / "folder", json.loads(incorrect[1]))
    found = read(path)
    [report] = found.reports
    [check] = report.proof.report.checks
    problem = Problem(check.name, "", "(wrong", is_result=True)
    parameters = (Parameter("x", "x", "positional_or_keyword", "int"),)
    translation = Translation((problem,), parameters=parameters)
    identity = Identity(report.proof.specification, report.proof.program)
    with pytest.raises(EvaluationError, match="s-expression"):
        check_reports(found, "f", {"f": CASE}, identity, translation)


def test_a_conflict_of_the_solvers(incorrect: tuple[Path, str], tmp_path: Path) -> None:
    """One solver is wrong. An input in Python can show which one."""
    project, text = incorrect
    report = json.loads(text)
    goal(answers={"z3": "refuted", "cvc5": "proved"}, status="conflict")(report)
    path = tmp_path / "conflict.json"
    path.write_text(json.dumps(report))
    assert replayed(replay(project, str(path))[2])["confirmation"] == "confirmed"


def test_a_new_field_in_a_report(incorrect: tuple[Path, str], tmp_path: Path) -> None:
    """The next version of py-fv, or the runner, can add a field."""
    project, text = incorrect
    report = json.loads(text)
    for change in (top, subject, proof, goal, witness):
        change(new=1)(report)
    report["run"]["head"] = "0" * 40
    path = tmp_path / "new.json"
    path.write_text(json.dumps(report))
    assert replayed(replay(project, str(path))[2])["confirmation"] == "confirmed"


# --- A file that disappears from a folder ------------------------------------------------------


@pytest.mark.parametrize("change", ["no goals", "a mixed form", "another case"])
def test_a_broken_file_next_to_a_correct_one(tmp_path: Path, change: str) -> None:
    project = write_case(tmp_path / "project", CODE.format("x + 1"), MODEL)
    report = failed_report(project)
    (project / "implementation.py").write_text(CODE.format("x"))
    save(project, 1, ONE)
    if change == "no goals":
        del report["subjects"][0]["methods"]["prove"]["goals"]
    elif change == "another case":
        report["subjects"][0]["name"] = "g"
        report["subjects"][0]["methods"]["prove"]["summary"] = "PROVED"
    else:
        [file] = (tmp_path / "saved").iterdir()
        report = json.loads(file.read_text()) | {"specification": HASH, "subjects": []}
    write(tmp_path / "saved", report)
    exit_code, message, found = replay(project, "saved")
    assert (exit_code, found["issues"][0]["code"]) == (2, "invalid_input")
    assert "saved/report.json" in message


@pytest.mark.parametrize("name", [".json", ".JSON", "a.b.Json"])
def test_each_name_that_ends_with_json(tmp_path: Path, name: str) -> None:
    project = write_case(tmp_path / "project", CODE.format("x"), MODEL)
    save(project, 1, ONE)
    [file] = (tmp_path / "saved").iterdir()
    write(tmp_path / "saved", json.loads(file.read_text()) | {"specification": HASH}, name)
    exit_code, _, report = replay(project, "saved")
    assert (exit_code, sorted(outcomes(report))) == (2, ["equal", "stale"])


def test_failed_goals_of_another_case(tmp_path: Path) -> None:
    """A run for one case does not use them. But the result must say it."""
    project = write_case(tmp_path / "project", CODE.format("x"), MODEL)
    save(project, 1, ONE)
    other = 'g = { code = "other:f", model = "reference:f" }'
    edit(project / "pyproject.toml", "f = {", f"{other}\nf = {{")
    (project / "other.py").write_text(CODE.format("x + 1"))
    write(tmp_path / "saved", failed_report(project))
    exit_code, _, report = replay(project, "saved")
    assert (exit_code, len(replayed(report)["unused_inputs"])) == (0, 1)


# --- The first process stops after its answer --------------------------------------------------


STOPS = """import os
import sys


class Output:
    def write(self, text: str) -> int:
        return len(text)

    def flush(self) -> None:
        os._exit(7)


sys.stdout = Output()


def rules(result: int, x: int) -> bool:
    return True
"""


@pytest.mark.parametrize("returned", ["x", "x + 1"])
@pytest.mark.parametrize("is_replay", [False, True])
def test_a_first_process_that_fails_after_its_answer(
    tmp_path: Path, returned: str, is_replay: bool
) -> None:
    project = write_case(tmp_path / "project", CODE.format(returned), MODEL)
    save(project, 1, ONE)
    (project / "limits.py").write_text(STOPS)
    edit(project / "pyproject.toml", ':f" }', ':f", rules = "limits:rules" }')
    [file] = (tmp_path / "saved").iterdir()
    report = report_of(project, *F, *(["--replay", "saved"] if is_replay else []))
    assert (report["exit_code"], report["issues"][0]["code"]) == (2, "program_error")
    assert "exit code 7" in report["issues"][0]["message"]


# --- A path without an end ---------------------------------------------------------------------


@pytest.mark.parametrize("option", ["--replay", "--save"])
@pytest.mark.parametrize("kind", ["pipe", "device", "file", "dead link"])
def test_a_path_that_is_not_a_file_or_a_folder(tmp_path: Path, option: str, kind: str) -> None:
    project = write_case(tmp_path / "project", CODE.format("x"), MODEL)
    save(project, 1, ONE)
    path = tmp_path / "other.json"
    if kind == "pipe":
        os.mkfifo(path)
    elif kind == "device":
        path = Path("/dev/zero")
    elif kind == "dead link":
        path.symlink_to("missing")
    else:
        path.write_text("{}")
    options = ["--replay", str(path)] if option == "--replay" else ["--replay", "saved"]
    options += ["--save", str(path)] if option == "--save" else []
    command = [sys.executable, "-B", "-m", "pyfv.cli", "project", *F, *options]
    run = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True, timeout=25)
    assert run.returncode == 2
    assert str(path) in run.stderr
    if option == "--save" or kind in ("pipe", "device"):
        reason = "is not a folder" if option == "--save" else "it is not a file"
        assert reason in run.stderr


# --- One file with two names -------------------------------------------------------------------


@pytest.mark.parametrize("link", ["hard", "symbolic"])
def test_a_second_name_for_the_file_of_the_model(tmp_path: Path, link: str) -> None:
    code = (
        "from alias import f as ref\n\n\ndef f(x: int) -> int:\n    print(x)\n    return ref(x)\n"
    )
    project = write_case(tmp_path / "project", CODE.format("x"), MODEL)
    save(project, 1, ONE)
    (project / "implementation.py").write_text(code)
    if link == "hard":
        (project / "alias.py").hardlink_to(project / "reference.py")
    else:
        (project / "alias.py").symlink_to("reference.py")
    exit_code, _, report = replay(project, "saved")
    assert (exit_code, outcomes(report)) == (2, ["failed"])
    assert "it uses the other function" in replayed(report)["inputs"][0]["reason"]


def test_a_text_that_becomes_a_function(tmp_path: Path) -> None:
    """The function has the name of the model, but it comes from no file."""
    project = write_case(tmp_path / "project", CODE.format("x"), MODEL)
    save(project, 1, ONE)
    code = """def f(x: int) -> int:
    scope = {}
    exec("def f(x): return x", scope)
    return scope["f"](x)
"""
    (project / "implementation.py").write_text(code)
    exit_code, _, report = replay(project, "saved")
    assert (exit_code, outcomes(report)) == (0, ["equal"])


# --- The optional finding ----------------------------------------------------------------------


def test_only_reports_with_an_input_are_named(failed: Path) -> None:
    folder = failed.parent / "reports"
    first = json.loads((failed.parent / "report.json").read_text())
    write(folder, first, "failed.json")
    write(folder, json.loads((DOCS / "reports/proved.json").read_text()), "proved.json")
    found = replayed(report_of(failed, *BILLING, "--replay", "reports"))
    assert found["confirmation"] == "confirmed"
    assert [report["file"] for report in found["reports"]] == ["reports/failed.json"]
    assert returns(1)["returned"] == found["inputs"][0]["model"]["returned"]
