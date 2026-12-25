"""The JSON report: it must say the same as the text, and nobody can take a gap for a success."""

import json
import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
from conftest import EXAMPLES
from jsonschema import Draft202012Validator

from pyfv.base import Comparison, OldModel, Summary
from pyfv.config import Case, System
from pyfv.proving import Report
from pyfv.reporting import LONGEST, MOST, Compared, Issue, Options, Run, Subject, as_json
from pyfv.solve import Answer, Check, Status
from pyfv.tla import Result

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
    return report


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


# --- Results that a project cannot easily cause ----------------------------------------------


CASE, SYSTEM = Case("a:f", "b:f"), System("a.tla", {"F": "b:f"})


def goal(status: Status, z3: Answer, cvc5: Answer, **example: str) -> Check:
    return Check("result equals the model", "", status, {"z3": z3, "cvc5": cvc5}, example)


def json_of(run: Run) -> Json:
    report: Json = json.loads(as_json(run))
    VALIDATOR.validate(report)
    return report


def test_solvers_without_a_common_answer() -> None:
    checks = (
        goal(Status.PROVED, Answer.PROVED, Answer.PROVED),
        goal(Status.CONFLICT, Answer.PROVED, Answer.REFUTED),
        goal(Status.OPEN, Answer.UNKNOWN, Answer.PROVED),
        goal(Status.REFUTED, Answer.REFUTED, Answer.UNKNOWN, **{"total x": "1"}),
        goal(Status.REFUTED, Answer.REFUTED, Answer.UNKNOWN, **{"total x": "1"}),
    )
    run = Run(Options("."), [Subject("a", CASE, Report(checks))], is_planned=True)
    report = json_of(run)
    goals = prove(report, "a")["goals"]
    assert [g["status"] for g in goals] == ["proved", "conflict", "open", "refuted", "refuted"]
    assert goals[1]["answers"] == {"z3": "proved", "cvc5": "refuted"}
    assert goals[2]["answers"] == {"z3": "no answer", "cvc5": "proved"}
    assert [g["is_inside_loop"] for g in goals] == [False, False, False, True, True]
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
        for subject in report["subjects"]:
            for found in subject["methods"].get("prove", {}).get("goals", []):
                found["display_values"] = sorted(found["display_values"])
        return report

    if edit:
        edit(project)
    example = json.loads((DOCS / f"reports/{name}.json").read_text())
    VALIDATOR.validate(example)
    assert comparable(example) == comparable(report_of(project, *options))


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
