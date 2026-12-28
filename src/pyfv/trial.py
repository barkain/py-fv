"""Run one function of the project with some inputs, in a process of its own.

It is the only place where py-fv calls a function of the project. The process of the checker limits
its time, and it decides what each outcome means.
"""

import errno
import gc
import inspect
import os
import pickle
import sys
import traceback
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass
from functools import cache
from hashlib import sha256
from pathlib import Path
from types import CodeType, FunctionType
from typing import Any

from pyfv.config import ProgramError, import_modules
from pyfv.domain import Question, domain_of
from pyfv.isolation import Untranslatable, all_code, one_proof
from pyfv.limits import limit_resources
from pyfv.outcome import Data, raised, returned
from pyfv.snapshot import FROZEN, Tree, enter, is_library
from pyfv.source import Module, class_node, function_node, load
from pyfv.witness import Argument, as_call
from pyfv.worker import Digests, digest_of, finish, reject_copies

LIMIT_ERRORS = (errno.EFBIG, errno.ENOMEM)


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
    limit_resources(asked.seconds)
    # Python does not notice each change of a file, so it can use old bytecode. This folder is new,
    # so Python compiles the source of each module again.
    sys.pycache_prefix = f"{request}.cache"
    enter(asked.tree)
    process = os.getpid()
    content: dict[str, Any]
    try:
        content = run(asked) if isinstance(asked, Trial) else {"domain": asdict(domain_of(asked))}
    except (ProgramError, Untranslatable, ValueError) as error:
        content = {"failure": str(error)}
    if os.getpid() != process:  # `os.fork` made a second process
        os._exit(1)
    finish(answer, {"trial": asked.number, **content})


def run(trial: Trial) -> dict[str, Any]:
    made = note_makers()
    if trial.first:
        import_modules(trial.tree.project, [*trial.first])
    with watch() as at_import:
        if not trial.first:  # this import must not use the other function
            import_modules(trial.tree.project, [trial.function.partition(":")[0]])
    with watch() as at_call:
        outcomes = outcomes_of(trial)
    if any(is_function(code, trial.other) for code in (*at_import, *at_call)):
        raise Untranslatable("it uses the other function of the case, so this shows nothing")
    return {"outcomes": outcomes, "used": functions_in(at_call, origins_of(made))}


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


def note_makers() -> list[tuple[CodeType, CodeType]]:
    """Return a list that gets all code that `exec` or `eval` runs, and the code that calls them."""
    # The project did not run yet. So all present functions are from Python, py-fv or a library.
    functions = [found for found in gc.get_objects() if type(found) is FunctionType]
    made = [(function.__code__, note_makers.__code__) for function in functions]

    def note(event: str, arguments: tuple[Any, ...]) -> None:
        if event == "exec":
            with suppress(ValueError):  # a function in C called it, so nobody knows the caller
                made.append((arguments[0], sys._getframe(1).f_code))

    sys.addaudithook(note)
    return made


def origins_of(made: list[tuple[CodeType, CodeType]]) -> dict[int, str]:
    """Return the file that shows whose code it is, for each code that comes from a text.

    Such code has no file of its own, so use the file of its maker. For example, a library makes the
    methods of a dataclass, but the project makes the functions of its own text. A maker can also
    come from a text. But it always ran before the code that it makes, so one round is enough.
    """
    origins = dict[int, str]()
    for content, maker in made:
        name = maker.co_filename
        if not name.startswith(FROZEN):  # an import only runs the code of somebody else
            origin = name if is_in_file(name) else origins.get(id(maker), name)
            for code in all_code(content):
                origins.setdefault(id(code), origin)
    return origins


def functions_in(started: list[CodeType], origins: dict[int, str]) -> dict[str, str]:
    """Return the identity of each function of the project, with a text for a person.

    The identity is the file on the disk and the exact place in it. So a function stays the same
    with another name of its module, and two functions in one line are different.
    """
    found = {}
    for code in started:
        name = code.co_filename
        origin = name if is_in_file(name) else origins.get(id(code), name)
        is_function = code.co_flags & inspect.CO_OPTIMIZED  # not the body of a module or a class
        if is_function and not is_library(origin):
            place = sha256(repr((code.co_qualname, *code.co_positions())).encode()).hexdigest()
            shown = f"{code.co_qualname} in {Path(origin).name}"
            found[f"{identity_of(origin)}:{place}"] = shown
    return found


@cache
def is_in_file(name: str) -> bool:
    """Return True for a file, and also for a file in an archive."""
    return os.path.isfile(name) or any(os.path.isfile(path) for path in Path(name).parents)


def identity_of(name: str) -> str:
    """Return the same text for two names of one file, also of a file in a ZIP file."""
    path = Path(name)
    for folder in (path, *path.parents):
        with suppress(OSError, ValueError):
            status = folder.stat()
            return f"{status.st_dev}:{status.st_ino}:{path.relative_to(folder)}"
    return name


def is_same_file(first: str, second: str) -> bool:
    """Compare the files and not their names. One file can have two names in the file system."""
    with suppress(OSError):  # for example, `<string>` is not a file
        return os.path.samefile(first, second)
    return False


def outcomes_of(trial: Trial) -> list[Data]:
    function = checked_function(trial)
    before = {name: dict(Module(name).names) for name in trial.files.keys() & sys.modules.keys()}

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


def is_from_source(cls: type, files: Digests, before: dict[str, dict[str, Any]]) -> bool:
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
