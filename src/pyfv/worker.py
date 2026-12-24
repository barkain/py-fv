"""Import a version of the project in a process of its own, and translate it there.

The code of a project can change everything in its process: the search path, the environment, the
current folder, the output, and even the exit code. So the process that decides and prints the
verdict never imports the project. It starts a new process for each version, always in the same
state, and it accepts only a complete answer. The answer contains the goals as text.
"""

import json
import os
import pickle
import subprocess
import sys
import tempfile
from contextlib import suppress
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from pyfv.annotations import is_record
from pyfv.cli import program
from pyfv.config import Case, ProgramError, System, import_program, read_cases, read_systems
from pyfv.git import environment
from pyfv.isolation import Untranslatable, one_proof
from pyfv.proving import Translation, goals_for, translation_of
from pyfv.snapshot import Snapshot, Tree, enter, file_of, shown, take
from pyfv.solve import Problem
from pyfv.source import load
from pyfv.tla import Operators, operators_of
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
    files_of_code: Snapshot = field(default_factory=dict)  # also its types and helpers


type Described = dict[str, Specification]


@dataclass(frozen=True, slots=True)
class Answer:
    cases: dict[str, Translation]
    systems: dict[str, Operators]
    described: Described | str  # a text says why py-fv cannot compare this version


def run(tree: Tree, cases: Cases, systems: Systems, *, compare: bool, show: bool = False) -> Answer:
    """Translate cases and systems of a version. Show the output of the project, or hide it.

    `compare` also describes all cases and systems that the version registers.
    """
    tree.folder.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="pyfv-") as directory:
        request, answer, output = (Path(directory, name) for name in ("ask", "answer", "output"))
        request.write_bytes(pickle.dumps((tree, cases, systems, compare)))
        # The worker loads py-fv from the clean path of this process, and then uses the one of
        # the project.
        code = program("worker", str(request), str(answer), path=sys.path)
        command = [sys.executable, *tree.options, "-P", "-B", "-c", code]
        sys.stdout.flush()
        # A pipe would stay open if the project starts a program that continues to run.
        with output.open("wb") as file:
            streams = sys.__stderr__ if show else file  # only py-fv writes to the standard output
            result = subprocess.run(
                command,
                cwd=tree.folder,
                env=environment(),
                stdin=None if show else subprocess.DEVNULL,
                stdout=streams,
                stderr=streams,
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
    if content["cases"].keys() != cases.keys() or content["systems"].keys() != systems.keys():
        raise ProgramError("the worker did not translate all cases and systems")
    described = content["described"]
    if not isinstance(described, str):
        described = {name: read_specification(item) for name, item in described.items()}
    return Answer(
        {name: Translation(**with_problems(item)) for name, item in content["cases"].items()},
        {name: Operators(**with_problems(item)) for name, item in content["systems"].items()},
        described,
    )


def with_problems(content: dict[str, Any]) -> dict[str, Any]:
    return {**content, "problems": tuple(Problem(**item) for item in content["problems"])}


def read_specification(content: dict[str, Any]) -> Specification:
    files, of_code = (
        {name: (path, digest) for name, (path, digest) in content[key].items()}
        for key in ("files", "files_of_code")
    )
    return Specification(files, content["problem"], content["code"], files_of_code=of_code)


# --- The process of the project --------------------------------------------------------------


def main(request: str, answer: str) -> None:
    """Do the work for `run`. The answer comes last, so it is always complete."""
    sys.argv[:] = ["pyfv"]
    tree, cases, systems, compare = pickle.loads(Path(request).read_bytes())
    enter(tree)
    try:
        content = answer_for(tree, cases, systems, compare)
    except ProgramError as error:
        content = {"error": str(error)}
    part = Path(answer).with_suffix(".part")
    part.write_text(json.dumps(content))
    part.replace(answer)


def answer_for(tree: Tree, cases: Cases, systems: Systems, compare: bool) -> dict[str, Any]:
    registered = read_cases(tree.project), read_systems(tree.project)
    process = os.getpid()
    import_program(tree.project, *(registered if compare else (cases, systems)))
    if os.getpid() != process:  # `os.fork` made a second process, and nobody reads its answer
        os._exit(1)
    translations = {name: asdict(translate_case(case)) for name, case in cases.items()}
    operators = {name: asdict(operators_of(system, load)) for name, system in systems.items()}
    described: dict[str, Any] | str = {}
    try:
        described = describe(tree, *registered) if compare else {}
    except RuntimeError as error:
        described = str(error)
    return {"cases": translations, "systems": operators, "described": described}


def translate_case(case: Case) -> Translation:
    try:
        rules = None if case.rules is None else load(case.rules)
        return translation_of(load(case.code), load(case.model), rules)
    except Untranslatable as error:
        return Translation(untranslatable=str(error))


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
        with one_proof() as proof_of_code:
            if name in codes:
                problem_of(codes[name])
        described[name] = {
            "files_of_code": files_of_code(tree, proof_of_code.modules),
            "files": take(tree, proof.modules),
            "problem": problem,
            "code": shown(tree, file) if file else None,
        }
    return described


def files_of_code(tree: Tree, modules: set[str]) -> Snapshot:
    """Return the files that the proof reads for the code. The code can use any other file."""
    found: Snapshot = {}
    for name in modules:
        with suppress(RuntimeError):
            found |= take(tree, [name])
    return found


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
