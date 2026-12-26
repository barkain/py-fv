"""Run one function of the project one time, in a process of its own.

Only `pyfv --replay` starts this process. It is the only place where py-fv calls a function of the
project. The process of the checker limits its time, and it decides what the outcome means.
"""

import errno
import os
import pickle
import sys
import traceback
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from types import CodeType
from typing import Any

from pyfv.config import ProgramError, import_modules
from pyfv.isolation import Untranslatable, one_proof
from pyfv.limits import limit_resources
from pyfv.outcome import Data, raised, returned
from pyfv.snapshot import Tree, enter
from pyfv.source import Module, class_node, function_node, load
from pyfv.witness import Argument, as_call
from pyfv.worker import Digests, digest_of, finish, reject_copies

LIMIT_ERRORS = (errno.EFBIG, errno.ENOMEM)


@dataclass(frozen=True, slots=True)
class Trial:
    number: str  # the answer repeats it, so an answer never belongs to another trial
    tree: Tree
    function: str  # the reference from `pyproject.toml`
    arguments: tuple[Argument, ...]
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
    trial: Trial = pickle.loads(Path(request).read_bytes())
    limit_resources(trial.seconds)
    # Python does not notice each change of a file, so it can use old bytecode. This folder is new,
    # so Python compiles the source of each module again.
    sys.pycache_prefix = f"{request}.cache"
    enter(trial.tree)
    process = os.getpid()
    content: dict[str, Any]
    try:
        if trial.first:
            import_modules(trial.tree.project, [*trial.first])
        with watch(trial.other) as started:
            if not trial.first:  # this import must not use the other function
                import_modules(trial.tree.project, [trial.function.partition(":")[0]])
            outcome = outcome_of(trial)
        if started:
            raise Untranslatable("it uses the other function of the case, so this shows nothing")
        content = {"outcome": outcome}
    except (ProgramError, Untranslatable, ValueError) as error:
        content = {"failure": str(error)}
    if os.getpid() != process:  # `os.fork` made a second process
        os._exit(1)
    finish(answer, {"trial": trial.number, **content})


@contextmanager
def watch(place: tuple[str, str] | None) -> Iterator[list[str]]:
    """Notice each start of one function, also through another name or in another thread.

    The model and the code must be independent. py-fv cannot read each code, so look at what runs.
    """
    monitoring, started = sys.monitoring, list[str]()
    if place is None:
        yield started
        return
    file, name = place
    tool = next((number for number in range(6) if not monitoring.get_tool(number)), None)
    if tool is None:
        raise Untranslatable("other tools use all places of sys.monitoring")

    def start(code: CodeType, *_: object) -> object:
        if code.co_qualname == name and is_same_file(code.co_filename, file):
            started.append(name)
        return monitoring.DISABLE  # one report for each function is enough

    monitoring.use_tool_id(tool, "pyfv")
    monitoring.register_callback(tool, monitoring.events.PY_START, start)
    monitoring.set_events(tool, monitoring.events.PY_START)
    try:
        yield started
    finally:
        monitoring.set_events(tool, 0)
        monitoring.free_tool_id(tool)


def is_same_file(first: str, second: str) -> bool:
    """Compare the files and not their names. One file can have two names in the file system."""
    with suppress(OSError):  # for example, `<string>` is not a file
        return os.path.samefile(first, second)
    return False


def outcome_of(trial: Trial) -> Data:
    function = checked_function(trial)
    before = {name: dict(Module(name).names) for name in trial.files.keys() & sys.modules.keys()}
    positions, names = as_call(trial.arguments)
    try:
        value = function(*positions, **names)
    except BaseException as error:
        is_limit = isinstance(error, OSError) and error.errno in LIMIT_ERRORS
        if is_limit or isinstance(error, MemoryError):
            reason = "it needs more memory or output than the limits of --replay permit"
            raise Untranslatable(reason) from error
        with suppress(Exception):  # it can call `__str__` of the project
            traceback.print_exception(error)
        return raised(error)
    return returned(value, lambda cls: is_from_source(cls, trial.files, before))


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
