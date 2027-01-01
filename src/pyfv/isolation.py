"""A proof never runs code of the project.

A proof is about the program as it is after the import. Code of the project could change it. Two
layers protect this rule:

- No part of py-fv calls such code. For example, it never evaluates a lazy type alias.
- `one_proof` enforces it. Python reports the start of each function to `sys.monitoring`, and
  py-fv stops each one that does not come from itself, from its libraries or from Python.

The tests check each layer without the other one.
"""

import ast
import ctypes
import dataclasses
import gc
import sys
import sysconfig
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import cache, wraps
from importlib.machinery import FrozenImporter, SourceFileLoader
from importlib.util import find_spec
from pathlib import Path
from threading import RLock, get_ident
from types import CodeType, EllipsisType, FrameType, FunctionType, ModuleType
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
FROZEN = {  # the name in the file of the code -> the name of the module
    "importlib._bootstrap": "_frozen_importlib",
    "importlib._bootstrap_external": "_frozen_importlib_external",
}
GENERATED: dict[int, CodeType] = {}  # see `find_generated`

# An import during a proof would run the import hooks of other packages. So load the modules now
# that `ast.unparse` needs: the one of Python 3.14, and the codec for a new line in an f-string.
ast.unparse(ast.parse(r'f"\n{x}"'))

# The name of the file for code that py-fv compiles itself.
OWN = "<py-fv>"


class Untranslatable(Exception):
    """The code uses something outside the supported subset."""


@dataclass(slots=True)
class Proof:
    """What py-fv knows during one proof."""

    # function, id of the object -> object, result
    facts: dict[tuple[str, int], tuple[Any, Any]] = field(default_factory=dict)
    constants: dict[tuple[str, str], int | str | None] = field(default_factory=dict)  # module, name
    modules: set[str] = field(default_factory=set)  # each module whose text py-fv has read
    compiled: list[CodeType] = field(default_factory=list)  # code that py-fv makes itself
    steps: int = 0  # see `count_steps`
    makes_class: bool = False  # `dataclass` compiles the methods of a new class
    # More names of Python that `source.find` permits. A real proof never has one.
    names: dict[str, object] = field(default_factory=dict)
    # z3 cannot use one state in two threads, so no two proofs share a state.
    state: z3.Context = field(default_factory=lambda: new_state())


PROOF: ContextVar[Proof | None] = ContextVar("PROOF", default=None)
MOST_STEPS = 200_000  # the largest example of the repository needs about 3,500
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


def count_steps(number: int = 1) -> None:
    """Stop a translation that grows without an end, after the same step on each computer."""
    if proof := PROOF.get():
        proof.steps += number
        if proof.steps > MOST_STEPS:
            reason = f"the translation needs more than {MOST_STEPS:,} steps"
            raise Untranslatable(f"{reason}. Each call of a function repeats its complete work")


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


def plain[T](value: Any, kind: type[T]) -> T:
    """Return a value of exactly this type. A type of the project can have its own methods."""
    if type(value) is not kind:
        raise Untranslatable(
            f"Python uses a {type(value).__name__} in the place of a {kind.__name__}"
        )
    if isinstance(value, dict) and not all(type(key) is str for key in value):
        raise Untranslatable("Python uses a name that is not a plain text")
    return value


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
    # A proof starts many thousand functions, and Python reports each call of `id` to all audit
    # hooks. This also depends only on the place in the memory, but without a report.
    place = object.__hash__

    def start(code: CodeType, *_: object) -> None:
        if place(code) in known or get_ident() != thread:
            return
        if is_known(code, sys._getframe(1), proof):
            known[place(code)] = code
            return
        names = (code.co_qualname, code.co_filename)
        name, file = (text if type(text) is str else "?" for text in names)
        stopped.append(Untranslatable(f"the proof would run {name} from {file}"))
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


def is_known(code: CodeType, frame: FrameType, proof: Proof) -> bool:
    """Return True for code of Python, py-fv and its libraries.

    A name proves nothing, because the project chooses the names of its files and modules. So look
    for the code itself: in the trusted file, or in a class that Python made for such a file.
    """
    if any(code is own for own in proof.compiled):
        return True
    if not is_plain(code):
        return False
    file = code.co_filename
    if file != "<string>":
        return code in code_of(file)
    caller = frame.f_back
    if proof.makes_class and caller and caller.f_code in code_of(dataclasses.__file__):
        return True  # `dataclass` compiles the methods of the class that py-fv makes again
    return id(code) in GENERATED


def is_plain(code: CodeType) -> bool:
    """Return True if a comparison of this code runs no code of the project."""
    names = (code.co_filename, code.co_name, code.co_qualname)
    return all(type(name) is str for name in names) and all(map(is_constant, code.co_consts))


def is_constant(value: Any) -> bool:
    if type(value) is CodeType:
        return is_plain(value)
    if type(value) in (tuple, frozenset, slice):
        parts = (value.start, value.stop, value.step) if type(value) is slice else value
        return all(map(is_constant, parts))
    return value is None or type(value) in (bool, int, float, complex, str, bytes, EllipsisType)


def all_code(code: CodeType) -> Iterator[CodeType]:
    yield code
    for constant in code.co_consts:
        if type(constant) is CodeType:
            yield from all_code(constant)


@cache
def code_of(file: str) -> frozenset[CodeType]:
    """Return all the code of a trusted file. All other files have no such code."""
    found: Any = None
    if file.startswith("<frozen ") and file.endswith(">"):
        name = file.removeprefix("<frozen ").removesuffix(">")
        name = FROZEN.get(name, name)
        found = FrozenImporter.get_code(name) if FrozenImporter.find_spec(name) else None
    elif is_trusted(file) and Path(file).is_file():
        found = SourceFileLoader("<py-fv>", file).get_code("<py-fv>")
    return frozenset(all_code(found) if found else ())


@cache
def is_trusted(file: str) -> bool:
    """Return True for the files of Python, py-fv and its libraries."""
    path = Path(file).resolve()
    if any(path.is_relative_to(folder) for folder in LIBRARY_FILES):
        return True
    return any(
        path.is_relative_to(folder) and PACKAGES.isdisjoint(path.relative_to(folder).parts)
        for folder in PYTHON
    )


def find_generated() -> None:
    """Remember the methods without a file in the classes of trusted modules.

    For example, `dataclass` and `namedtuple` make them. py-fv calls this during its own import,
    because a program can later put its classes into these modules.
    """
    for module in [m for m in sys.modules.values() if type(m) is ModuleType]:
        file = module.__dict__.get("__file__")
        if type(file) is not str or not is_trusted(file):
            continue
        for cls in [value for value in module.__dict__.values() if type(value) is type]:
            for part in vars(cls).values():
                method = part.__func__ if type(part) is staticmethod else part  # `__new__`
                method = getattr(method, "__wrapped__", method)  # `__repr__` of a dataclass
                if type(method) is FunctionType and method.__code__.co_filename == "<string>":
                    GENERATED[id(method.__code__)] = method.__code__
