"""Run one function of the project with some inputs, in a process of its own.

It is the only place where py-fv calls a function of the project. The process of the checker limits
its time, and it decides what each outcome means.
"""

import errno
import inspect
import os
import pickle
import sys
import traceback
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass
from importlib.machinery import SourceFileLoader
from pathlib import Path
from types import CodeType
from typing import Any
from urllib.parse import unquote, urlsplit

from pyfv.config import ProgramError, import_modules
from pyfv.domain import Question, domain_of
from pyfv.isolation import (
    GENERATED,
    Untranslatable,
    all_code,
    find_generated,
    is_trusted,
    one_proof,
)
from pyfv.limits import limit_resources
from pyfv.outcome import Data, raised, returned
from pyfv.snapshot import Tree, enter, is_in_git, is_library
from pyfv.source import Module, class_node, function_node, load, read
from pyfv.witness import Argument, as_call
from pyfv.worker import Digests, digest_of, finish, reject_copies

LIMIT_ERRORS = (errno.EFBIG, errno.ENOMEM)
UNKNOWN = "unknown"  # the identity of a function, if nobody knows its source
# These modules write methods with `exec`, and each text is their own. Other libraries can also run
# a text of the project.
MAKERS = ("dataclasses", "collections", "attr._make")
IMPORT = "importlib._bootstrap"  # it runs each module
READ, COMPILE = SourceFileLoader.get_data.__code__, SourceFileLoader.get_code.__code__
FILE_EVENTS = ("open", "sqlite3.connect")  # SQLite opens its file without Python

type Names = dict[str, dict[str, Any]]  # the names of each module


@dataclass(frozen=True, slots=True)
class Trial:
    number: str  # the answer repeats it, so an answer never belongs to another trial
    tree: Tree
    function: str  # the reference from `pyproject.toml`
    inputs: tuple[tuple[Argument, ...], ...]
    files: Digests  # the files that the checker knows
    seconds: int
    # All modules of the case, in the order of the proof. If it is empty, this process imports only
    # the module of the function.
    first: tuple[str, ...] = ()
    # The file and the name of the other function. It is None if py-fv cannot find this function.
    # Then its own trial has no outcome.
    other: tuple[str, str] | None = None


def main(request: str, answer: str) -> None:
    sys.argv[:] = ["pyfv"]
    asked: Trial | Question = pickle.loads(Path(request).read_bytes())
    begin = Path(request).stat().st_ctime_ns  # its clock is the same as for the other files
    limit_resources(asked.seconds)
    # Python does not notice each change of a file, so it can use old bytecode. This folder is new,
    # so Python compiles the source of each module again.
    sys.pycache_prefix = f"{request}.cache"
    enter(asked.tree)
    process = os.getpid()
    content: dict[str, Any]
    try:
        if isinstance(asked, Trial):
            content = run(asked, begin)
        else:
            content = {"domain": asdict(domain_of(asked))}
    except (ProgramError, Untranslatable, ValueError) as error:
        content = {"failure": str(error)}
    if os.getpid() != process:  # `os.fork` made a second process
        os._exit(1)
    finish(answer, {"trial": asked.number, **content})


def run(trial: Trial, begin: int) -> dict[str, Any]:
    units, files = note_units(), note_files()
    if trial.first:
        import_modules(trial.tree.project, [*trial.first])
    with watch() as at_import:
        if not trial.first:  # this import must not use the other function
            import_modules(trial.tree.project, [trial.function.partition(":")[0]])
    # With other modules in this process, nobody knows which import needs a file.
    at_start = {} if trial.first else dict(files)
    with watch() as at_call:
        function, names = checked_function(trial), names_before(trial)
        files.clear()  # py-fv itself reads files for this check
        outcomes = outcomes_of(trial, function, names)
    if any(is_function(code, trial.other) for code in (*at_import, *at_call)):
        raise Untranslatable("it uses the other function of the case, so this shows nothing")
    opened = files_in(trial.tree, merged(at_start, files))
    return {"outcomes": outcomes, "used": used_code(at_call, units, begin), "opened": opened}


@contextmanager
def watch() -> Iterator[list[CodeType]]:
    """Collect all code that runs, also through another name or in another thread.

    The model and the code must be independent. py-fv cannot read each code, so look at what runs.
    The start of a function is not enough. A generator or a thread can start during an import, and
    calculate the results later.
    """
    monitoring, started = sys.monitoring, list[CodeType]()
    known = set[int]()  # equal functions of two files are not the same object
    tool = next((number for number in range(6) if not monitoring.get_tool(number)), None)
    if tool is None:
        raise Untranslatable("other tools use all places of sys.monitoring")

    def start(code: CodeType, *_: object) -> object:
        if id(code) not in known:
            known.add(id(code))
            started.append(code)
        return monitoring.DISABLE  # one report for each place is enough

    monitoring.use_tool_id(tool, "pyfv")
    monitoring.register_callback(tool, monitoring.events.INSTRUCTION, start)
    monitoring.set_events(tool, monitoring.events.INSTRUCTION)
    monitoring.restart_events()  # an earlier block can have the same function
    try:
        yield started
    finally:
        monitoring.set_events(tool, 0)
        monitoring.free_tool_id(tool)


def is_function(code: CodeType, place: tuple[str, str] | None) -> bool:
    return bool(place and code.co_qualname == place[1] and is_same_file(code.co_filename, place[0]))


def note_units() -> list[tuple[CodeType, str]]:
    """Return a list that gets each text and module that a library runs, and the library."""
    find_generated()  # an earlier import made these methods
    units = list[tuple[CodeType, str]]()

    def note(event: str, arguments: tuple[Any, ...]) -> None:
        if event == "exec":
            with suppress(ValueError):  # a function in C called it
                caller = sys._getframe(1)
                if is_library(caller.f_code.co_filename):  # a project can use the same name
                    units.append((arguments[0], caller.f_globals.get("__name__", "")))

    sys.addaudithook(note)
    return units


def note_files() -> dict[str, bool]:
    """Return a dictionary that gets each path that this process opens, also without success.

    The value is False if only an import reads the file.
    """
    opened = dict[str, bool]()

    def note(event: str, arguments: tuple[Any, ...]) -> None:
        if event not in FILE_EVENTS or isinstance(arguments[0], int):  # a number is already open
            return
        caller = sys._getframe(1)
        is_import = caller.f_code is READ and caller.f_back and caller.f_back.f_code is COMPILE
        with suppress(OSError, TypeError):  # the folder of this process can be missing
            name = os.fsdecode(arguments[0])
            if event != "open" and name.startswith("file:"):  # SQLite permits options after it
                name = unquote(urlsplit(name).path)
            # Keep `..`, because the folder before it can be a link.
            path = os.path.join(os.getcwd(), name)
            opened[path] = not is_import or opened.get(path, False)

    sys.addaudithook(note)
    return opened


def merged(first: Mapping[str, bool], second: Mapping[str, bool]) -> dict[str, bool]:
    """Return the files of both runs. One use that is not an import is enough."""
    return {path: first.get(path, False) or second.get(path, False) for path in {**first, **second}}


def files_in(tree: Tree, opened: Mapping[str, bool]) -> dict[str, bool]:
    """Return each path that goes through the repository, also through a link in it.

    A virtual environment can be in the same folder. But a file in git is never a part of it.
    """
    root, found = tree.root.resolve(), dict[str, bool]()
    for name, is_data in opened.items():
        path = Path(name)
        for parent in (path, *path.parents):
            with suppress(OSError, RuntimeError, ValueError):  # this path cannot exist
                if not (real := parent.resolve()).is_relative_to(root):
                    continue
                place = real / path.relative_to(parent)
                is_own = is_in_git(place.relative_to(root), tree.tracked)
                if not is_trusted(name) and (is_own or not is_library(name)):
                    found = merged(found, {str(place): is_data})
                break
    return found


def used_code(
    started: list[CodeType], units: list[tuple[CodeType, str]], begin: int
) -> dict[str, str]:
    """Return each identity of all code of the project that ran, with a text for a person.

    Only three kinds of code do not count: the code of a library, the methods that a library writes
    for a data class, and the body of a module or a class during an import.
    """
    permitted = {*GENERATED}
    for unit, library in units:
        if library in MAKERS:
            permitted.update(id(code) for code in all_code(unit))
        elif library == IMPORT:
            bodies = (code for code in all_code(unit) if not code.co_flags & inspect.CO_OPTIMIZED)
            permitted.update(id(code) for code in bodies)
    return {
        identity: f"{code.co_qualname} in {Path(code.co_filename).name}"
        for code in started
        if id(code) not in permitted and not is_library(code.co_filename)
        for identity in identities_of(code, begin)
    }


def identities_of(code: CodeType, begin: int) -> tuple[str, ...]:
    """Return the number of the code in its file, with each identity of the file.

    So a function stays the same with another name of its module. This is certain only if Python
    makes exactly this code from the file. Another way to load a function can change its code, its
    lines and the name of its file. The file must also be older than this process. If not, each
    process can have a file of its own.
    """
    file = Path(code.co_filename)
    with suppress(OSError, SyntaxError, ValueError):
        number, status = read(file.read_bytes()).code.get(code), file.stat()
        if number is not None and file.is_absolute() and status.st_ctime_ns <= begin:
            # Two names can be one file, and some file systems change the number of a file.
            places = file.resolve(), f"{status.st_dev}:{status.st_ino}"
            return tuple(f"{place}:{number}" for place in places)
    return (UNKNOWN,)


def is_same_file(first: str, second: str) -> bool:
    """Compare the files and not their names. One file can have two names in the file system."""
    with suppress(OSError):  # for example, `<string>` is not a file
        return os.path.samefile(first, second)
    return False


def names_before(trial: Trial) -> Names:
    return {name: dict(Module(name).names) for name in trial.files.keys() & sys.modules.keys()}


def outcomes_of(trial: Trial, function: Any, before: Names) -> list[Data]:
    def is_known(cls: type) -> bool:
        return is_from_source(cls, trial.files, before)

    return [outcome_of(function, arguments, is_known) for arguments in trial.inputs]


def outcome_of(
    function: Any, arguments: tuple[Argument, ...], is_known: Callable[[type], bool]
) -> Data:
    positions, names = as_call(arguments)
    try:
        value = function(*positions, **names)
    except BaseException as error:
        is_limit = isinstance(error, OSError) and error.errno in LIMIT_ERRORS
        if is_limit or isinstance(error, MemoryError):
            reason = "it needs more memory or output than the limits permit"
            raise Untranslatable(reason) from error
        with suppress(Exception):  # it can call `__str__` of the project
            traceback.print_exception(error)
        return raised(error)
    return returned(value, is_known)


def is_from_source(cls: type, files: Digests, before: Names) -> bool:
    """Return True if a class is exactly the one in a file that the checker knows.

    The proof uses the same rule for each class of the model. `before` has the names of each module
    before the call. The function can load a module again, also one that it loaded itself. So only a
    class from before the call is certain.
    """
    try:
        with one_proof() as proof:
            class_node(cls)
        is_certain = before[cls.__module__].get(cls.__name__) is cls
        return is_certain and all(files.get(m) == digest_of(m) for m in proof.modules)
    except Exception:  # the function can change everything in this process
        return False


def checked_function(trial: Trial) -> Any:
    """Return the function. It must come from the files that the checker knows."""
    with one_proof() as proof:
        function = load(trial.function)
        function_node(function)  # Python must use the same function as the text
    # From here, an import can run a hook of the environment.
    reject_copies(trial.tree, [trial.function], proof.modules)
    for module in sorted(proof.modules | (trial.files.keys() & sys.modules.keys())):
        if trial.files.get(module) != digest_of(module):
            raise Untranslatable(f"{module} is not the file that py-fv checked")
    return function
