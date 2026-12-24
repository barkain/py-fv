"""Import a version of the project in a process of its own, and check or describe it there.

The code of a project can change everything in its process: the search path, the environment, the
current folder, and even the exit code. So the process that compares two versions and prints the
verdict never imports the project. It starts a new process for each version, always in the same
state, and it accepts only a complete answer.
"""

import json
import os
import pickle
import subprocess
import sys
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from pyfv.annotations import is_record
from pyfv.config import Case, ProgramError, System, import_program, read_cases, read_systems
from pyfv.git import environment
from pyfv.isolation import Untranslatable, one_proof
from pyfv.prove import Report, goals_for, prove
from pyfv.snapshot import Snapshot, Tree, enter, file_of, shown, take
from pyfv.source import load
from pyfv.tla import ToolsError, check_system
from pyfv.translate import fresh, rules_of

type Cases = dict[str, Case]
type Systems = dict[str, System]


# --- The process of the checker --------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Specification:
    """The Python files of one case or system."""

    files: Snapshot
    problem: str | None = None  # why py-fv cannot read the model
    code: str | None = None  # the file of the production function


type Described = dict[str, Specification]


@dataclass(frozen=True, slots=True)
class Answer:
    passed: bool
    described: Described | str  # a text says why py-fv cannot compare this version
    output: list[str]


def run(
    tree: Tree, cases: Cases, systems: Systems, *, tla: bool, compare: bool, show: bool = False
) -> Answer:
    """Check cases and systems of a version. Show the output, or return it.

    `compare` also describes all cases and systems that the version registers.
    """
    tree.folder.mkdir(parents=True, exist_ok=True)
    options = subprocess._args_from_interpreter_flags()  # type: ignore[attr-defined]
    # Import py-fv first, because it can be a part of the checked version.
    code = f"import sys; sys.path[:] = {sys.path!r}; from pyfv.worker import work; work()"
    with tempfile.TemporaryDirectory(prefix="pyfv-") as directory:
        request, answer, output = (Path(directory, name) for name in ("ask", "answer", "output"))
        request.write_bytes(pickle.dumps((tree, cases, systems, tla, compare)))
        command = [sys.executable, *options, "-P", "-B", "-c", code, str(request), str(answer)]
        sys.stdout.flush()
        # A pipe would stay open if the project starts a program that continues to run.
        with output.open("wb") as file:
            result = subprocess.run(
                command,
                cwd=tree.folder,
                env=environment(),
                stdin=None if show else subprocess.DEVNULL,
                stdout=None if show else file,
                stderr=None if show else file,
                check=False,
            )
        lines = output.read_text(errors="replace").splitlines()
        if not answer.exists():  # the exit code can be 0, for example after `os._exit(0)`
            reason = f": {lines[-1]}" if lines else ""
            raise ProgramError(
                f"the program stops its process with the exit code {result.returncode}{reason}"
            )
        content = json.loads(answer.read_text())
    if "error" in content:
        raise ProgramError(content["error"])
    described = content["described"]
    if not isinstance(described, str):
        described = {name: read_specification(item) for name, item in described.items()}
    return Answer(content["passed"], described, lines)


def read_specification(content: dict[str, Any]) -> Specification:
    files = {name: (path, digest) for name, (path, digest) in content["files"].items()}
    return Specification(files, content["problem"], content["code"])


# --- The process of the project --------------------------------------------------------------


def work() -> None:
    """Do the work for `run`. The answer comes last, so it is always complete."""
    request, answer = (Path(argument) for argument in sys.argv[1:])
    sys.argv[:] = ["pyfv"]
    tree, cases, systems, tla, compare = pickle.loads(request.read_bytes())
    enter(tree)
    try:
        content = check(tree, cases, systems, tla, compare)
    except ProgramError as error:
        content = {"error": str(error)}
    sys.stdout.flush()
    part = answer.with_suffix(".part")
    part.write_text(json.dumps(content))
    part.replace(answer)


def check(tree: Tree, cases: Cases, systems: Systems, tla: bool, compare: bool) -> dict[str, Any]:
    registered = read_cases(tree.project), read_systems(tree.project)
    process = os.getpid()
    import_program(tree.project, *(registered if compare else (cases, systems)))
    if os.getpid() != process:  # `os.fork` made a second process, and nobody reads its answer
        os._exit(1)
    passed, without_value = True, list[str]()
    for name, case in cases.items():
        report = check_case(case)
        show_report(name, report)
        passed &= report.ok
        without_value += [name] if report.depends_on_code else []
    for name, system in systems.items():
        if not tla:
            print(f"{name}: NOT CHECKED (use --tla)")
            continue
        try:
            result = check_system(tree.project, system, load)
        except ToolsError as error:
            raise ProgramError(f"Cannot check {name}: {error}") from error
        print(f"{name}: {result.summary}")
        for line in result.details:
            print(f"  {line}")
        passed &= result.ok
    if without_value:
        names = ", ".join(without_value)
        raise ProgramError(f"A model must not use the function that it checks: {names}")
    described: dict[str, Any] | str = {}
    try:
        described = describe(tree, *registered) if compare else {}
    except RuntimeError as error:
        described = str(error)
    return {"passed": passed, "described": described}


def check_case(case: Case) -> Report:
    try:
        code, model = load(case.code), load(case.model)
        report = prove(code, model, None if case.rules is None else load(case.rules))
    except Untranslatable as error:
        return Report((), str(error))
    name = f"{code.__module__}.{code.__name__}"
    return replace(report, depends_on_code=name) if name in report.shared else report


def show_report(name: str, report: Report) -> None:
    if report.untranslatable:
        print(f"{name}: NOT TRANSLATABLE\n  {report.untranslatable}")
        return
    if name_of_code := report.depends_on_code:
        print(f"{name}: NOT CHECKED\n  the model uses {name_of_code}, so nothing checks it")
        return
    proved = len(report.checks) - len(report.failures)
    print(f"{name}: {'PROVED' if report.ok else 'FAILED'} ({proved}/{len(report.checks)} goals)")
    if report.shared:
        print(f"  Not compared, because both sides use it: {', '.join(report.shared)}")
    seen: set[tuple[str, str]] = set()
    for item in report.failures:
        if (item.name, item.where) in seen:
            continue
        seen.add((item.name, item.where))
        place = f" [{item.where}]" if item.where else ""
        answers = ", ".join(f"{solver}: {answer}" for solver, answer in item.answers.items())
        print(f"  {item.status}: {item.name}{place} ({answers})")
        if item.example:
            print("    " + ", ".join(f"{k}={v}" for k, v in item.example.items()))
    if any(key.startswith("total ") for c in report.failures for key in c.example):
        print(
            "  Note: `total` values describe an unfinished loop. Real inputs may never reach them."
        )


def describe(tree: Tree, cases: Cases, systems: Systems) -> dict[str, Any]:
    """Describe each case and each system, for `Specification`."""
    used = {
        f"case {name}": [case.model, *([] if case.rules is None else [case.rules])]
        for name, case in cases.items()
    }
    used |= {f"system {name}": [*system.operators.values()] for name, system in systems.items()}
    codes = {f"case {name}": case.code for name, case in cases.items()}
    described = {}
    for name, references in used.items():
        with one_proof() as proof:
            problem = next(filter(None, map(problem_of, references)), None)
        file = file_of(tree, code_module(codes[name])) if name in codes else None
        described[name] = {
            "files": take(tree, proof.modules),
            "problem": problem,
            "code": shown(tree, file) if file else None,
        }
    return described


def problem_of(reference: str) -> str | None:
    """The comparison is about text. So the text must be the complete meaning of the model."""
    try:
        read_everything(load(reference))
    except Untranslatable as error:
        return f"py-fv cannot read {reference}: {error}"
    return None


def read_everything(target: Any) -> None:
    """Do the same work as the proof, without the solvers."""
    if is_record(target):
        with one_proof():
            rules_of(target, fresh(target, "value"))
    else:
        goals_for(target, target, None)


def code_module(reference: str) -> str:
    """Return the module that really contains the function. The registration can use another one."""
    try:
        return str(load(reference).__module__)
    except Untranslatable:  # then the check of this case fails too
        return reference.partition(":")[0]
