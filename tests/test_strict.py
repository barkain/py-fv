"""The option `--gate`: the strict rules decide about the results of the real command."""

import json
import os
import shutil
from collections.abc import Callable
from dataclasses import replace
from itertools import product
from pathlib import Path
from socket import AF_UNIX, socket
from typing import Any

import pytest
from projects import CASE, Json, edit, git, pyfv, validate, write_case

from pyfv.base import Comparison, Summary
from pyfv.checker import Stop, check_commit
from pyfv.config import System
from pyfv.facts import decision_as_data, facts_in, replay_of
from pyfv.gate import Action, Evidence, Obligation, decide
from pyfv.git import checkout_of
from pyfv.proving import Report
from pyfv.reporting import Compared, Issue, Options, Run, Subject
from pyfv.reports import proofs_in
from pyfv.solve import Answer, Check, Status
from pyfv.strict_json import FormError
from pyfv.tla import Result
from pyfv.witness import Witness, WitnessStatus

MODEL = "def f(x: int) -> int:\n    return max(x, 0)\n"
CODE = "def f(x: int) -> int:\n    return x if x > 0 else 0\n"
OTHER_CODE = "def f(x: int) -> int:\n    return 0 if x < 0 else x\n"
DEFECT = "def f(x: int) -> int:\n    return x if x > 1 else 0\n"
LIMIT = "from typing import Annotated\n\nfrom annotated_types import Ge\n"

STRICT = ("--base", "HEAD~1", "--gate")
SPEC = """---- MODULE Counter ----
EXTENDS Integers, CounterPython
VARIABLE x
Init == x = 0
Next == x' = (Step(x) + Other(x)) % 3
Small == x < 3
NotNegative == x >= 0
====
"""
SETTINGS = "INIT Init\nNEXT Next\nINVARIANTS Small NotNegative\n"


def register(project: Path, more: str = "", name: str = "f", code: str = "f") -> None:
    (project / "pyproject.toml").write_text(
        f'[tool.pyfv.cases.{name}]\ncode = "implementation:{code}"\nmodel = "reference:f"\n{more}'
    )


def commit(project: Path, message: str = "next") -> None:
    git(project, "add", "-A")
    git(project, "commit", "-qm", message, "--allow-empty")


@pytest.fixture
def small(tmp_path: Path) -> Path:
    """A project in a folder of a repository, with one commit."""
    project = write_case(tmp_path / "project", CODE, MODEL)
    git(tmp_path, "init", "-q", "-b", "main")
    commit(project, "base")
    return project


def strict(project: Path, *others: str) -> Json:
    """Run both forms. They must agree about the decision."""
    text = pyfv(project, *STRICT, *others)
    run = pyfv(project, *STRICT, *others, "--format", "json")
    report: Json = json.loads(run.stdout)
    validate(report)
    assert report["exit_code"] == run.returncode == text.returncode, text.stdout + text.stderr
    assert f"\nDecision: {report['next_action']}\n" in text.stdout
    assert report["scope"] == "gate"
    return report


def outcome(report: Json) -> tuple[int, str]:
    return report["exit_code"], report["next_action"]


def reasons(report: Json) -> set[str]:
    """Return each reason against the change."""
    return {f["reason"] for f in report["gate"]["findings"] if f["action"] != "eligible"}


# --- The code changes ------------------------------------------------------------------------


def test_another_way_to_write_the_code(small: Path) -> None:
    (small / "implementation.py").write_text(OTHER_CODE)
    commit(small)
    report = strict(small)
    assert outcome(report) == (0, "eligible")
    run = report["run"]
    assert (run["head"], run["dirty"]) == (checkout_of(small).head, False)
    assert run["project"] == report["subjects"][0]["project"] == "project"  # from the root
    text = pyfv(small, *STRICT).stdout
    assert text.endswith("\nDecision: eligible\n")


def test_a_wrong_proof_needs_a_person(small: Path) -> None:
    """This run has no replay, so nobody knows if the input is really possible."""
    (small / "implementation.py").write_text(DEFECT)
    commit(small)
    report = strict(small)
    assert outcome(report) == (1, "investigate")
    assert reasons(report) == {"no_replay", "difference"}


def test_a_confirmed_difference_of_a_test(small: Path) -> None:
    register(small, 'require = ["test"]')
    commit(small)
    (small / "implementation.py").write_text(DEFECT)
    commit(small)
    report = strict(small)
    assert outcome(report) == (1, "repair")
    assert report["gate"]["replay"] == "confirmed"


def test_a_difference_with_another_model(small: Path) -> None:
    """Perhaps the new model is wrong, and not the code."""
    register(small, 'require = ["test"]')
    commit(small)
    (small / "reference.py").write_text(MODEL.replace("max(x, 0)", "max(x, 1)"))
    commit(small)
    report = strict(small)
    assert outcome(report) == (1, "investigate")
    assert reasons(report) == {"specification_changed_too", "difference", "needs_approval"}


def test_many_equal_samples_do_not_replace_a_proof(small: Path) -> None:
    (small / "implementation.py").write_text("def f(x: int) -> int:\n    return int(str(x))\n")
    (small / "reference.py").write_text("def f(x: int) -> int:\n    return x\n")
    register(small, 'require = ["prove", "test"]')
    commit(small)
    commit(small)
    report = strict(small)
    methods = report["subjects"][0]["methods"]
    assert methods["prove"]["summary"] == "NOT TRANSLATABLE"
    assert (methods["test"]["summary"], methods["test"]["sample"]["unique"]) == ("TESTED", 1000)
    assert (outcome(report), reasons(report)) == ((1, "investigate"), {"failed_check"})


def test_a_reviewed_case_with_only_tests(small: Path) -> None:
    register(small, 'require = ["test"]')
    commit(small)
    (small / "implementation.py").write_text(OTHER_CODE)
    commit(small)
    assert outcome(strict(small)) == (0, "eligible")


# --- The specification changes ---------------------------------------------------------------


def test_the_first_case_of_a_repository(small: Path) -> None:
    (small / "pyproject.toml").unlink()
    commit(small)
    register(small)
    commit(small)
    report = strict(small)
    assert outcome(report) == (3, "review")
    assert report["gate"]["comparison"] == "bootstrap"
    assert pyfv(small, "--base", "HEAD~1").returncode == 0  # the other rules permit it


def test_one_more_case(small: Path) -> None:
    edit(small / "pyproject.toml", "f = ", 'g = { code = "reference:f", model = "second:f" }\nf = ')
    (small / "second.py").write_text(CODE)
    commit(small)
    report = strict(small)
    assert (outcome(report), report["gate"]["comparison"]) == ((3, "review"), "changed")


def remove_all(project: Path) -> None:
    (project / "pyproject.toml").write_text("")


def test_no_case_is_left(small: Path) -> None:
    remove_all(small)
    commit(small)
    report = strict(small)
    assert outcome(report) == (2, "hold")
    assert reasons(report) == {"invalid_plan", "needs_approval"}


def limit_the_model(project: Path) -> None:
    """The code must have the same types, so it changes too."""
    for file in ("implementation.py", "reference.py"):
        text = (project / file).read_text().replace("x: int", "x: Annotated[int, Ge(0)]")
        (project / file).write_text(f"{LIMIT}\n\n{text}")


TESTS = 'require = ["prove", "test"]\n[tool.pyfv.cases.f.testing]\nsamples = 50\n'
LOST: dict[str, tuple[Callable[[Path], None], str]] = {
    "no proof": (
        lambda p: register(p, TESTS.replace('"prove", ', "")),
        "This version does not require a proof any more",
    ),
    "no test": (lambda p: register(p), "This version does not require generated tests any more"),
    "fewer inputs": (
        lambda p: register(p, TESTS.replace("50", "49")),
        "This version requires fewer inputs",
    ),
    "another function": (
        lambda p: register(p, TESTS, code="g"),
        "This version does not check implementation:f any more",
    ),
    "a smaller type": (
        limit_the_model,
        "The new model permits fewer inputs, for example not x=",
    ),
}


@pytest.mark.parametrize("name", LOST)
def test_a_lost_check_has_a_name(small: Path, name: str) -> None:
    (small / "implementation.py").write_text(f"{CODE}\n\n{CODE.replace('f(', 'g(')}")
    register(small, TESTS)
    commit(small)
    change, message = LOST[name]
    change(small)
    commit(small)
    report = strict(small)
    assert (outcome(report), report["gate"]["comparison"]) == ((3, "review"), "weakened")
    [item] = report["comparison"]["items"]
    [lost] = item["lost"]
    assert lost.startswith(message) and item["details"]
    assert f"  {lost}\n" in pyfv(small, *STRICT).stdout


def test_the_rules_are_gone(small: Path) -> None:
    rules = "\n\ndef rules(result: int) -> bool:\n    return result >= 0\n"
    (small / "reference.py").write_text(MODEL + rules + rules.replace("rules", "same"))
    register(small, 'rules = "reference:rules"\n')
    commit(small)
    for new in ("", 'rules = "reference:same"\n'):
        register(small, new)
        commit(small)
        report = json.loads(pyfv(small, *STRICT, "--format", "json").stdout)
        [item] = report["comparison"]["items"]
        assert item["lost"] == ["This version does not check reference:rules any more"]
        assert (outcome(report), report["gate"]["comparison"]) == ((3, "review"), "weakened")
        git(small, "reset", "-q", "--hard", "HEAD~1")


@pytest.mark.parametrize("is_there", [True, False])
def test_a_weaker_case_in_another_project(small: Path, is_there: bool) -> None:
    """A new case here can come from there."""
    other = small.parent / "other"
    other.mkdir()
    register(other, TESTS)
    both = (other / "pyproject.toml").read_text()
    (other / "pyproject.toml").write_text(both + both.replace("cases.f", "cases.g"))
    commit(small)
    (other / "pyproject.toml").write_text(both.replace("cases.f", "cases.g"))
    if is_there:
        text = both.replace('"prove", ', "")
        (other / "pyproject.toml").write_text(text + both.replace("cases.f", "cases.g"))
    edit(small / "pyproject.toml", "f = ", 'g = { code = "reference:f", model = "second:f" }\nf = ')
    (small / "second.py").write_text(CODE)
    commit(small)
    report = strict(small)
    [item] = [item for item in report["comparison"]["items"] if item["kind"] == "project"]
    lost = "That project does not check it any more"
    lost = "This version does not require a proof any more" if is_there else lost
    assert (item["name"], item["lost"]) == ("other: f", [lost])
    assert (outcome(report), report["gate"]["comparison"]) == ((3, "review"), "weakened")


def test_another_name_of_a_case(small: Path) -> None:
    """The old name has no check any more. A person must see that the new one is the same."""
    register(small, name="g")
    commit(small)
    report = strict(small)
    assert (outcome(report), report["gate"]["comparison"]) == ((3, "review"), "weakened")


def test_a_model_that_nobody_can_compare(small: Path) -> None:
    """For a generated test, the model can use other files than the ones that py-fv compares."""
    register(small, 'require = ["test"]')
    (small / "reference.py").write_text(f"import pathlib\n\n\n{MODEL}")
    commit(small)
    commit(small)
    report = strict(small)
    assert (outcome(report), reasons(report)) == ((2, "hold"), {"base_unavailable"})
    assert pyfv(small, "--base", "HEAD~1").returncode == 3


def test_a_model_that_uses_the_code(small: Path) -> None:
    """An approval cannot help, because the next change of the code can change the model."""
    (small / "implementation.py").write_text(f"Number = int\n\n\n{CODE}")
    model = MODEL.replace("x: int", "x: Number")
    (small / "reference.py").write_text(f"from implementation import Number\n\n\n{model}")
    commit(small)
    commit(small)
    report = strict(small)
    assert report["comparison"]["items"][0]["summary"] == "MODEL DEPENDS ON THE CODE"
    assert outcome(report) == (2, "hold")


# --- The run is not about one commit ---------------------------------------------------------


def changed_file(project: Path) -> str:
    (project / "implementation.py").write_text(OTHER_CODE)
    return "project/implementation.py"


def staged_file(project: Path) -> str:
    changed_file(project)
    git(project, "add", ".")
    return "project/implementation.py"


def new_file(project: Path) -> str:
    (project.parent / "a b.txt").write_text("")
    return "a b.txt"


def hidden_change(project: Path) -> str:
    """`git status` does not show this change."""
    git(project, "update-index", "--assume-unchanged", "implementation.py")
    return changed_file(project)


def removed_file(project: Path) -> str:
    (project / "other.py").unlink()
    return "project/other.py"


def renamed_file(project: Path) -> str:
    git(project, "mv", "other.py", "another.py")
    return "project/another.py, project/other.py"


@pytest.mark.parametrize(
    "change", [changed_file, staged_file, new_file, hidden_change, removed_file, renamed_file]
)
def test_files_that_are_not_in_the_commit(small: Path, change: Callable[[Path], str]) -> None:
    (small / "other.py").write_text("")
    commit(small)
    name = change(small)
    report = strict(small)
    [issue] = report["issues"]
    assert (issue["code"], issue["message"].partition(": ")[2]) == ("stale_checkout", name)
    assert (report["run"]["dirty"], report["gate"]["integrity"]) == (True, "stale")
    assert outcome(report) == (2, "hold")
    assert report["subjects"][0]["methods"]["prove"]["summary"] == "NOT RUN"  # this needs no time


def test_a_change_in_a_submodule(small: Path, tmp_path: Path) -> None:
    other = write_case(tmp_path / "other", CODE, MODEL)
    git(other, "init", "-q", "-b", "main")
    commit(other)
    git(small, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(other), "sub")
    commit(small)
    assert checkout_of(small).changes == ()
    (small / "sub/new").write_text("")
    assert checkout_of(small).changes == ("project/sub/new",)
    commit(small / "sub")
    assert checkout_of(small).changes == ("project/sub",)


def without_files(project: Path) -> str:
    git(project, "submodule", "deinit", "-q", "-f", "lib")
    return "project/lib (a submodule without its files)"


def without_repository(project: Path) -> str:
    """git uses the outer repository if this folder is not complete."""
    (project / "lib/.git").unlink()
    (project / "lib/.git").mkdir()
    (project / "lib/__init__.py").write_text(CODE)
    return "project/lib (a submodule without its files)"


def without_folder(project: Path) -> str:
    shutil.rmtree(project / "lib")
    return "project/lib, project/lib (a submodule without its files)"


def another_folder(project: Path) -> str:
    """git looks at the copy, and Python uses the files of the submodule."""
    shutil.copytree(project / "lib", project.parent.parent / "copy")
    git(project / "lib", "config", "core.worktree", str(project.parent.parent / "copy"))
    (project / "lib/__init__.py").write_text(CODE)
    return "project/lib (a submodule without its files)"


def hidden_in_submodule(project: Path) -> str:
    git(project / "lib", "update-index", "--skip-worktree", "__init__.py")
    (project / "lib/__init__.py").write_text(CODE)
    return "project/lib/__init__.py"


def pipe_in_submodule(project: Path) -> str:
    os.mkfifo(project / "lib/running")
    return "project/lib/running"


@pytest.mark.parametrize(
    "change",
    [
        without_files,
        without_repository,
        without_folder,
        another_folder,
        hidden_in_submodule,
        pipe_in_submodule,
    ],
)
def test_an_incomplete_submodule(
    small: Path, tmp_path: Path, change: Callable[[Path], str]
) -> None:
    """Python can import another file, for example `lib.py` and not `lib/__init__.py`."""
    other = tmp_path / "other"
    other.mkdir()
    (other / "__init__.py").write_text(CODE.replace("return ", "return 1 + "))
    git(other, "init", "-q", "-b", "main")
    commit(other)
    git(small, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(other), "lib")
    (small / "lib.py").write_text(CODE)
    settings = (small / "pyproject.toml").read_text()
    (small / "pyproject.toml").write_text(settings.replace("implementation:", "lib:"))
    commit(small)
    assert outcome(strict(small)) == (1, "investigate")
    name = change(small)
    report = strict(small)
    assert outcome(report) == (2, "hold")
    assert report["issues"][0]["message"].endswith(f": {name}")


def pipe(project: Path) -> str:
    os.mkfifo(project / "running")
    return "project/running"


def own_socket(project: Path) -> str:
    with socket(AF_UNIX) as server:
        server.bind(os.path.relpath(project / "running"))  # a complete path can be too long
    return "project/running"


def empty_folder(project: Path) -> str:
    """Some programs use a folder as a lock."""
    (project / "running").mkdir()
    return "project/running/"


def closed_folder(project: Path) -> str:
    (project / "running").mkdir()
    (project / "running/file").write_text("")
    (project / "running").chmod(0)
    is_closed = not os.access(project / "running", os.R_OK)  # root can read each folder
    return "project/running/" if is_closed else "project/running/file"


def own_repository(project: Path) -> str:
    (project / "running").mkdir()
    git(project / "running", "init", "-q")
    return "project/running/.git"


def file_in_the_way(project: Path) -> str:
    (project / "other/.git").write_text("")
    return "project/other/.git"


@pytest.mark.parametrize(
    "change", [pipe, own_socket, empty_folder, closed_folder, own_repository, file_in_the_way]
)
def test_git_status_does_not_show_each_entry(small: Path, change: Callable[[Path], str]) -> None:
    (small / "other").mkdir()
    (small / "other/file").write_text("")
    commit(small)
    try:
        assert checkout_of(small).changes == ()
        name = change(small)
        assert checkout_of(small).changes == (name,)
        assert outcome(strict(small)) == (2, "hold")
        (small / ".gitignore").write_text("running\n")
        ignored = () if "running" in name else (name,)
        assert checkout_of(small).changes == ("project/.gitignore", *ignored)
    finally:
        if (small / "running").is_dir():
            (small / "running").chmod(0o700)


@pytest.mark.parametrize("name", ["*", ":(top)x", "-n", "new\nline", "é", "a b", "!x", "\udcff"])
def test_git_ignores_only_this_name(small: Path, name: str) -> None:
    root = small.parent
    commit(small)
    try:
        (root / name).write_text("")
    except OSError:
        pytest.skip("this file system does not support the name")
    assert checkout_of(small).changes == (name,)
    (root / ".gitignore").write_text("x\n")
    assert set(checkout_of(small).changes) == {".gitignore", name}
    (root / ".gitignore").write_text("?*\n!.gitignore\n!y\n")
    (root / "y").write_text("")
    assert checkout_of(small).changes == (".gitignore", "y")


def test_git_can_ignore_a_file(small: Path) -> None:
    (small / ".gitignore").write_text("build/\n")
    commit(small)
    (small / "build").mkdir()
    (small / "build/log").write_text("")
    assert outcome(strict(small)) == (0, "eligible")


def write_during_the_check(project: Path) -> None:
    (project / "new").write_text("")


def commit_during_the_check(project: Path) -> None:
    commit(project)


@pytest.mark.parametrize("change", [write_during_the_check, commit_during_the_check])
def test_a_change_during_the_check(small: Path, change: Callable[[Path], None]) -> None:
    commit(small)
    found = Run(Options(str(small), base="HEAD~1", gate=True))
    head = checkout_of(small).head
    with pytest.raises(Stop, match="changed during the check"):
        check_commit(found, [], [], lambda lines: change(small) if lines else None)
    [subject] = found.subjects
    assert isinstance(subject.result, Report) and subject.result.ok
    assert (found.head, found.is_dirty) == (head, True)
    found.issues.append(Issue("stale_checkout", ""))
    assert (found.exit_code, found.next_action) == (2, "hold")


def test_a_base_version_that_does_not_exist(small: Path) -> None:
    report = strict(small)  # there is only one commit
    assert outcome(report) == (2, "hold")
    assert [issue["code"] for issue in report["issues"]] == ["base_unavailable"]


def test_a_folder_without_git(tmp_path: Path) -> None:
    report = strict(write_case(tmp_path / "project", CODE, MODEL))
    assert (outcome(report), report["run"]["head"]) == ((2, "hold"), None)
    assert [issue["code"] for issue in report["issues"]] == ["base_unavailable"]


@pytest.mark.parametrize(
    "options",
    [
        ("--gate",),
        (*STRICT, "--only", "f"),
        (*STRICT, "--accept-model-changes"),
        (*STRICT, "--only", "f", "--replay", "report.json"),
    ],
)
def test_options_that_make_the_check_smaller(small: Path, options: tuple[str, ...]) -> None:
    run = pyfv(small, *options)
    assert (run.returncode, run.stdout) == (2, "")
    assert "--gate" in run.stderr.splitlines()[-1]


# --- The facts -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("proof", "confirmations", "fact"),
    [
        ("proved", ["none"], "none"),
        ("proved", ["none", "confirmed"], "confirmed"),
        ("proved", ["confirmed", "unavailable"], "unavailable"),
        ("proved", ["confirmed", "unstable", "unavailable"], "unstable"),
        ("refuted", ["confirmed"], "none"),  # nobody ran the input of the proof
        ("refuted", ["unstable"], "unstable"),
        ("open", ["confirmed"], "confirmed"),
    ],
)
def test_all_differences_must_be_confirmed(proof: str, confirmations: list[str], fact: str) -> None:
    outcome = {"proved": "PROVED", "refuted": "REFUTED", "open": "OPEN"}[proof]
    evidence = [Evidence(Obligation(".", "case", "f", "prove"), (outcome,))]
    results: list[tuple[Obligation, Json]] = [(evidence[0].obligation, {})]
    for number, confirmation in enumerate(confirmations):
        about = Obligation(".", "case", f"t{number}", "test")
        results.append((about, {"confirmation": confirmation}))
    assert replay_of(evidence, results) == fact


# --- A system --------------------------------------------------------------------------------


@pytest.fixture
def system(small: Path) -> Path:
    register(
        small,
        '[tool.pyfv.systems.counter]\nspec = "Counter.tla"\n'
        'operators = { Step = "reference:f", Other = "reference:f" }\n',
    )
    (small / "Counter.tla").write_text(SPEC)
    (small / "Counter.cfg").write_text(SETTINGS)
    commit(small)
    return small


def test_a_system_without_its_check(system: Path) -> None:
    commit(system)
    report = strict(system)
    assert report["gate"]["integrity"] == "partial"
    assert (outcome(report), reasons(report)) == (
        (2, "hold"),
        {"not_checked", "report_not_valid"},
    )
    assert outcome(strict(system, "--tla")) == (0, "eligible")


@pytest.mark.parametrize(
    ("file", "old", "new", "lost"),
    [
        ("Counter.cfg", " NotNegative", "", "NotNegative"),
        ("Counter.cfg", "INIT", "CHECK_DEADLOCK FALSE\nINIT", "possible deadlocks"),
        ("pyproject.toml", ', Other = "reference:f"', "", "Other"),
    ],
)
def test_a_system_with_fewer_checks(system: Path, file: str, old: str, new: str, lost: str) -> None:
    edit(system / file, old, new)
    if lost == "Other":
        edit(system / "Counter.tla", "Other(x)", "Step(x)")
    commit(system)
    report = strict(system, "--tla")
    [item] = [item for item in report["comparison"]["items"] if item["kind"] == "system"]
    assert item["lost"] == [f"This version does not check {lost} any more"]
    assert (outcome(report), report["gate"]["comparison"]) == ((3, "review"), "weakened")


# --- All combinations of results -------------------------------------------------------------

GOAL = Check("g", "f.py", Status.PROVED, dict.fromkeys(("z3", "cvc5"), Answer.PROVED), {})
REFUTED = replace(
    GOAL,
    status=Status.REFUTED,
    answers=dict.fromkeys(("z3", "cvc5"), Answer.REFUTED),
    witness=Witness(WitnessStatus.INCOMPLETE, "a type"),
)
OPEN = replace(GOAL, status=Status.OPEN, answers=dict.fromkeys(("z3", "cvc5"), Answer.UNKNOWN))
PROOFS = {
    "proved": Report((GOAL,)),
    "refuted": Report((GOAL, REFUTED)),
    "open": Report((GOAL, OPEN)),
    "no goal": Report(()),
    "not read": Report((), untranslatable="a reason"),
    "its own model": Report((), untranslatable="a reason", depends_on_code="reference"),
    "missing": None,
}
SYSTEMS = {
    "checked": Result(True, "CHECKED (all 3 states)", (), 3, True, "CHECKED"),
    "failed": Result(False, "FAILED", ("a reason",), outcome="VIOLATION"),
    "missing": None,
    "skipped": None,
}


@pytest.mark.parametrize("tlc", SYSTEMS)
def test_the_strict_rules_are_never_weaker(tlc: str) -> None:
    """A success needs a success of the other rules, and also no change at all."""
    spec = System("s.tla", {"F": "reference:f"})
    number = 0
    for (proof, report), summary, is_dirty, has_issue in product(
        PROOFS.items(), (None, *Summary), (False, True, None), (False, True)
    ):
        subjects = [
            Subject("f", CASE, report),
            Subject("s", spec, SYSTEMS[tlc], is_skipped=tlc == "skipped"),
        ]
        issues = [Issue("tool_error", "a reason")] if has_issue else []
        items = (Comparison("f", summary or Summary.MODEL_UNCHANGED),)
        compared = Compared("0" * 40, items) if summary else None
        run = Run(Options(".", base="main", tla=True), subjects, True, False, compared, issues)
        run.head, run.is_dirty = "1" * 40, is_dirty
        usual = run.exit_code
        run.options = replace(run.options, gate=True)
        is_clean = (proof, tlc, is_dirty) == ("proved", "checked", False) and not has_issue
        is_same = summary is not None and summary.is_unchanged
        assert (run.exit_code == 0) == (is_clean and is_same)
        assert run.exit_code != 0 or usual == 0
        assert (run.next_action == Action.ELIGIBLE) == (run.exit_code == 0)
        assert (usual in (1, 2)) <= (run.exit_code in (1, 2))  # an approval cannot be enough
        number += 1
    assert number == len(PROOFS) * (len(Summary) + 1) * 6


def test_a_run_without_all_cases_is_not_complete() -> None:
    items = (Comparison("f", Summary.MODEL_UNCHANGED),)
    options = Options(".", base="main", gate=True)
    run = Run(options, [Subject("f", CASE, PROOFS["proved"])], compared=Compared("0" * 40, items))
    run.head, run.is_dirty = "1" * 40, False
    assert (run.exit_code, run.next_action) == (2, "hold")
    run.is_planned = True  # the registration has no other case
    assert (run.exit_code, run.next_action) == (0, "eligible")


# --- A report that somebody changed ----------------------------------------------------------


@pytest.fixture(scope="module")
def correct(tmp_path_factory: pytest.TempPathFactory) -> Json:
    project = write_case(tmp_path_factory.mktemp("strict") / "project", CODE, MODEL)
    git(project, "init", "-q", "-b", "main")
    commit(project)
    commit(project)
    return strict(project)


def remove_gate(report: Json) -> None:
    del report["gate"]


WRONG: dict[str, Callable[[Json], Any]] = {
    "no option": lambda r: r["run"]["options"].update(gate=False),
    "another scope": lambda r: r.update(scope="local"),
    "no decision": lambda r: r.update(gate=None),
    "a missing decision": remove_gate,
    "only one case": lambda r: r["run"]["options"].update(only="f"),
    "accepted changes": lambda r: r["run"]["options"].update(accept_model_changes=True),
    "a changed folder": lambda r: r["run"].update(dirty=True),
    "an unknown folder": lambda r: r["run"].update(dirty=None),
    "no commit": lambda r: r["run"].update(head=None),
    "an unknown issue": lambda r: r["issues"].append(
        {"code": "stale_checkout", "message": "", "subjects": []}
    ),
    "another exit code": lambda r: r.update(exit_code=3),
    "another action": lambda r: r.update(next_action="review"),
    "another fact": lambda r: r["gate"].update(comparison="changed"),
    "another reason": lambda r: r["gate"]["findings"].pop(),
    "a changed model": lambda r: r["comparison"]["items"][0].update(lost=["a proof"]),
}


@pytest.mark.parametrize("name", WRONG)
def test_a_changed_report(correct: Json, name: str) -> None:
    report = json.loads(json.dumps(correct))
    proofs_in(report)
    WRONG[name](report)
    with pytest.raises(FormError):
        proofs_in(report)


def test_a_changed_folder_needs_a_message(correct: Json) -> None:
    report = json.loads(json.dumps(correct))
    report["run"]["dirty"] = True
    facts = facts_in(report)
    decision = decide(facts)
    end = {"exit_code": decision.exit_code, "next_action": decision.action}
    report |= {"gate": decision_as_data(facts, decision)} | end
    with pytest.raises(FormError, match="does not agree with the issues"):
        proofs_in(report)


def test_the_usual_report_has_no_commit(small: Path) -> None:
    commit(small)
    report = json.loads(pyfv(small, "--base", "HEAD~1", "--format", "json").stdout)
    validate(report)
    assert (report["run"]["head"], report["run"]["dirty"], report["gate"]) == (None,) * 3
    report["run"] |= {"head": checkout_of(small).head, "dirty": False}
    proofs_in(report)  # a runner can add them
    report["gate"] = json.loads(pyfv(small, *STRICT, "--format", "json").stdout)["gate"]
    with pytest.raises(FormError, match="gate needs the option --gate"):
        proofs_in(report)


def test_the_folder_can_be_a_link(small: Path) -> None:
    """The report has one name for a project, also if the command uses another path."""
    os.symlink("project", small.parent / "current")
    commit(small)
    commit(small)
    report = json.loads(pyfv(small.parent / "current", *STRICT, "--format", "json").stdout)
    assert (report["run"]["project"], report["exit_code"]) == ("project", 0)
