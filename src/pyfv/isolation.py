"""A proof never runs code of the project.

A proof is about the program as it is after the import. Code of the project could change it. Two
layers protect this rule:

- No part of py-fv calls such code. For example, it never evaluates a lazy type alias.
- `one_proof` enforces it. Python reports the start of each function to `sys.monitoring`, and
  py-fv stops each one that does not belong to itself, to its libraries or to Python.

The tests check each layer without the other one.
"""

import ast
import ctypes
import gc
import sys
import sysconfig
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import cache, wraps
from importlib.util import find_spec
from pathlib import Path
from threading import RLock, get_ident
from types import CodeType
from typing import Any

import z3

EVENTS = (
    sys.monitoring.events.PY_START,
    sys.monitoring.events.PY_RESUME,
    sys.monitoring.events.PY_THROW,
)
PYTHON = {Path(sysconfig.get_path(name)).resolve() for name in ("stdlib", "platstdlib")}
# `typing_extensions` replaces functions of `typing`, so Python 3.12 runs its code too.
LIBRARIES = ("pyfv", "z3", "cvc5", "annotated_types", "typing_extensions")
LIBRARY_FILES = {
    Path(place).resolve()
    for name in LIBRARIES
    if (spec := find_spec(name))
    for place in spec.submodule_search_locations or (spec.origin,)
    if place
}
PACKAGES = {"site-packages", "dist-packages"}

# An import during a proof would run the import hooks of other packages, so load the module that
# `ast` needs since Python 3.14 now.
ast.unparse(ast.Constant(None))

# The name of the file for code that py-fv compiles itself.
OWN = "<py-fv>"


class Untranslatable(Exception):
    """The code uses something outside the supported subset."""


@dataclass(slots=True)
class Proof:
    """What py-fv knows during one proof."""

    # function, id of the object -> object, result
    facts: dict[tuple[str, int], tuple[Any, Any]] = field(default_factory=dict)
    modules: set[str] = field(default_factory=set)  # each module whose text py-fv has read
    makes_class: bool = False  # `dataclass` compiles the methods of a new class
    # z3 cannot use one state in two threads, so no two proofs share a state.
    state: z3.Context = field(default_factory=lambda: new_state())


PROOF: ContextVar[Proof | None] = ContextVar("PROOF", default=None)
ONE_AT_A_TIME = RLock()  # the guard and the garbage collector belong to the whole process


@contextmanager
def one_proof() -> Iterator[Proof]:
    """In this block, no code of the project runs. So a fact about an object stays true."""
    if active := PROOF.get():
        yield active
        return
    proof = Proof()
    with ONE_AT_A_TIME, guard(proof):
        token = PROOF.set(proof)
        try:
            yield proof
        except (RecursionError, ctypes.ArgumentError) as error:  # z3 can hide the first one
            if "recursion" not in str(error):
                raise
            reason = "a class or a function uses itself, or an expression is too long"
            raise Untranslatable(reason) from error
        finally:
            PROOF.reset(token)


def new_state() -> z3.Context:
    """Make a z3 state. The garbage collector can free its terms from another thread."""
    made = z3.Context()
    z3.Z3_enable_concurrent_dec_ref(made.ref())
    return made


def state() -> z3.Context:
    """Return the z3 state of the present proof."""
    proof = PROOF.get()
    if proof is None:
        raise RuntimeError("only a proof can make z3 terms")
    return proof.state


def fact[T](function: Callable[[Any], T]) -> Callable[[Any], T]:
    """Compute the result only one time in each proof. This does not call `hash` of the object."""

    @wraps(function)
    def remembered(target: Any) -> T:
        proof = PROOF.get()
        if proof is None:
            return function(target)
        key = (function.__name__, id(target))
        if key not in proof.facts:
            proof.facts[key] = (target, function(target))
        result: T = proof.facts[key][1]
        return result

    return remembered


def remove_callbacks() -> list[tuple[int, int, Any]]:
    """Stop the other monitors of this process. Return what is necessary to start them again."""
    events = {k: v for k, v in vars(sys.monitoring.events).items() if type(v) is int and v}
    if "BRANCH_LEFT" in events:  # Python 3.14 makes two events from the old one
        del events["BRANCH"]
    found = [
        (number, event, sys.monitoring.register_callback(number, event, None))
        for number in range(6)
        for event in events.values()
    ]
    return [item for item in found if item[2] is not None]


@contextmanager
def guard(proof: Proof) -> Iterator[None]:
    """Stop each function of the project that starts in this thread, before it does anything.

    The error can disappear, because the caller of the function can catch it. So the block raises
    it again at the end.
    """
    thread, known, stopped = get_ident(), dict[int, CodeType](), list[Untranslatable]()

    def start(code: CodeType, *_: object) -> None:
        if id(code) in known or get_ident() != thread:
            return
        if is_trusted(code.co_filename):
            known[id(code)] = code
        elif not is_generated(code, sys._getframe(1).f_globals, proof):
            place = f"{code.co_filename}:{code.co_firstlineno}"
            stopped.append(Untranslatable(f"the proof would run {code.co_qualname} from {place}"))
            raise stopped[-1]

    tool = next((number for number in range(6) if not sys.monitoring.get_tool(number)), None)
    if tool is None:
        raise Untranslatable("other tools use all places of sys.monitoring")
    # Python does not report the functions that other tools call, so stop these tools. Only a
    # Python function can be set again. The others belong to compiled extensions.
    trace: Any = sys.gettrace() if callable(sys.gettrace()) else None
    profile: Any = sys.getprofile() if callable(sys.getprofile()) else None
    collects = gc.isenabled()
    sys.monitoring.use_tool_id(tool, "pyfv")
    callbacks = remove_callbacks()
    try:
        gc.disable()  # it could call `__del__` of the project
        if trace:
            sys.settrace(None)
        if profile:
            sys.setprofile(None)
        for event in EVENTS:
            sys.monitoring.register_callback(tool, event, start)
        sys.monitoring.set_events(tool, sum(EVENTS))
        yield
    finally:
        sys.monitoring.set_events(tool, 0)
        for event in EVENTS:
            sys.monitoring.register_callback(tool, event, None)
        sys.monitoring.free_tool_id(tool)
        for number, event, callback in callbacks:
            sys.monitoring.register_callback(number, event, callback)
        if trace:
            sys.settrace(trace)
        if profile:
            sys.setprofile(profile)
        if collects:
            gc.enable()
    if stopped:
        raise stopped[0]


@cache
def is_trusted(file: str) -> bool:
    """Return True for the files of Python, py-fv and its libraries."""
    if file.startswith("<"):
        return file.startswith("<frozen ") or file == OWN
    path = Path(file).resolve()
    if any(path.is_relative_to(folder) for folder in LIBRARY_FILES):
        return True
    return any(
        path.is_relative_to(folder) and PACKAGES.isdisjoint(path.relative_to(folder).parts)
        for folder in PYTHON
    )


def is_generated(code: CodeType, names: dict[str, Any], proof: Proof) -> bool:
    """Return True for code without a file that Python makes for a trusted module."""
    if code.co_filename != "<string>":
        return False
    file, name = names.get("__file__"), names.get("__name__")
    if type(file) is str and is_trusted(file):
        return True  # for example `__init__` of a dataclass in py-fv
    if type(name) is str and name.startswith("namedtuple_"):
        return True
    return proof.makes_class and code.co_name in ("<module>", "__create_fn__")
