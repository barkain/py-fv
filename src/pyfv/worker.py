"""Import a version of the project in a process of its own, and translate it there.

The code of a project can change everything in its process: the search path, the environment, the
current folder, the output, and even the exit code. So the process that decides and prints the
verdict never imports the project. It starts a new process for each version, always in the same
state, and it accepts only a complete answer. The answer contains the goals as text.
"""

import ast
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
from functools import partial
from pathlib import Path
from typing import Any, NoReturn

from pyfv.annotations import function_types, is_record
from pyfv.cli import program
from pyfv.config import (
    PROVE,
    Case,
    ProgramError,
    System,
    import_program,
    read_cases,
    read_systems,
)
from pyfv.git import environment
from pyfv.isolation import Untranslatable, one_proof
from pyfv.limits import limit_resources, run_limited
from pyfv.proving import Translation, fields_of, goals_for, parameters_of, translation_of
from pyfv.snapshot import (
    Snapshot,
    Tree,
    enter,
    file_of,
    fingerprint,
    installed_copies,
    installed_file,
    is_library,
    take,
)
from pyfv.source import Module, function_node, imports, load, package_of
from pyfv.strict_json import decode, encode, read_as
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
    # A text about each file that a model without a proof reads, and that is not in `files`. Only
    # its complete run knows them. Until then, this is None.
    unknown: tuple[str, ...] | None = ()


type Described = dict[str, Specification]

LONGEST_IMPORT = 60  # seconds, for all modules of a project with generated tests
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
    # The path of each value in the result of the model. None if py-fv cannot read its type.
    fields: tuple[tuple[str, ...], ...] | None = None

    def is_program(self, digest: str | None) -> bool:
        """Return True if this is the hash of the present program. No hash is no equal hash."""
        return digest is not None and digest == self.program


@dataclass(frozen=True, slots=True)
class Answer:
    cases: dict[str, Translation]
    identities: dict[str, Identity]
    systems: dict[str, Operators]
    described: Described | str  # a text says why py-fv cannot compare this version


@dataclass(frozen=True, slots=True)
class Failure:
    """The answer if py-fv cannot import the project."""

    error: str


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

    A case without a proof has no translation, because its model can use any Python.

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
                with subprocess.Popen(
                    command,
                    cwd=tree.folder,
                    env=variables,
                    stdin=None if show else subprocess.DEVNULL,
                    stdout=streams,
                    stderr=streams,
                ) as process:
                    status = wait_for(process, seconds_for_import(tree), imported_file(request))
            text = output.read_text(errors="replace")
        # Each one alone is not enough. The program can stop with `os._exit(0)` before the answer,
        # and it can fail after the answer.
        if status != 0 or not answer.exists():
            lines = text.splitlines()
            reason = f": {lines[-1]}" if lines else ""
            raise ProgramError(f"the program stops its process with the exit code {status}{reason}")
        try:
            content = decode(answer.read_bytes())
            is_failure = type(content) is dict and content.keys() == {"error"}
            found: Answer | Failure = read_as(Failure if is_failure else Answer, content)
        except (ValueError, OSError) as error:
            raise ProgramError(f"the answer of the program is not valid: {error}") from error
    if isinstance(found, Failure):
        raise ProgramError(found.error)
    proofs = {name for name, case in cases.items() if PROVE in case.require}
    is_complete = found.cases.keys() == proofs and found.identities.keys() == {*cases}
    if not is_complete or found.systems.keys() != {*systems}:
        raise ProgramError("the worker did not translate all cases and systems")
    return found


def seconds_for_import(tree: Tree) -> int | None:
    """Return the time for the import, if one of the two versions has a case with generated tests.

    This process imports all modules together, and the time of one case can be very short.
    """
    plans = list[int]()
    for version in filter(None, (tree, tree.new)):
        with suppress(ProgramError):  # another part of the check reports it
            cases = read_cases(version.project).values()
            plans += [case.testing.seconds for case in cases if case.testing]
    return max(LONGEST_IMPORT, *plans) if plans else None


def imported_file(request: Path) -> Path:
    """Return the file that shows the end of the import."""
    return request.with_name("imported")


def wait_for(process: subprocess.Popen[bytes], limit: int | None, imported: Path) -> int:
    """Return the exit code. The limit is only for the import, because a proof can need more time.

    The process cannot measure its own time, because the project can change each timer in it.
    """
    try:
        return process.wait(limit)
    except subprocess.TimeoutExpired:
        if imported.exists():
            return process.wait()
        reason = f"the import of the project needs more than {limit} seconds"
        raise ProgramError(reason) from None
    finally:
        process.kill()


def command_for(tree: Tree, module: str, *arguments: str) -> list[str]:
    """Return the command for a new process that can import the project.

    It loads py-fv from the clean path of this process, and then uses the path of the project.
    """
    code = program(module, *arguments, path=sys.path)
    return [sys.executable, *tree.options, "-P", "-B", "-c", code]


# --- The process of the project --------------------------------------------------------------


def main(request: str, answer: str) -> None:
    """Do the work for `run`. The answer comes last, so it is always complete."""
    sys.argv[:] = ["pyfv"]
    tree, cases, systems, compare, seconds = pickle.loads(Path(request).read_bytes())
    if seconds is not None:
        limit_resources(seconds)
    enter(tree)
    try:
        content = answer_for(tree, cases, systems, compare, imported_file(Path(request)))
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


def answer_for(
    tree: Tree, cases: Cases, systems: Systems, compare: bool, imported: Path
) -> dict[str, Any]:
    registered = read_cases(tree.project), read_systems(tree.project)
    process = os.getpid()
    import_program(tree.project, *(registered if compare else (cases, systems)))
    if os.getpid() != process:  # `os.fork` made a second process, and nobody reads its answer
        os._exit(1)
    imported.touch()
    translations, identities = {}, {}
    for name, case in cases.items():
        if PROVE not in case.require:
            identities[name] = asdict(identity_for_tests(case))
            continue
        translation, modules = translate_case(tree, case)
        translations[name] = asdict(translation)
        identities[name] = asdict(identity_of(case, translation, modules))
    operators = {name: asdict(translate_system(tree, system)) for name, system in systems.items()}
    described: dict[str, Any] | str = {}
    try:
        described = describe(tree, *registered) if compare else {}
    except (RuntimeError, OSError, SyntaxError, ValueError) as error:  # for example a ZIP file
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
        fields = result_fields(case.model)
        return Identity(specification, program, parameters, files, functions, fields=fields)
    except Exception as error:
        return Identity(problem=f"py-fv cannot read {case.model}: {reason_for(error)}")


def identity_for_tests(case: Case) -> Identity:
    """Hash all files that the import of the model loads. py-fv does not read their meaning."""
    try:
        modules = [name for name in imported_with(case.model) if not is_from_library(name)]
        files = {name: digest_of(name) for name in modules}
        texts = {name: (digest, package_of(Module(name))) for name, (_, digest) in files.items()}
        return Identity(hash_of([[case.model], texts]), files=files)
    except Exception as error:
        return Identity(problem=f"py-fv cannot read {case.model}: {reason_for(error)}")


def imported_with(reference: str) -> set[str]:
    """Return the module of a function, and all loaded modules that it imports.

    An `import` in a function counts too. Python also runs each package of a module. This cannot
    find each dynamic import, so a generated test also looks at the files that it opens.
    """
    found, left = set[str](), [reference.partition(":")[0]]
    while left:
        name = left.pop()
        if name in found or name not in sys.modules:
            continue
        found.add(name)
        left.append(name.rpartition(".")[0])
        if not is_from_library(name):
            module = Module(name)
            left += imports(ast.walk(module.source.tree), package_of(module))
    return found


def is_from_library(module: str) -> bool:
    path = Module(module).path
    return path is None or is_library(str(path))


def result_fields(reference: str) -> tuple[tuple[str, ...], ...] | None:
    with suppress(Untranslatable, RecursionError), one_proof():
        return tuple(fields_of(function_types(load(reference))["return"]))
    return None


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
    tested = {f"case {name}" for name, case in cases.items() if PROVE not in case.require}
    return {
        name: asdict(
            description_of(tree, references, codes.get(name), is_only_tested=name in tested)
        )
        for name, references in used.items()
    }


def description_of(
    tree: Tree, references: list[str], code: str | None, *, is_only_tested: bool
) -> Specification:
    problem, modules, modules_of_code = None, set[str](), set[str]()
    try:
        with one_proof() as proof:
            modules = proof.modules
            read = partial(problem_of, is_only_tested=is_only_tested)
            problem = next(filter(None, map(read, references)), None)
    except Untranslatable as error:  # the guard stopped a function of the project
        problem = str(error)
    if is_only_tested and problem is None:
        modules = set().union(*map(imported_with, references))
    if code and not is_only_tested:  # its problem is a part of the verdict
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
        unknown=None if is_only_tested else (),
    )


def files_of_code(tree: Tree, modules: set[str]) -> Snapshot:
    """Return the files that the proof reads for the code. The code can use any other file."""
    found: Snapshot = {}
    for name in modules:
        with suppress(RuntimeError):
            found |= take(tree, [name])
    return found


def problem_of(reference: str, *, is_only_tested: bool = False) -> str | None:
    """The comparison is about text. So the text must be the complete meaning of the model.

    For a generated test, all files of the model have this meaning together.
    """
    try:
        if is_only_tested:
            function_node(load(reference))
        else:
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
