"""Check one run of a function of the project, in the process that ran it.

`plain.py` calls the function, and it does not know py-fv. After the last call, this file finds out
if the outcomes have a meaning. The process of the checker limits the time, and it decides what each
outcome means.
"""

import errno
import inspect
import os
import pickle
import sys
import traceback
from collections.abc import Callable
from contextlib import suppress
from dataclasses import asdict, dataclass
from functools import partial
from pathlib import Path
from types import CodeType
from typing import Any, NoReturn

from pyfv.config import ProgramError
from pyfv.constants import is_enum, members_of
from pyfv.domain import Question, domain_of
from pyfv.isolation import GENERATED, Untranslatable, all_code, one_proof
from pyfv.limits import limit_resources
from pyfv.outcome import without_classes
from pyfv.plain import Changes, Run, compile_each_source
from pyfv.snapshot import Tree, enter, is_library
from pyfv.source import class_node, function_node, load, read
from pyfv.witness import Argument, as_call
from pyfv.worker import (
    Digests,
    digest_of,
    finish,
    import_unchanged,
    plain_request,
    problem_of_import,
    reject_copies,
)

UNKNOWN = "unknown"  # the identity of a function, if nobody knows its source
# These modules write methods with `exec`, and each text is their own. Other libraries can also run
# a text of the project.
MAKERS = ("dataclasses", "collections", "attr._make")
IMPORT = "importlib._bootstrap"  # it runs each module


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

    @property
    def is_alone(self) -> bool:
        return not self.first


def main(request: str, answer: str) -> None:
    """Answer a question about a case. This does not call a function."""
    sys.argv[:] = ["pyfv"]
    asked: Question = pickle.loads(Path(request).read_bytes())
    limit_resources(asked.seconds)
    compile_each_source()
    enter(asked.tree)
    find = partial(
        import_unchanged, Changes(str(asked.tree.root), request), partial(domain_of, asked)
    )
    write(answer, asked.number, lambda: {"domain": asdict(find())})


def write(answer: str, number: str, content: Callable[[], dict[str, Any]]) -> NoReturn:
    process = os.getpid()
    try:
        found = content()
    except (ProgramError, Untranslatable, ValueError) as error:
        found = {"failure": str(error)}
    if os.getpid() != process:  # `os.fork` made a second process
        os._exit(1)
    finish(answer, {"trial": number, **found})


# --- One run of a function -------------------------------------------------------------------


def request_for(trial: Trial) -> bytes:
    """Return everything that `plain.py` needs before it loads py-fv."""
    module, _, name = trial.function.partition(":")
    calls = [as_call(arguments) for arguments in trial.inputs]
    return plain_request(
        trial.tree,
        "pyfv.trial",
        pickle.dumps(trial),
        trial.seconds,
        is_alone=trial.is_alone,
        modules=[*trial.first] or [module],
        function=(module, name),
        files=[*trial.files],
        calls=[([*positions], {**names}) for positions, names in calls],
        limit_errors=[errno.EFBIG, errno.ENOMEM],
    )


def check(run: Run, content: bytes, request: str, answer: str) -> NoReturn:
    """Check everything that happened, and write the answer.

    The project ran before py-fv started here. So each check compares with the files, or with the
    names from before the first call.
    """
    trial: Trial = pickle.loads(content)
    begin = Path(request).stat().st_ctime_ns  # its clock is the same as for the other files
    write(answer, trial.number, lambda: facts_of(trial, run, begin))


def facts_of(trial: Trial, run: Run, begin: int) -> dict[str, Any]:
    if run.error is not None:
        with suppress(Exception):  # it can call `__str__` of the project
            traceback.print_exception(run.error)
    if problem := problem_of_import(run):
        raise problem from run.error
    if run.failure is not None:
        raise Untranslatable(run.failure)
    check_function(trial, run.function)
    if any(is_function(code, trial.other) for code in (*run.at_import, *run.at_call)):
        raise Untranslatable("it uses the other function of the case, so this shows nothing")
    unknown = {
        name
        for name, cls in run.classes.values()
        if not is_from_source(cls, trial.files, run.names)
    }
    outcomes = [without_classes(outcome, unknown) for outcome in run.outcomes]
    return {"outcomes": outcomes, "used": used_code(trial.tree, run.at_call, run.units, begin)}


def is_function(code: CodeType, place: tuple[str, str] | None) -> bool:
    return bool(place and code.co_qualname == place[1] and is_same_file(code.co_filename, place[0]))


def used_code(
    tree: Tree, started: list[CodeType], units: list[tuple[CodeType, str, str]], begin: int
) -> dict[str, str]:
    """Return each identity of all code of the project that ran, with a text for a person.

    Only three kinds of code do not count: the code of a library, the methods that a library writes
    for a data class, and the body of a module or a class during an import.
    """
    permitted = {*GENERATED}
    for unit, file, library in units:
        if library not in (*MAKERS, IMPORT) or not is_library(file, tree):
            continue  # a project can use the same name for a module
        if library in MAKERS:
            permitted.update(id(code) for code in all_code(unit))
        else:
            bodies = (code for code in all_code(unit) if not code.co_flags & inspect.CO_OPTIMIZED)
            permitted.update(id(code) for code in bodies)
    return {
        identity: f"{code.co_qualname} in {Path(code.co_filename).name}"
        for code in started
        if id(code) not in permitted and not is_library(code.co_filename, tree)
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


def is_from_source(cls: type, files: Digests, before: dict[str, dict[str, Any]]) -> bool:
    """Return True if a class is exactly the one in a file that the checker knows.

    The proof uses the same rule for each class of the model. `before` has the names of each module
    before the call. The function can load a module again, also one that it loaded itself. So only a
    class from before the call is certain.
    """
    try:
        with one_proof() as proof:
            (members_of if is_enum(cls) else class_node)(cls)
        is_certain = before[cls.__module__].get(cls.__name__) is cls
        return is_certain and all(files.get(m) == digest_of(m) for m in proof.modules)
    except Exception:  # the function can change everything in this process
        return False


def check_function(trial: Trial, function: Any) -> None:
    """Stop if the function does not come from the files that the checker knows."""
    with one_proof() as proof:
        load(trial.function)  # it tells the reason if there is no such function
        function_node(function)  # Python must use the same function as the text
    # From here, an import can run a hook of the environment.
    reject_copies(trial.tree, [trial.function], proof.modules)
    for module in sorted(proof.modules | (trial.files.keys() & sys.modules.keys())):
        if trial.files.get(module) != digest_of(module):
            raise Untranslatable(f"{module} is not the file that py-fv checked")
