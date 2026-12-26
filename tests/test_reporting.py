"""The JSON report: it must say the same as the text, and nobody can take a gap for a success."""

import json
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterator
from copy import deepcopy
from dataclasses import replace as replace_in
from pathlib import Path
from typing import Any

import pytest
from conftest import EXAMPLES
from jsonschema import Draft202012Validator

from pyfv.base import Comparison, OldModel, Summary, old_model_of
from pyfv.config import Case, System
from pyfv.proving import Report
from pyfv.reporting import LONGEST, MOST, Compared, Issue, Options, Run, Subject, as_json
from pyfv.solve import Answer, Check, Status
from pyfv.tla import Result
from pyfv.witness import Witness, WitnessStatus

DOCS = Path(__file__).parent.parent / "docs"
SCHEMA = json.loads((DOCS / "report.schema.json").read_text())
Draft202012Validator.check_schema(SCHEMA)

type Edit = Callable[[Path], None]
type Json = dict[str, Any]


def closed(schema: Any) -> Any:
    """Reject each field that the schema does not describe. A reader must accept a new one."""
    if isinstance(schema, list):
        return [closed(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    found = {key: closed(value) for key, value in schema.items()}
    return found | ({"additionalProperties": False} if "properties" in found else {})


VALIDATOR = Draft202012Validator(closed(SCHEMA))


# --- Projects --------------------------------------------------------------------------------


@pytest.fixture
def project(tmp_path: Path) -> Path:
    folder = tmp_path / "repository/examples"
    shutil.copytree(EXAMPLES, folder, ignore=shutil.ignore_patterns("__pycache__"))
    for command in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "base"]):
        git(folder, *command)
    return folder


def git(folder: Path, *arguments: str) -> None:
    identity = ["-c", "user.name=test", "-c", "user.email=test@example.com"]
    settings = [*identity, "-c", "commit.gpgsign=false"]
    subprocess.run(["git", *settings, *arguments], cwd=folder, check=True, capture_output=True)


def pyfv(project: Path, *options: str) -> subprocess.CompletedProcess[str]:
    command = [sys.executable, "-B", "-m", "pyfv.cli", project.name, *options]
    return subprocess.run(command, cwd=project.parent, capture_output=True, text=True)


def report_of(project: Path, *options: str) -> Json:
    """Run both forms. They must agree about the exit code and the messages."""
    text, run = pyfv(project, *options), pyfv(project, *options, "--format", "json")
    report: Json = json.loads(run.stdout)  # so the output contains nothing else
    VALIDATOR.validate(report)
    assert report["exit_code"] == run.returncode == text.returncode
    assert run.stderr == text.stderr
    for goal in goals_in(report):
        witness = goal["witness"]
        assert (witness is not None) is ("refuted" in goal["answers"].values())
        if witness:
            is_candidate = witness["status"] == "candidate"
            assert (witness["reason"] is None) is is_candidate
            assert is_candidate or not witness["arguments"]
            assert (witness["status"] == "intermediate") is goal["is_inside_loop"]
    return report


def goals_in(part: Any) -> Iterator[Json]:
    """Return each goal of a report, also from the proof against the old model."""
    if isinstance(part, dict):
        yield from part.get("goals", [])
    for item in part.values() if isinstance(part, dict) else part if isinstance(part, list) else []:
        yield from goals_in(item)


def replace(file: str, old: str, new: str) -> Edit:
    def edit(project: Path) -> None:
        text = (project / file).read_text()
        assert old in text
        (project / file).write_text(text.replace(old, new))

    return edit


def prove(report: Json, name: str = "billing") -> Json:
    [subject] = [s for s in report["subjects"] if (s["kind"], s["name"]) == ("case", name)]
    found: Json = subject["methods"]["prove"]
    return found


def codes(report: Json) -> list[str]:
    return [issue["code"] for issue in report["issues"]]


DEFECT = replace("shop/billing.py", "price - paid if", "price if")
SAME_MODEL = replace("models/billing.py", "max(price - paid, 0)", "max(0, price - paid)")


# --- The four exit codes ---------------------------------------------------------------------


def test_a_proof(project: Path) -> None:
    report = report_of(project, "--only", "billing")
    found = prove(report)
    assert (found["summary"], found["goal_count"], len(found["goals"])) == ("PROVED", 3, 3)
    assert all(goal["answers"] == {"z3": "proved", "cvc5": "proved"} for goal in found["goals"])
    assert (report["exit_code"], report["complete"], report["issues"]) == (0, True, [])
    assert (report["scope"], report["next_action"]) == ("partial", "run_full")


def test_a_defect_and_its_correction(project: Path) -> None:
    DEFECT(project)
    report = report_of(project, "--only", "billing")
    found = prove(report)
    [failed] = [goal for goal in found["goals"] if goal["status"] != "proved"]
    assert (found["summary"], found["goal_count"]) == ("FAILED", 3)
    assert failed["name"] == "result equals the model"
    assert (failed["status"], set(failed["answers"].values())) == ("refuted", {"refuted"})
    price, paid = (int(failed["display_values"][name]) for name in ("price", "paid"))
    assert price > paid > 0  # the solver can choose any such example
    assert (report["exit_code"], report["next_action"]) == (1, "investigate")
    git(project, "checkout", ".")
    assert prove(report_of(project, "--only", "billing"))["summary"] == "PROVED"


def test_a_changed_model_needs_a_review(project: Path) -> None:
    """All goals pass, and the comparison still asks for a person."""
    SAME_MODEL(project)
    report = report_of(project, "--only", "billing", "--base", "HEAD")
    comparison = report["comparison"]
    items = {item["name"]: item for item in comparison["items"]}
    assert prove(report)["summary"] == "PROVED"
    assert (report["exit_code"], report["next_action"]) == (3, "review")
    assert (comparison["status"], comparison["needs_approval"]) == ("changed", True)
    assert re.fullmatch("[0-9a-f]{40}", comparison["commit"])
    assert items["billing"]["summary"] == "MODEL CHANGED"
    assert items["billing"]["details"] == ["models/billing.py"]
    assert items["billing"]["old_model"]["agrees"] is True
    assert items["job"]["summary"] == "MODEL UNCHANGED"
    accepted = report_of(
        project, "--only", "billing", "--base", "HEAD", "--accept-model-changes"
    )  # this changes only the exit code
    assert (accepted["exit_code"], accepted["next_action"]) == (0, "review")
    assert accepted["comparison"] == comparison


def test_the_new_code_against_the_old_model(project: Path) -> None:
    DEFECT(project)
    replace("models/billing.py", "max(price - paid, 0)", "price if price > paid else 0")(project)
    report = report_of(project, "--only", "billing", "--base", "HEAD")
    [old] = [item["old_model"] for item in report["comparison"]["items"] if item["old_model"]]
    assert prove(report)["summary"] == "PROVED"
    assert (old["agrees"], old["prove"]["summary"]) == (False, "FAILED")
    assert report["exit_code"] == 3


@pytest.mark.parametrize(
    ("edit", "options", "code", "is_complete"),
    [
        (None, ["--only", "nope"], "no_match", False),
        (None, ["--only", "job_queue"], "nothing_checked", True),
        (None, ["--only", "billing", "--base", "nope"], "base_unavailable", False),
        (None, ["--only", "billing", "--base", ""], "base_unavailable", False),
        (lambda p: (p / "pyproject.toml").write_text("x = = 1"), [], "invalid_registration", False),
        (lambda p: shutil.rmtree(p), [], "project_not_found", False),
        (
            replace("shop/billing.py", "\ndef ", "\nimport nothing_here\n\n\ndef "),
            ["--only", "billing"],
            "program_error",
            False,
        ),
    ],
)
def test_a_problem_is_an_issue(
    project: Path, edit: Edit | None, options: list[str], code: str, is_complete: bool
) -> None:
    if edit:
        edit(project)
    report = report_of(project, *options)
    assert (codes(report), report["exit_code"], report["next_action"]) == ([code], 2, "hold")
    assert report["complete"] == is_complete
    if options and code != "no_match":
        assert report["subjects"], "the report must name the selected subject"
    if "--base" in options:
        assert report["comparison"]["status"] == "unavailable"


# --- Mixed results ---------------------------------------------------------------------------


def test_a_failure_keeps_the_other_results(project: Path) -> None:
    replace("shop/billing.py", "price - paid if", "round(price) - paid if")(project)
    report = report_of(project)
    found = prove(report)
    assert (found["summary"], found["goals"]) == ("NOT TRANSLATABLE", [])
    assert "round" in found["reason"]
    assert prove(report, "checkout")["summary"] == prove(report, "job")["summary"] == "PROVED"
    assert (report["exit_code"], report["issues"], report["complete"]) == (1, [], True)


def test_a_trivial_model_is_not_a_success(project: Path) -> None:
    replace("pyproject.toml", '"models.billing:', '"shop.again:')(project)
    (project / "shop/again.py").write_text("from shop.billing import additional_charge\n")
    report = report_of(project)
    assert (prove(report)["summary"], prove(report)["goal_count"]) == ("NOT CHECKED", 0)
    assert prove(report, "job")["summary"] == "PROVED"
    [issue] = report["issues"]
    assert issue["code"] == "not_independent"
    assert issue["subjects"] == [{"kind": "case", "name": "billing"}]
    assert report["exit_code"] == 2


def test_the_output_of_the_project_is_not_in_the_report(project: Path) -> None:
    fake = json.dumps({"schema_version": 1, "exit_code": 0})
    lines = f"\nprint('billing: PROVED (9/9 goals)')\nprint({fake!r})\n\n\ndef "
    replace("shop/billing.py", "\ndef ", lines)(project)
    DEFECT(project)
    report = report_of(project, "--only", "billing")
    assert (report["exit_code"], prove(report)["goal_count"]) == (1, 3)
    assert fake in pyfv(project, "--only", "billing", "--format", "json").stderr


def test_a_system(project: Path) -> None:
    def tlc(report: Json) -> Json:
        [subject] = [s for s in report["subjects"] if s["kind"] == "system"]
        found: Json = subject["methods"]["tlc"]
        return found

    checked, skipped = report_of(project, "--tla"), report_of(project)
    assert tlc(checked) == {
        "summary": "CHECKED",
        "states": 4324,
        "checks_deadlock": True,
        "details": [],
        "omitted_details": 0,
    }
    assert tlc(skipped) == {"summary": "SKIPPED"}
    assert (checked["scope"], skipped["scope"]) == ("local", "partial")
    assert (checked["exit_code"], skipped["exit_code"]) == (0, 0)
    [settings] = (project / "specs").glob("*.cfg")
    settings.unlink()
    settings.mkdir()  # then py-fv cannot read it
    broken = report_of(project, "--tla")
    assert tlc(broken) == {"summary": "NOT RUN"}
    assert (codes(broken), broken["complete"], broken["exit_code"]) == (["tool_error"], False, 2)
    assert prove(broken)["summary"] == "PROVED"


# --- The text form does not change -----------------------------------------------------------


SKIPPED = "job_queue: NOT CHECKED (use --tla)\n"
PROVED = (
    "checkout: PROVED (116/116 goals)\nbilling: PROVED (3/3 goals)\njob: PROVED (70/70 goals)\n"
)
REASON = "billing.py:5: `round`: this name is not supported"
COMPARED = """
Specification compared with HEAD (COMMIT):
checkout: MODEL UNCHANGED
billing: MODEL CHANGED
  models/billing.py
  The new code agrees with the old specification.
job: MODEL UNCHANGED
job_queue: SPECIFICATION UNCHANGED

A person must approve the changes to the specification.
"""


@pytest.mark.parametrize(
    ("edit", "options", "code", "expected", "message"),
    [
        (None, [], 0, PROVED + SKIPPED, ""),
        (SAME_MODEL, ["--base", "HEAD"], 3, PROVED + SKIPPED + COMPARED, ""),
        (None, ["--only", "job_queue"], 2, SKIPPED, "Nothing was checked\n"),
        (
            replace("shop/billing.py", "price - paid if", "round(price) - paid if"),
            ["--only", "billing"],
            1,
            f"billing: NOT TRANSLATABLE\n  {REASON}\n",
            "",
        ),
    ],
)
def test_the_text_form(
    project: Path, edit: Edit | None, options: list[str], code: int, expected: str, message: str
) -> None:
    if edit:
        edit(project)
    run = pyfv(project, *options)
    assert re.sub(r"\([0-9a-f]{7}\)", "(COMMIT)", run.stdout) == expected
    assert (run.returncode, run.stderr) == (code, message)
    assert pyfv(project, *options, "--format", "text").stdout == run.stdout


# --- What a failure shows ----------------------------------------------------------------------


LOOP = (
    "def f(xs: tuple[int, ...]) -> int:\n    {} = {}\n    for x in xs:\n        {}\n    return {}\n"
)
FLAT = "def f(x: int) -> int:\n    return {}\n"


def write_case(folder: Path, code: str, model: str) -> Path:
    folder.mkdir(exist_ok=True)
    case = 'f = { code = "implementation:f", model = "reference:f" }'
    (folder / "pyproject.toml").write_text(f"[tool.pyfv.cases]\n{case}\n")
    (folder / "implementation.py").write_text(code)
    (folder / "reference.py").write_text(model)
    return folder


@pytest.mark.parametrize(
    ("old", "new", "agrees", "verdict"),
    [
        (FLAT.format("x"), FLAT.format("x + 0"), True, "PROVED"),
        (FLAT.format("x"), FLAT.format("x + 1"), False, "FAILED"),
        # From here on, the old and the new function always return the same.
        (
            LOOP.format("a", 0, "a += x", "a"),
            LOOP.format("b", 0, "b += x", "b"),
            None,
            "NOT TRANSLATABLE",
        ),
        (  # the step is different, but only for a total that no input reaches
            LOOP.format("n", 0, "n = n", "n"),
            LOOP.format("n", 0, "n = n + 1 if n < 0 else n", "n"),
            None,
            "FAILED",
        ),
        (  # the same after the loop
            LOOP.format("n", 0, "n = n", "n"),
            LOOP.format("n", 0, "n = n", "n if n >= 0 else 1"),
            None,
            "FAILED",
        ),
        (  # the start is different, but the result does not use it
            LOOP.format("n", 0, "n = 1", "7"),
            LOOP.format("n", 5, "n = 1", "7"),
            None,
            "FAILED",
        ),
    ],
    ids=["equal", "different", "new name", "other step", "other end", "other start"],
)
def test_agreement_with_the_old_model(
    tmp_path: Path, old: str, new: str, agrees: bool | None, verdict: str
) -> None:
    """A failed goal alone does not show that the results are different."""
    project = write_case(tmp_path / "project", old, old)
    for command in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "base"]):
        git(project, *command)
    write_case(project, new, new)
    report = report_of(project, "--base", "HEAD")
    [item] = report["comparison"]["items"]
    assert prove(report, "f")["summary"] == "PROVED"
    assert (item["old_model"]["agrees"], item["old_model"]["prove"]["summary"]) == (agrees, verdict)
    start = {
        True: "The new code agrees with",
        False: "The new code does not agree with",
        None: "py-fv does not know whether the new code agrees with",
    }[agrees]
    assert item["old_model"]["message"].startswith(f"{start} the old specification")
    assert item["old_model"]["message"] in pyfv(project, "--base", "HEAD").stdout
    assert (item["needs_approval"], report["exit_code"]) == (True, 3)


@pytest.mark.parametrize(
    ("off", "body"),
    [
        (1, "x - off(x)"),  # agrees only with the old helper: the real results are different
        (1, "x - off(x) + 1"),  # agrees only with the new helper: the real results are equal
    ],
)
def test_an_old_helper_is_not_the_new_code(tmp_path: Path, off: int, body: str) -> None:
    text = "from helper import off\n\n\n" + FLAT
    helper = "def off(x: int) -> int:\n    return {}\n"
    project = write_case(tmp_path / "project", *[text.format("x - off(x)")] * 2)
    (project / "helper.py").write_text(helper.format(0))
    for command in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "base"]):
        git(project, *command)
    write_case(project, *[text.format(body)] * 2)
    (project / "helper.py").write_text(helper.format(off))
    [item] = report_of(project, "--base", "HEAD")["comparison"]["items"]
    assert (item["old_model"]["agrees"], item["old_model"]["old_files"]) == (None, ["helper.py"])
    assert "if it uses the old version of helper.py" in item["old_model"]["message"]


def test_the_values_of_a_loop_are_not_a_complete_input(tmp_path: Path) -> None:
    """The values contain no `total`, so their names alone do not show this."""
    project = write_case(
        tmp_path / "project",
        LOOP.format("n", 0, "n = -x", "n"),
        LOOP.format("n", 0, "n = x", "n"),
    )
    goals = {goal["name"]: goal for goal in prove(report_of(project), "f")["goals"]}
    failed = goals["each item: n equals the model"]
    assert (failed["status"], set(failed["display_values"])) == ("refuted", {"loop item"})
    assert {name: goal["is_inside_loop"] for name, goal in goals.items()} == {
        "before the loop: n equals the model": False,
        "each item: n equals the model": True,
        "result equals the model": True,
    }
    assert "Real inputs may never reach these values." in pyfv(project).stdout


def test_the_values_of_a_function_without_a_loop_are_an_input(tmp_path: Path) -> None:
    text = "def f(x: int, y: int) -> int:\n    return {}\n"
    project = write_case(tmp_path / "project", text.format("x - y"), text.format("y - x"))
    [failed] = prove(report_of(project), "f")["goals"]
    assert (failed["status"], failed["is_inside_loop"]) == ("refuted", False)
    values = {name: int(value) for name, value in failed["display_values"].items()}
    assert values.get("x", 0) != values.get("y", 0)
    assert "Real inputs may never reach" not in pyfv(project).stdout


def test_two_goals_can_fail_for_the_same_input(tmp_path: Path) -> None:
    """The results differ, but this says nothing about the argument of the helper."""
    text = "def f(x: Annotated[int, Ge(0)]) -> int:\n    return {}\n"
    head = "from typing import Annotated\nfrom annotated_types import Ge\n"
    helper = "def helper(x: Annotated[int, Ge(1)]) -> int:\n    return x\n"
    code = head + helper + text.format("helper(x) + 1 if x == 0 else x")
    project = write_case(tmp_path / "project", code, head + text.format("x"))
    failed = [goal for goal in prove(report_of(project), "f")["goals"] if goal["witness"]]
    found = {goal["name"]: goal["is_result"] for goal in failed}
    assert found == {"helper(x) type": False, "result equals the model": True}
    first, last = (goal["witness"] for goal in failed)
    assert first == last
    assert (first["status"], first["arguments"][0]["value"]) == ("candidate", "0")


# --- Results that a project cannot easily cause ----------------------------------------------


CASE, SYSTEM = Case("a:f", "b:f"), System("a.tla", {"F": "b:f"})


def goal(status: Status, z3: Answer, cvc5: Answer, *, is_inside_loop: bool = False) -> Check:
    answers = {"z3": z3, "cvc5": cvc5}
    return Check("result equals the model", "", status, answers, {}, is_inside_loop, is_result=True)


def json_of(run: Run) -> Json:
    report: Json = json.loads(as_json(run))
    VALIDATOR.validate(report)
    return report


def test_solvers_without_a_common_answer() -> None:
    checks = (
        goal(Status.PROVED, Answer.PROVED, Answer.PROVED),
        goal(Status.CONFLICT, Answer.PROVED, Answer.REFUTED),
        goal(Status.OPEN, Answer.UNKNOWN, Answer.PROVED),
        goal(Status.REFUTED, Answer.REFUTED, Answer.UNKNOWN),
        goal(Status.REFUTED, Answer.REFUTED, Answer.UNKNOWN, is_inside_loop=True),
    )
    run = Run(Options("."), [Subject("a", CASE, Report(checks))], is_planned=True)
    report = json_of(run)
    goals = prove(report, "a")["goals"]
    assert [g["status"] for g in goals] == ["proved", "conflict", "open", "refuted", "refuted"]
    assert goals[1]["answers"] == {"z3": "proved", "cvc5": "refuted"}
    assert goals[2]["answers"] == {"z3": "no answer", "cvc5": "proved"}
    assert [g["is_inside_loop"] for g in goals] == [False, False, False, False, True]
    assert (report["exit_code"], report["next_action"]) == (1, "investigate")


def test_a_gap_is_never_a_success() -> None:
    """The exit code is 0 only if each planned part has a result."""
    proved = Report((goal(Status.PROVED, Answer.PROVED, Answer.PROVED),))
    compared = Compared("0" * 40, (Comparison("a", Summary.MODEL_UNCHANGED),))

    def run() -> Run:
        subjects = [Subject("a", CASE, proved), Subject("s", SYSTEM, is_skipped=True)]
        return Run(Options(".", base="main"), subjects, is_planned=True, compared=compared)

    def without_result(found: Run) -> None:
        found.subjects.append(Subject("b", CASE))

    def without_comparison(found: Run) -> None:
        found.compared = None

    def without_plan(found: Run) -> None:
        found.is_planned = False

    def without_goals(found: Run) -> None:
        found.subjects[0].result = Report(())

    def with_only_a_skipped_system(found: Run) -> None:
        del found.subjects[0]

    def with_an_issue(found: Run) -> None:
        found.issues.append(Issue("tool_error", "no Java", (found.subjects[1],)))

    assert (run().exit_code, json_of(run())["next_action"]) == (0, "none")
    for damage in (
        without_result,
        without_comparison,
        without_plan,
        without_goals,
        with_only_a_skipped_system,
        with_an_issue,
    ):
        found = run()
        damage(found)
        report = json_of(found)
        assert report["exit_code"] in (1, 2), damage
        assert report["next_action"] in ("hold", "investigate"), damage


@pytest.mark.parametrize(
    ("result", "summary"),
    [
        (Result(False, "FAILED", ("Error: Invariant Ok is violated.",)), "FAILED"),
        (Result(False, "OPEN", ("TLC did not finish in 600 seconds",)), "OPEN"),
        (Result(False, "NOT TRANSLATABLE", ("a goal",)), "NOT TRANSLATABLE"),
    ],
)
def test_a_system_that_fails(result: Result, summary: str) -> None:
    run = Run(Options(".", tla=True), [Subject("s", SYSTEM, result)], is_planned=True)
    report = json_of(run)
    [found] = [subject["methods"]["tlc"] for subject in report["subjects"]]
    assert (found["summary"], found["details"]) == (summary, list(result.details))
    assert (found["states"], report["exit_code"]) == (None, 1)


def test_long_and_strange_texts() -> None:
    """A project can make its messages as long and as strange as it wants."""
    long, strange = "a" * (LONGEST + 5), 'x\n\x00\ud800"}é'
    result = Result(False, "FAILED", (long, strange, *["b"] * MOST))
    subjects = [Subject("s", SYSTEM, result), Subject(strange, CASE, Report((), strange))]
    run = Run(Options(".", tla=True), subjects, is_planned=True)
    assert as_json(run).isascii()
    system, case = json_of(run)["subjects"]
    found = system["methods"]["tlc"]
    assert found["details"][0] == f"{'a' * LONGEST}… (5 more characters)"
    assert (len(found["details"]), found["omitted_details"]) == (MOST, 2)
    assert (case["name"], case["methods"]["prove"]["reason"]) == (strange, strange)
    witness = Witness(WitnessStatus.INCOMPLETE, long)
    refuted = replace_in(goal(Status.REFUTED, Answer.REFUTED, Answer.REFUTED), witness=witness)
    run = Run(Options("."), [Subject("c", CASE, Report((refuted,)))], is_planned=True)
    [shown] = goals_in(json_of(run))
    assert shown["witness"]["reason"] == found["details"][0]


# --- The documents ---------------------------------------------------------------------------


def test_the_schema_names_each_summary() -> None:
    def enum(name: str, key: str) -> list[str]:
        found: list[str] = SCHEMA["$defs"][name]["properties"][key]["enum"]
        return found

    assert enum("item", "summary") == [*Summary]
    assert enum("goal", "status") == [*Status]
    answers = SCHEMA["$defs"]["goal"]["properties"]["answers"]["properties"]
    assert answers["z3"]["enum"] == answers["cvc5"]["enum"] == [*Answer]
    source = (Path(__file__).parent.parent / "src/pyfv/checker.py").read_text()
    assert set(re.findall(r'Issue\("(\w+)"', source)) <= set(enum("issue", "code"))
    kinds = {item: Comparison("a", item).kind for item in Summary}
    assert {k for k, kind in kinds.items() if kind == "project"} == {
        Summary.PROJECT_REMOVED,
        Summary.PROJECT_NOT_COMPARED,
        Summary.CHANGED_IN_ANOTHER_PROJECT,
    }
    systems = {Summary.NEW_SYSTEM, Summary.SYSTEM_REMOVED}
    systems |= {item for item in Summary if item.startswith("SPECIFICATION")}
    assert {k for k, kind in kinds.items() if kind == "system"} == systems


@pytest.mark.parametrize(
    ("name", "edit", "options"),
    [
        ("proved", None, ["--only", "billing"]),
        ("failed", DEFECT, ["--only", "billing"]),
        ("review", SAME_MODEL, ["--only", "billing", "--base", "HEAD"]),
        ("error", None, ["--only", "billing", "--base", "missing"]),
    ],
)
def test_the_examples_in_the_documents(
    project: Path, name: str, edit: Edit | None, options: list[str]
) -> None:
    """Each example is the real output. Only the versions, the commit and the values can differ."""

    def comparable(report: Json) -> Json:
        report = deepcopy(report)
        report["run"]["versions"] = report["comparison"] and dict.fromkeys(["commit"])
        if report["comparison"]:
            report["comparison"]["commit"] = None
        for found in goals_in(report):
            found["display_values"] = sorted(found["display_values"])
            for argument in (found["witness"] or {}).get("arguments", []):
                argument["value"] = None
        return report

    if edit:
        edit(project)
    example = json.loads((DOCS / f"reports/{name}.json").read_text())
    VALIDATOR.validate(example)
    assert comparable(example) == comparable(report_of(project, *options))


@pytest.mark.parametrize("name", ["failed", "review"])
def test_the_schema_accepts_an_old_report(name: str) -> None:
    """These files come from the version before `witness`. A new field is never required."""
    text = (Path(__file__).parent / f"old_reports/{name}.json").read_text()
    old = json.loads(text)
    assert "witness" not in text
    assert "is_result" not in text
    Draft202012Validator(SCHEMA).validate(old)
    VALIDATOR.validate(old)
    new = json.loads((DOCS / f"reports/{name}.json").read_text())
    assert old["schema_version"] == new["schema_version"] == 1
    assert all({"witness", "is_result"} <= goal.keys() for goal in goals_in(new))


PASSED = goal(Status.PROVED, Answer.PROVED, Answer.PROVED)
DIFFERENT = goal(Status.REFUTED, Answer.REFUTED, Answer.REFUTED)
CONFLICT = goal(Status.CONFLICT, Answer.PROVED, Answer.REFUTED)
OPEN = goal(Status.OPEN, Answer.UNKNOWN, Answer.PROVED)
IN_LOOP = goal(Status.REFUTED, Answer.REFUTED, Answer.REFUTED, is_inside_loop=True)
RULE = replace_in(DIFFERENT, name="model rules", is_result=False)


@pytest.mark.parametrize(
    ("report", "agrees"),
    [
        (Report((PASSED,)), True),
        (Report((PASSED, DIFFERENT)), False),
        (Report((OPEN, DIFFERENT)), False),
        (Report((PASSED, OPEN)), None),
        (Report((PASSED, CONFLICT)), None),
        (Report((PASSED, IN_LOOP)), None),
        (Report((PASSED, RULE)), None),
        (Report(()), None),
        (Report((), untranslatable="a reason"), None),
        (Report((), depends_on_code="the model uses a.f"), None),
    ],
)
def test_only_a_certain_answer_is_true_or_false(report: Report, agrees: bool | None) -> None:
    assert old_model_of(report, ()).agrees is agrees
    assert old_model_of(report, ("helper.py",)).agrees is None
    message = old_model_of(report, ()).message
    assert message.startswith("py-fv does not know") is (agrees is None)


def test_an_old_model_that_does_not_run() -> None:
    old = OldModel("The new code does not run with the old specification: no module")
    item = Comparison("a", Summary.MODEL_CHANGED, ("b.py",), True, old)
    proved = Report((goal(Status.PROVED, Answer.PROVED, Answer.PROVED),))
    options, compared = Options(".", base="main"), Compared("0" * 40, (item,))
    run = Run(options, [Subject("a", CASE, proved)], is_planned=True, compared=compared)
    report = json_of(run)
    assert report["comparison"]["items"][0]["old_model"]["agrees"] is None
    assert item.lines() == ["b.py", old.message]
    assert report["exit_code"] == 3
