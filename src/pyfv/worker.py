"""Import a version of the project in a process of its own, and translate it there.

The code of a project can change everything in its process: the search path, the environment, the
current folder, the output, and even the exit code. So the process that decides and prints the
verdict never imports the project. It starts a new process for each version, always in the same
state, and it accepts only a complete answer. The answer contains the goals as text.
"""

import hashlib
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
from typing import Any, NoReturn

from pyfv.annotations import is_record
from pyfv.cli import program
from pyfv.config import Case, ProgramError, System, import_program, read_cases, read_systems
from pyfv.git import environment
from pyfv.isolation import Untranslatable, one_proof
from pyfv.limits import limit_resources, run_limited
from pyfv.proving import Translation, goals_for, parameters_of, translation_of
from pyfv.snapshot import (
    File,
    Snapshot,
    Tree,
    enter,
    file_of,
    fingerprint,
    installed_copies,
    installed_file,
    take,
)
from pyfv.solve import Problem
from pyfv.source import Module, load, package_of
from pyfv.strict_json import decode, encode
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
type Digests = dict[str, tuple[str, str]]  # module -> its file and the hash of its text
type Places = dict[str, tuple[str, str]]  # reference -> the file and the name of the function


@dataclass(frozen=True, slots=True)
class Identity:
    """What a result of a case depends on. An input for one model says nothing about another one.

    A hash is None if py-fv cannot read this part completely.
    """

    specification: str | None = None  # the model, its rules, and each type and helper of both
    program: str | None = None  # everything that the proof reads, so also the code
    parameters: tuple[Parameter, ...] | None = None  # of the model
    files: Digests = field(default_factory=dict)
    functions: Places = field(default_factory=dict)  # the code and the model
    problem: str | None = None  # why there is no hash of the specification


@dataclass(frozen=True, slots=True)
class Answer:
    cases: dict[str, Translation]
    identities: dict[str, Identity]
    systems: dict[str, Operators]
    described: Described | str  # a text says why py-fv cannot compare this version


def run(
    tree: Tree,
    cases: Cases,
    systems: Systems,
    *,
    compare: bool,
    show: bool = False,
    seconds: int | None = None,
) -> Answer:
    """Translate cases and systems of a version. Show the output of the project, or hide it.

    `compare` also describes all cases and systems that the version registers. `seconds` also sets
    the other limits of `--replay`.
    """
    tree.folder.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="pyfv-") as directory:
        request, answer, output = (Path(directory, name) for name in ("ask", "answer", "output"))
        request.write_bytes(pickle.dumps((tree, cases, systems, compare, seconds)))
        command = command_for(tree, "worker", str(request), str(answer))
        variables = tree.environment(environment())
        sys.stdout.flush()
        if seconds is not None:
            status, text = run_limited(command, tree.folder, variables, seconds, show=show)
            if status is None:
                raise ProgramError(
                    f"the import and the translation need more than {seconds} seconds"
                )
        else:
            # A pipe would stay open if the project starts a program that continues to run.
            with output.open("wb") as file:
                streams = sys.__stderr__ if show else file  # only py-fv uses the standard output
                status = subprocess.run(
                    command,
                    cwd=tree.folder,
                    env=variables,
                    stdin=None if show else subprocess.DEVNULL,
                    stdout=streams,
                    stderr=streams,
                    check=False,
                ).returncode
            text = output.read_text(errors="replace")
        # Each one alone is not enough. The program can stop with `os._exit(0)` before the answer,
        # and it can fail after the answer.
        if status != 0 or not answer.exists():
            lines = text.splitlines()
            reason = f": {lines[-1]}" if lines else ""
            raise ProgramError(f"the program stops its process with the exit code {status}{reason}")
        try:
            content = decode(answer.read_bytes())
        except ValueError as error:
            raise ProgramError(f"the answer of the program is not valid: {error}") from error
    if "error" in content:
        raise ProgramError(content["error"])
    expected = {"cases": {*cases}, "identities": {*cases}, "systems": {*systems}}
    if any(content[kind].keys() != names for kind, names in expected.items()):
        raise ProgramError("the worker did not translate all cases and systems")
    described = content["described"]
    if not isinstance(described, str):
        described = {name: read_specification(item) for name, item in described.items()}
    return Answer(
        {name: read_translation(item) for name, item in content["cases"].items()},
        {name: read_identity(item) for name, item in content["identities"].items()},
        {name: Operators(**with_problems(item)) for name, item in content["systems"].items()},
        described,
    )


def command_for(tree: Tree, module: str, *arguments: str) -> list[str]:
    """Return the command for a new process that can import the project.

    It loads py-fv from the clean path of this process, and then uses the path of the project.
    """
    code = program(module, *arguments, path=sys.path)
    return [sys.executable, *tree.options, "-P", "-B", "-c", code]


def read_translation(content: dict[str, Any]) -> Translation:
    texts = {key: tuple(content[key]) for key in ("texts", "shared")}  # JSON has only lists
    parameters = read_parameters(content["parameters"])
    return Translation(**{**with_problems(content), **texts, "parameters": parameters})


def read_identity(content: dict[str, Any]) -> Identity:
    pairs = {
        key: {name: (first, second) for name, (first, second) in content[key].items()}
        for key in ("files", "functions")
    }
    parameters = read_parameters(content["parameters"])
    return Identity(**{**content, **pairs, "parameters": parameters})


def read_parameters(items: list[dict[str, Any]] | None) -> tuple[Parameter, ...] | None:
    if items is None:
        return None
    return tuple(
        Parameter(**{**item, "limits": tuple(tuple(limit) for limit in item["limits"])})
        for item in items
    )


def with_problems(content: dict[str, Any]) -> dict[str, Any]:
    problems = tuple(Problem(**{**p, "path": tuple(p["path"])}) for p in content["problems"])
    return {**content, "problems": problems}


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
    tree, cases, systems, compare, seconds = pickle.loads(Path(request).read_bytes())
    if seconds is not None:
        limit_resources(seconds)
    enter(tree)
    try:
        content = answer_for(tree, cases, systems, compare)
    except ProgramError as error:
        content = {"error": str(error)}
    finish(answer, content)


def finish(answer: str, content: dict[str, Any]) -> NoReturn:
    """Write the answer and stop. A reader never finds a part of an answer."""
    part = Path(answer).with_suffix(".part")
    part.write_bytes(encode(content))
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
    translations, identities = {}, {}
    for name, case in cases.items():
        translation, modules = translate_case(tree, case)
        translations[name] = asdict(translation)
        identities[name] = asdict(identity_of(case, translation, modules))
    operators = {name: asdict(translate_system(tree, system)) for name, system in systems.items()}
    described: dict[str, Any] | str = {}
    try:
        described = describe(tree, *registered) if compare else {}
    except RuntimeError as error:
        described = str(error)
    return {
        "cases": translations,
        "identities": identities,
        "systems": operators,
        "described": described,
    }


def translate_case(tree: Tree, case: Case) -> tuple[Translation, set[str]]:
    """Return the translation, and all modules that py-fv read for it."""
    modules = set[str]()
    try:
        with one_proof() as proof:
            modules = proof.modules
            rules = None if case.rules is None else load(case.rules)
            translation = translation_of(load(case.code), load(case.model), rules)
        reject_copies(tree, [case.code], modules)
        return translation, modules
    except Exception as error:
        return Translation(untranslatable=reason_for(error)), modules


def identity_of(case: Case, translation: Translation, modules: set[str]) -> Identity:
    """Hash the text that py-fv read. A problem here must not change the verdict about the case."""
    references = [case.model, *([] if case.rules is None else [case.rules])]
    try:
        with one_proof() as proof:
            for reference in references:
                read_everything(load(reference))
            parameters = parameters_of(load(case.model))
        files = {name: digest_of(name) for name in proof.modules | modules}
        # The folders are different on another computer, so hash only names and texts. The package
        # belongs to the text, because each relative import starts there.
        texts = {name: (digest, package_of(Module(name))) for name, (_, digest) in files.items()}
        specification = hash_of([references, {name: texts[name] for name in proof.modules}])
        is_complete = translation.untranslatable is None
        program = hash_of([case.code, *references, texts]) if is_complete else None
        functions = {name: place for name in (case.code, case.model) if (place := place_of(name))}
        return Identity(specification, program, parameters, files, functions)
    except Exception as error:
        return Identity(problem=f"py-fv cannot read {case.model}: {reason_for(error)}")


def place_of(reference: str) -> tuple[str, str] | None:
    """Return the file and the name of a function. The registration can use another module."""
    with suppress(Untranslatable):
        function = load(reference)
        if path := Module(function.__module__).path:
            return str(path.resolve()), str(function.__name__)
    return None


def digest_of(module: str) -> tuple[str, str]:
    path = Module(module).path
    if path is None:  # a part of the interpreter. The code can use it, but py-fv cannot read it
        return "", ""
    return str(path.resolve()), fingerprint(path.read_bytes(), is_python=path.suffix == ".py")


def hash_of(content: Any) -> str:
    return hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()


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
