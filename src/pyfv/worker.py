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
import traceback
from collections.abc import Iterable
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
from pyfv.snapshot import (
    File,
    Snapshot,
    Tree,
    enter,
    file_of,
    installed_copies,
    installed_file,
    take,
)
from pyfv.solve import Problem
from pyfv.source import Module, load
from pyfv.tla import Operators, operators_of
from pyfv.translate import fresh, rules_of
from pyfv.witness import Parameter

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
    installed: tuple[str, ...] = ()  # models and rules that are not files of the repository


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
                env=tree.environment(environment()),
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
        {name: read_translation(item) for name, item in content["cases"].items()},
        {name: Operators(**with_problems(item)) for name, item in content["systems"].items()},
        described,
    )


def read_translation(content: dict[str, Any]) -> Translation:
    parameters = content["parameters"]
    if parameters is not None:
        parameters = tuple(
            Parameter(**{**item, "limits": tuple(tuple(limit) for limit in item["limits"])})
            for item in parameters
        )
    return Translation(**{**with_problems(content), "parameters": parameters})


def with_problems(content: dict[str, Any]) -> dict[str, Any]:
    return {**content, "problems": tuple(Problem(**item) for item in content["problems"])}


def read_specification(content: dict[str, Any]) -> Specification:
    files, of_code = (
        {name: File(**file) for name, file in content[key].items()}
        for key in ("files", "files_of_code")
    )
    return Specification(
        files, content["problem"], content["code"], of_code, tuple(content["installed"])
    )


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
    for stream in (sys.stdout, sys.stderr):
        with suppress(Exception):  # the project can replace or close it
            stream.flush()
    os._exit(0)  # do not wait for the threads of the project


def answer_for(tree: Tree, cases: Cases, systems: Systems, compare: bool) -> dict[str, Any]:
    registered = read_cases(tree.project), read_systems(tree.project)
    process = os.getpid()
    import_program(tree.project, *(registered if compare else (cases, systems)))
    if os.getpid() != process:  # `os.fork` made a second process, and nobody reads its answer
        os._exit(1)
    translations = {name: asdict(translate_case(tree, case)) for name, case in cases.items()}
    operators = {name: asdict(translate_system(tree, system)) for name, system in systems.items()}
    described: dict[str, Any] | str = {}
    try:
        described = describe(tree, *registered) if compare else {}
    except RuntimeError as error:
        described = str(error)
    return {"cases": translations, "systems": operators, "described": described}


def translate_case(tree: Tree, case: Case) -> Translation:
    try:
        with one_proof() as proof:
            rules = None if case.rules is None else load(case.rules)
            translation = translation_of(load(case.code), load(case.model), rules)
        reject_copies(tree, [case.code], proof.modules)
        return translation
    except Exception as error:
        return Translation(untranslatable=reason_for(error))


def translate_system(tree: Tree, system: System) -> Operators:
    try:
        with one_proof() as proof:
            operators = operators_of(system, load)
        reject_copies(tree, system.operators.values(), proof.modules)
        return operators
    except Exception as error:
        return Operators(untranslatable=reason_for(error))


def reject_copies(tree: Tree, functions: Iterable[str], modules: Iterable[str]) -> None:
    """Stop if Python loads an installed package in place of the code of the project.

    It can be an old version. Then a proof says nothing about the files of the project.
    """
    if tree.new:  # the base version uses the same environment as the checked version
        return
    for reference in functions:
        if file := installed_file(module_of(reference)):
            raise Untranslatable(f"{reference} comes from an installed package: {file}")
    copies = installed_copies(tree.root, tree.tracked | {"pyproject.toml"})
    for module in sorted(modules):
        path = Module(module).path
        if path and path.resolve() in copies:
            raise Untranslatable(f"{module} comes from an installed copy of the project: {path}")


def reason_for(error: Exception) -> str:
    """Describe an error in one case or system. The other ones must keep their verdicts."""
    if isinstance(error, Untranslatable):
        return str(error)
    traceback.print_exception(error)
    return f"py-fv stops with an unexpected {type(error).__name__}: {error}"


def describe(tree: Tree, cases: Cases, systems: Systems) -> dict[str, Any]:
    """Describe each case and each system, for `Specification`."""
    used = {
        f"case {name}": [case.model, *([] if case.rules is None else [case.rules])]
        for name, case in cases.items()
    }
    used |= {f"system {name}": [*system.operators.values()] for name, system in systems.items()}
    codes = {f"case {name}": case.code for name, case in cases.items()}
    return {
        name: asdict(description_of(tree, references, codes.get(name)))
        for name, references in used.items()
    }


def description_of(tree: Tree, references: list[str], code: str | None) -> Specification:
    problem, modules, modules_of_code = None, set[str](), set[str]()
    try:
        with one_proof() as proof:
            modules = proof.modules
            problem = next(filter(None, map(problem_of, references)), None)
    except Untranslatable as error:  # the guard stopped a function of the project
        problem = str(error)
    if code:  # its problem is a part of the verdict
        with suppress(Untranslatable), one_proof() as proof:
            modules_of_code = proof.modules
            problem_of(code)
    file = file_of(tree, module_of(code)) if code else None
    places = {reference: file_of(tree, module_of(reference)) for reference in references}
    outside = {name: file for name, file in places.items() if not file or file.is_installed}
    return Specification(
        take(tree, modules),
        problem=problem,
        code=file.path if file else None,
        files_of_code=files_of_code(tree, modules_of_code),
        installed=tuple(f"{name} in {file and file.path}" for name, file in outside.items()),
    )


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
    except Exception as error:
        return f"py-fv cannot read {reference}: {reason_for(error)}"
    return None


def read_everything(target: Any) -> None:
    """Do the same work as the proof, without the solvers."""
    if is_record(target):
        with one_proof():
            rules_of(target, fresh(target, "value"))
    else:
        goals_for(target, target, None)


def module_of(reference: str) -> str:
    """Return the module that really contains the function. The registration can use another one."""
    try:
        return str(load(reference).__module__)
    except Untranslatable:  # then the check of this case fails too
        return reference.partition(":")[0]
