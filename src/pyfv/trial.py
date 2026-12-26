"""Run one function of the project one time, in a process of its own.

Only `pyfv --replay` starts this process. It is the only place where py-fv calls a function of the
project. The process of the checker limits its time, and it decides what the outcome means.
"""

import errno
import os
import pickle
import sys
import traceback
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pyfv.config import ProgramError, import_modules
from pyfv.isolation import Untranslatable, one_proof
from pyfv.outcome import Data, raised, returned
from pyfv.snapshot import Tree, enter
from pyfv.source import function_node, load
from pyfv.witness import Argument, as_call
from pyfv.worker import Digests, digest_of, finish, reject_copies

MEMORY = 4 * 2**30  # bytes of address space. Only Linux enforces it
LARGEST_FILE = 10 * 2**20  # bytes, also for the output of the project
LIMIT_ERRORS = (errno.EFBIG, errno.ENOMEM)


@dataclass(frozen=True, slots=True)
class Trial:
    number: str  # the answer repeats it, so an answer never belongs to another trial
    tree: Tree
    function: str  # the reference from `pyproject.toml`
    arguments: tuple[Argument, ...]
    files: Digests  # the files that the checker knows
    seconds: int


def main(request: str, answer: str) -> None:
    sys.argv[:] = ["pyfv"]
    trial: Trial = pickle.loads(Path(request).read_bytes())
    limit_resources(trial.seconds)
    enter(trial.tree)
    process = os.getpid()
    content: dict[str, Any]
    try:
        content = {"outcome": outcome_of(trial)}
    except (ProgramError, Untranslatable, ValueError) as error:
        content = {"failure": str(error)}
    if os.getpid() != process:  # `os.fork` made a second process
        os._exit(1)
    finish(answer, {"trial": trial.number, **content})


def limit_resources(seconds: int) -> None:
    """Set limits that the project cannot remove. The checker stops the process after its time."""
    import resource  # Windows does not have it, and the checker reads this file too

    limits = {resource.RLIMIT_FSIZE: LARGEST_FILE, resource.RLIMIT_CORE: 0}
    # This stops the process if nobody waits for it any more. Several threads need more.
    limits[resource.RLIMIT_CPU] = (seconds + 5) * (os.cpu_count() or 1)
    if sys.platform == "linux":
        limits[resource.RLIMIT_AS] = MEMORY
    for kind, limit in limits.items():
        _, most = resource.getrlimit(kind)
        limit = limit if most == resource.RLIM_INFINITY else min(limit, most)
        resource.setrlimit(kind, (limit, limit))


def outcome_of(trial: Trial) -> Data:
    function = checked_function(trial)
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
    return returned(value)


def checked_function(trial: Trial) -> Any:
    """Import the function. It must come from the files that the checker knows."""
    import_modules(trial.tree.project, [trial.function.partition(":")[0]])
    with one_proof() as proof:
        function = load(trial.function)
        function_node(function)  # Python must use the same function as the text
    # From here, an import can run a hook of the environment.
    reject_copies(trial.tree, [trial.function], proof.modules)
    for module in sorted(proof.modules | (trial.files.keys() & sys.modules.keys())):
        if trial.files.get(module) != digest_of(module):
            raise Untranslatable(f"{module} is not the file that py-fv checked")
    return function
