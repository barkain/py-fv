"""Import a version of the project in a process of its own, and translate it there.

The code of a project can change everything in its process: the search path, the environment, the
current folder, the output, and even the exit code. So the process that decides and prints the
verdict never imports the project. It starts a new process for each version, always in the same
state, and it accepts only a complete answer. The answer contains the goals as text.

The import of a project can depend on its process. For example, the project uses another file if a
module is not loaded yet, or if a variable of the environment is set. So for a verdict, two
processes translate the project. The first one has the settings of py-fv, and it loads py-fv before
the project. The second one is exactly the Python of the caller, and it loads py-fv after the
project. Both answers must be equal.

Both processes import all modules, and one of them can change what another one means. So there is
also a new Python for each side of a case. It imports only the module of the code, or only the ones
of the model. This side must have the same meaning there. Then the proof is about the program and
the model as they are alone.
"""

import hashlib
import json
import marshal
import os
import pickle
import subprocess
import sys
import tempfile
import traceback
from collections.abc import Callable, Iterable
from contextlib import suppress
from dataclasses import asdict, dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn

from pyfv import plain
from pyfv.annotations import function_types, is_record
from pyfv.cli import program
from pyfv.config import (
    PROVE,
    Case,
    ProgramError,
    System,
    import_problem,
    import_program,
    read_cases,
    read_systems,
)
from pyfv.dependencies import imported_with, is_from_library, uses_outside
from pyfv.git import environment
from pyfv.isolation import Untranslatable, one_proof
from pyfv.limits import limit_resources, limits_for, run_limited
from pyfv.permits import Permitted, permitted_by
from pyfv.plain import Changes, Entries, Run, compile_each_source, flush
from pyfv.proving import Translation, fields_of, goals_for, parameters_of, translation_of
from pyfv.snapshot import (
    Snapshot,
    Tree,
    enter,
    file_of,
    fingerprint,
    installed_copies,
    installed_file,
    take,
)
from pyfv.source import Module, function_node, load, package_of
from pyfv.strict_json import decode, encode, read_as
from pyfv.tla import Operators, operators_of
from pyfv.translate import fresh, own_texts, rules_of
from pyfv.witness import Parameter

if TYPE_CHECKING:
    from concurrent.futures import Future

type Cases = dict[str, Case]
type Systems = dict[str, System]
type Registered = tuple[Cases, Systems]


# --- The process of the checker --------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Specification:
    """The Python files of one case or system."""

    files: Snapshot
    problem: str | None = None  # why py-fv cannot read the model
    code: str | None = None  # the file of the production function
    files_of_code: Snapshot = field(default_factory=dict)  # also its types and helpers
    installed: tuple[str, ...] = ()  # models and rules that are not files of the repository
    outside: tuple[str, ...] = ()  # what a model without a proof uses, and what is not in `files`
    permitted: Permitted | None = None  # the inputs of the model. None if py-fv cannot read them


type Described = dict[str, Specification]

DEPENDS = "the import of the project does something else in a new Python"
LONGEST_IMPORT = 300  # seconds, for all modules of a project together
RUNNING = set[subprocess.Popen[bytes]]()  # the processes that other threads wait for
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
    refused: dict[str, str] = field(default_factory=dict)  # why a function must not run
    problem: str | None = None  # why there is no hash of the specification
    # The path of each value in the result of the model. None if py-fv cannot read its type.
    fields: tuple[tuple[str, ...], ...] | None = None

    def is_program(self, digest: str | None) -> bool:
        """Return True if this is the hash of the present program. No hash is no equal hash."""
        return digest is not None and digest == self.program


@dataclass(frozen=True, slots=True)
class Side:
    """One function of a case or of a system. A new Python imports only its modules."""

    owner: str  # for example `case billing`
    modules: tuple[str, ...]
    content: Case | System  # with this function in each place
    is_code: bool


@dataclass(frozen=True, slots=True)
class Meaning:
    """Everything that a proof reads for one side."""

    digest: str | None = None  # of the goals which compare the function with itself
    files: Digests = field(default_factory=dict)
    problem: str | None = None  # why there is no meaning


type Meanings = dict[str, Meaning]  # name of the side -> its meaning


@dataclass(frozen=True, slots=True)
class Answer:
    cases: dict[str, Translation]
    identities: dict[str, Identity]
    systems: dict[str, Operators]
    meanings: dict[str, Meaning]
    described: Described | str  # a text says why py-fv cannot compare this version


@dataclass(frozen=True, slots=True)
class Failure:
    """The answer if py-fv cannot import the project."""

    error: str
    is_change: bool


class ImportChanges(ProgramError):
    """The import changes something outside of its process, so each process can be different."""


class ImportFails(ProgramError):
    """There is an error, but the import changed nothing that py-fv can see."""


def run(
    tree: Tree,
    cases: Cases,
    systems: Systems,
    *,
    compare: bool,
    show: bool = False,
    seconds: int | None = None,
    before_code: Callable[[], None] = lambda: None,
) -> Answer:
    """Translate cases and systems of a version. Show the output of the project, or hide it.

    A case without a proof has no translation, because its model can use any Python.

    `compare` also describes all cases and systems that the version registers. `seconds` also sets
    the other limits of `--replay`. `before_code` is more work that must happen before any
    production code runs.

    There is no answer if the import changes something outside of its process.
    """
    work = partial(translate_all, tree, cases, systems, before_code, compare=compare)
    return with_same_entries(tree, partial(work, show=show, seconds=seconds))


def with_same_entries[T](tree: Tree, work: Callable[[], T]) -> T:
    """Do the work of some workers. Stop if the version then has other files."""
    entries = Entries(str(tree.root))
    try:
        found = work()
    except ImportChanges:
        raise
    except ProgramError as error:
        raise with_changes(error, entries.problem()) from error
    if changed := entries.problem():
        raise ImportChanges(changed)
    return found


def read_models(tree: Tree, cases: Cases, systems: Systems) -> Described | str:
    """Describe the specifications of the base version.

    This imports only the models, their rules and the operators, and no production code.
    """
    models = {name: replace(case, code=case.model) for name, case in cases.items()}
    asked = pickle.dumps((tree, {}, {}, {}, (models, systems), None))
    command = partial(command_for, tree, "worker")
    work = partial(translate, tree, asked, command, variables_of(tree))
    return with_same_entries(tree, work).described


def translate_all(
    tree: Tree,
    cases: Cases,
    systems: Systems,
    before_code: Callable[[], None],
    *,
    compare: bool,
    show: bool,
    seconds: int | None,
) -> Answer:
    """Start all workers of `run`, and compare their answers.

    The workers with only a model or its rules come first. Production code runs after them, so it
    cannot change what they find, in whatever way.
    """
    sides = sides_of(cases, systems)
    models: dict[tuple[str, ...], dict[str, Side]] = {}
    codes: dict[tuple[str, ...], dict[str, Side]] = {}
    for name, side in sides.items():
        (codes if side.is_code else models).setdefault(side.modules, {})[name] = side
    described = (read_cases(tree.project), read_systems(tree.project)) if compare else None
    asked = pickle.dumps((tree, cases, systems, sides, described, seconds))
    command = partial(command_for, tree, "worker")
    # Only the checker needs this. In a worker, its modules could hide a file of the project.
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(os.cpu_count()) as pool:

        def start(groups: dict[tuple[str, ...], dict[str, Side]]) -> "list[Future[Meanings]]":
            return [pool.submit(meanings_alone, tree, part, seconds) for part in groups.values()]

        try:
            alone = start(models)
            reject_errors(alone)
            before_code()
            variables = variables_of(tree)
            first = pool.submit(
                translate, tree, asked, command, variables, show=show, seconds=seconds
            )
            if not (cases or systems):  # then there is no verdict
                return first.result()
            second = pool.submit(translate_together, tree, cases, systems, seconds)
            alone += start(codes)
            reject_errors([first, second, *alone])
        finally:  # a signal can stop this, for example SIGTERM
            pool.shutdown(wait=False, cancel_futures=True)
            for process in [*RUNNING]:
                process.kill()
    found = first.result()
    proofs = {name for name, case in cases.items() if PROVE in case.require}
    is_complete = found.cases.keys() == proofs and found.identities.keys() == {*cases}
    if not is_complete or found.systems.keys() != {*systems} or found.meanings.keys() != {*sides}:
        raise ProgramError("the worker did not translate all cases and systems")
    meanings = {name: meaning for job in alone for name, meaning in job.result().items()}
    reasons = differences(found, second.result()) | other_meanings(found, sides, meanings)
    return without(found, reasons)


def reject_errors(jobs: "Iterable[Future[Any]]") -> None:
    """Wait for all jobs. After a change, each other process can have an error too."""
    errors = [error for job in jobs if (error := job.exception())]
    if errors:
        raise min(errors, key=lambda error: not isinstance(error, ImportChanges))


def sides_of(cases: Cases, systems: Systems) -> dict[str, Side]:
    """Return each function that needs a new Python of its own.

    In a generated test, the first run of a function is already such a process.
    """
    found: dict[str, Side] = {}
    proofs = {name: case for name, case in cases.items() if PROVE in case.require}
    for name, case in proofs.items():
        model = replace(case, code=case.model)
        parts = {"code": replace(case, model=case.code, rules=None)}
        parts["model"] = replace(model, rules=None)
        if case.rules:
            parts["rules"] = model
        for part, content in parts.items():
            modules = modules_of({name: content}, {})
            found[f"case {name}: {part}"] = Side(f"case {name}", modules, content, part == "code")
    for name, system in systems.items():
        for operator, reference in system.operators.items():
            one = replace(system, operators={operator: reference})
            owner = f"system {name}"
            found[f"{owner}: {operator}"] = Side(owner, modules_of({}, {name: one}), one, False)
    return found


def translate_plain(
    tree: Tree,
    modules: tuple[str, ...],
    cases: Cases,
    systems: Systems,
    sides: dict[str, Side],
    seconds: int | None,
) -> Answer:
    """Do the work in exactly the Python of the caller. It imports only these modules."""
    content = pickle.dumps((tree, cases, systems, sides))
    asked = plain_request(
        tree, "pyfv.worker", content, seconds, is_alone=True, modules=[*modules], function=None
    )
    command = partial(plain_command, tree, is_alone=True)
    return translate(tree, asked, command, variables_of(tree, is_alone=True), seconds=seconds)


def translate_together(tree: Tree, cases: Cases, systems: Systems, seconds: int | None) -> Answer:
    try:
        return translate_plain(tree, modules_of(cases, systems), cases, systems, {}, seconds)
    except ImportChanges:
        raise
    except ProgramError as error:
        raise ProgramError(f"In a new Python without py-fv: {error}") from error


def meanings_alone(tree: Tree, sides: dict[str, Side], seconds: int | None) -> Meanings:
    """Return the meaning of sides with the same modules, in a new Python without other modules."""
    [modules] = {side.modules for side in sides.values()}
    try:
        return translate_plain(tree, modules, {}, {}, sides, seconds).meanings
    except ImportChanges:
        raise
    except ProgramError as error:
        return dict.fromkeys(sides, Meaning(problem=str(error)))


def modules_of(cases: Cases, systems: Systems) -> tuple[str, ...]:
    found = [reference for case in cases.values() for reference in case.references]
    found += [reference for system in systems.values() for reference in system.operators.values()]
    return tuple(dict.fromkeys(reference.partition(":")[0] for reference in found))


def differences(first: Answer, second: Answer) -> dict[str, str]:
    """Return a reason for each case and each system that depends on the process."""
    reasons = {}
    for name, identity in first.identities.items():
        is_same_case = second.cases.get(name) == first.cases.get(name)
        if not is_same_case or second.identities.get(name) != identity:
            reasons[f"case {name}"] = DEPENDS
    for name, operators in first.systems.items():
        if second.systems.get(name) != operators:
            reasons[f"system {name}"] = DEPENDS
    return reasons


def other_meanings(
    first: Answer, sides: dict[str, Side], alone: dict[str, Meaning]
) -> dict[str, str]:
    """Return a reason for each owner of a side that depends on the modules of other sides."""
    reasons: dict[str, str] = {}
    for name, side in sides.items():
        own, other = first.meanings[name], alone.get(name, Meaning())
        if own != other:
            files = sorted(other.files.items() - own.files.items())
            parts = [f"{DEPENDS} that only imports {', '.join(side.modules)}"]
            parts += [other.problem] if other.problem else []
            parts += [f"{module} is then {file}" for module, (file, _) in files]
            reasons.setdefault(side.owner, "; ".join(parts))
    return reasons


def without(answer: Answer, reasons: dict[str, str]) -> Answer:
    """Replace each result with the reason why there is none. The files stay known.

    A case that already has a reason keeps it.
    """
    cases, identities, systems = {**answer.cases}, {**answer.identities}, {**answer.systems}
    for name, identity in answer.identities.items():
        if reason := reasons.get(f"case {name}"):
            identities[name] = Identity(files=identity.files, problem=reason)
            if name in cases and cases[name].untranslatable is None:
                cases[name] = Translation(untranslatable=reason)
    for name in systems:
        if reason := reasons.get(f"system {name}"):
            systems[name] = Operators(untranslatable=reason)
    return replace(answer, cases=cases, identities=identities, systems=systems)


def translate(
    tree: Tree,
    asked: bytes,
    command_of: Callable[[str, str], list[str]],
    variables: dict[str, str],
    *,
    show: bool = False,
    seconds: int | None = None,
) -> Answer:
    """Do the work of `run` in one process."""
    tree.folder.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="pyfv-") as directory:
        request, answer, output = (Path(directory, name) for name in ("ask", "answer", "output"))
        request.write_bytes(asked)
        command = command_of(str(request), str(answer))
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
                    RUNNING.add(process)
                    status = wait_for(process, imported_file(request))
            text = output.read_text(errors="replace")
        # Each one alone is not enough. The program can stop with `os._exit(0)` before the answer,
        # and it can fail after the answer.
        if status != 0 or not answer.exists():
            lines = text.splitlines()
            reason = f": {lines[-1]}" if lines else ""
            raise ProgramError(f"the program stops its process with the exit code {status}{reason}")
        try:
            content = decode(answer.read_bytes())
            is_failure = type(content) is dict and "error" in content
            found: Answer | Failure = read_as(Failure if is_failure else Answer, content)
        except (ValueError, OSError) as error:
            raise ProgramError(f"the answer of the program is not valid: {error}") from error
    if isinstance(found, Failure):
        raise (ImportChanges if found.is_change else ImportFails)(found.error)
    return found


def imported_file(request: Path) -> Path:
    """Return the file that shows the end of the import."""
    return request.with_name("imported")


def wait_for(process: subprocess.Popen[bytes], imported: Path) -> int:
    """Return the exit code. The limit is only for the import, because a proof can need more time.

    The process cannot measure its own time, because the project can change each timer in it.
    """
    try:
        return process.wait(LONGEST_IMPORT)
    except subprocess.TimeoutExpired:
        if imported.exists():
            return process.wait()
        reason = f"the import of the project needs more than {LONGEST_IMPORT} seconds"
        raise ProgramError(reason) from None
    finally:
        process.kill()
        RUNNING.discard(process)


def command_for(tree: Tree, module: str, *arguments: str) -> list[str]:
    """Return the command for a new process that can import the project.

    It loads py-fv from the clean path of this process, and then uses the path of the project.
    """
    code = program(module, *arguments, path=sys.path)
    return [sys.executable, *tree.options, "-P", "-B", "-c", code]


def plain_command(tree: Tree, request: str, answer: str, *, is_alone: bool) -> list[str]:
    """Return the command for `plain.py`. A process alone has exactly the options of the caller."""
    options = [*tree.options, *([] if is_alone else ["-P", "-B"])]
    return [sys.executable, *options, plain.__file__, request, answer]


def variables_of(tree: Tree, *, is_alone: bool = False) -> dict[str, str]:
    """Return the environment. A process alone has exactly the variables of the caller."""
    return tree.environment({**os.environ} if is_alone else environment())


def plain_request(
    tree: Tree, check: str, content: bytes, seconds: int | None, **asked: Any
) -> bytes:
    """Return everything that `plain.py` needs before it loads py-fv.

    `check` is the module of py-fv that then uses the content.
    """
    limits = {} if seconds is None else limits_for(seconds)
    paths = {"own_path": [*sys.path], "path": [*tree.search_path], "copy": tree.parts_of_copy}
    fixed = {"root": str(tree.root), "limits": limits, "check": check, "content": content}
    return marshal.dumps({**paths, **fixed, **asked})


# --- The process of the project --------------------------------------------------------------


def main(request: str, answer: str) -> None:
    """Do the work for `run`. The answer comes last, so it is always complete."""
    sys.argv[:] = ["pyfv"]
    tree, cases, systems, sides, described, seconds = pickle.loads(Path(request).read_bytes())
    if seconds is not None:
        limit_resources(seconds)
    compile_each_source()
    enter(tree)
    changes = Changes(str(tree.root), request)
    try:
        needed = described or (cases, systems)
        import_unchanged(changes, partial(import_program, tree.project, *needed))
        content = answer_for(tree, cases, systems, sides, imported_file(Path(request)))
    except ProgramError as error:
        fail(answer, error)
    try:
        found = describe(tree, *described) if described else {}
        text: dict[str, Any] | str = {name: asdict(each) for name, each in found.items()}
    except (RuntimeError, OSError, SyntaxError, ValueError) as error:  # for example a ZIP file
        text = str(error)
    finish(answer, content | {"described": text}, changes)


def check(run: Run, content: bytes, request: str, answer: str) -> NoReturn:
    """Do the same work after `plain.py` imported the project."""
    tree, cases, systems, sides = pickle.loads(content)
    if run.module is not None and run.error is not None:
        traceback.print_exception(run.error)
    if problem := problem_of_import(run):
        fail(answer, problem)
    found = answer_for(tree, cases, systems, sides, imported_file(Path(request)))
    finish(answer, found | {"described": {}}, run.changes)


def import_unchanged[T](changes: Changes, work: Callable[[], T]) -> T:
    """Import the project. Stop if this changes something outside of this process."""
    process = os.getpid()
    try:
        found = work()
    except ProgramError as error:
        raise with_changes(error, changes.problem()) from error
    finally:
        if os.getpid() != process:  # `os.fork` made a second process, and nobody reads its answer
            os._exit(1)
    if changed := changes.problem():
        raise ImportChanges(changed)
    return found


def problem_of_import(run: Run) -> ProgramError | None:
    """Return the reason why the import by `plain.py` has no meaning."""
    if run.module is not None and run.error is not None:
        return with_changes(import_problem(run.module, run.error), run.changed)
    return ImportChanges(run.changed) if run.changed else None


def with_changes(error: ProgramError, changed: str | None) -> ProgramError:
    """A change can be the reason for the error, but perhaps there are two problems."""
    return ImportChanges(f"{error}. Also, {changed}") if changed else error


def fail(answer: str, error: ProgramError) -> NoReturn:
    finish(answer, asdict(Failure(str(error), isinstance(error, ImportChanges))))


def finish(answer: str, content: dict[str, Any], changes: Changes | None = None) -> NoReturn:
    """Write the answer and stop. A reader never finds a part of an answer."""
    flush()  # `os._exit` does not do this
    if changes and (changed := changes.problem()):  # a thread of the project did this
        content = asdict(Failure(changed, is_change=True))
    part = Path(answer).with_suffix(".part")
    part.write_bytes(encode(content))
    part.replace(answer)
    os._exit(0)  # do not wait for the threads of the project


def answer_for(
    tree: Tree, cases: Cases, systems: Systems, sides: dict[str, Side], imported: Path
) -> dict[str, Any]:
    """Translate the project after its import."""
    imported.touch()
    translations, identities = {}, {}
    for name, case in cases.items():
        if PROVE not in case.require:
            identities[name] = asdict(identity_for_tests(tree, case))
            continue
        translation, modules = translate_case(tree, case)
        translations[name] = asdict(translation)
        identities[name] = asdict(identity_of(case, translation, modules))
    operators = {name: asdict(translate_system(tree, system)) for name, system in systems.items()}
    meanings = {name: asdict(meaning_of(tree, side.content)) for name, side in sides.items()}
    return {
        "cases": translations,
        "identities": identities,
        "systems": operators,
        "meanings": meanings,
    }


def meaning_of(tree: Tree, content: Case | System) -> Meaning:
    with own_texts():
        if isinstance(content, System):
            return Meaning(hash_of(asdict(translate_system(tree, content))))
        translation, modules = translate_case(tree, content)
        return Meaning(hash_of(asdict(translation)), {name: file_in(name) for name in modules})


def file_in(module: str) -> tuple[str, str]:
    """Return the file of a module and the hash of its bytes.

    `digest_of` cannot read each file, for example in a zip file. Here, this is not an error.
    """
    path = Module(module).path
    content = path.read_bytes() if path and path.is_file() else b""
    return str(path or ""), hashlib.sha256(content).hexdigest()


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
        refused = refused_in(case)
        return Identity(
            specification, program, parameters, files, functions, refused, fields=fields
        )
    except Exception as error:
        return Identity(problem=f"py-fv cannot read {case.model}: {reason_for(error)}")


def identity_for_tests(tree: Tree, case: Case) -> Identity:
    """Hash all files that the import of the model loads. py-fv does not read their meaning."""
    try:
        modules = imported_with(tree, case.model)
        files = {name: digest_of(name) for name in modules if not is_from_library(tree, name)}
        texts = {name: (digest, package_of(Module(name))) for name, (_, digest) in files.items()}
        return Identity(hash_of([[case.model], texts]), files=files)
    except Exception as error:
        return Identity(problem=f"py-fv cannot read {case.model}: {reason_for(error)}")


def refused_in(case: Case) -> dict[str, str]:
    """Return each function that must not run, because its text is not all that Python does."""
    refused = {}
    for name in (case.code, case.model):
        try:
            with one_proof():
                function_node(load(name))
        except Untranslatable as error:
            refused[name] = str(error)
    return refused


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


def describe(tree: Tree, cases: Cases, systems: Systems) -> Described:
    """Describe each case and each system, for `Specification`."""
    used = {
        f"case {name}": [case.model, *([] if case.rules is None else [case.rules])]
        for name, case in cases.items()
    }
    used |= {f"system {name}": [*system.operators.values()] for name, system in systems.items()}
    codes = {f"case {name}": case.code for name, case in cases.items()}
    tested = {f"case {name}" for name, case in cases.items() if PROVE not in case.require}
    return {
        name: description_of(tree, references, codes.get(name), is_only_tested=name in tested)
        for name, references in used.items()
    }


def description_of(
    tree: Tree, references: list[str], code: str | None, *, is_only_tested: bool
) -> Specification:
    problem, modules, modules_of_code = None, set[str](), set[str]()
    used_outside: tuple[str, ...] = ()
    try:
        with one_proof() as proof:
            modules = proof.modules
            read = partial(problem_of, is_only_tested=is_only_tested)
            problem = next(filter(None, map(read, references)), None)
    except Untranslatable as error:  # the guard stopped a function of the project
        problem = str(error)
    if is_only_tested and problem is None:
        modules = set().union(*(imported_with(tree, reference) for reference in references))
        used_outside = uses_outside(tree, modules)
    if code and not is_only_tested:  # its problem is a part of the verdict
        with suppress(Untranslatable), one_proof() as proof:
            modules_of_code = proof.modules
            problem_of(code)
    permitted = None
    if code and problem is None:
        with suppress(Exception):  # then a person must compare the types
            permitted = permitted_by(references[0])
    file = file_of(tree, module_of(code)) if code else None
    places = {reference: file_of(tree, module_of(reference)) for reference in references}
    installed = {name: file for name, file in places.items() if not file or file.is_installed}
    return Specification(
        take(tree, modules),
        problem=problem,
        code=file.path if file else None,
        files_of_code=files_of_code(tree, modules_of_code),
        installed=tuple(f"{name} in {file and file.path}" for name, file in installed.items()),
        outside=used_outside,
        permitted=permitted,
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
