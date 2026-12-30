"""Import the project in a process of its own, as a program in production does.

It is also the only place where py-fv calls a function of the project. For its own work, py-fv loads
many modules of Python. So an `import` that is missing in the project can work in a process of
py-fv, and nobody notices it. This file only uses modules that Python always loads at its start. It
loads py-fv after the last call, and then `trial.py` checks everything that happened. For a proof,
there is no call, and `worker.py` translates the project.

Other parts of py-fv can import this file.
"""

import marshal
import os
import sys

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable
    from types import CodeType
    from typing import Any

type Data = dict[str, Any]

RETURNED, RAISED = "returned", "raised"
OTHER = "other"  # a value that py-fv cannot compare
DEEPEST = 20  # records inside of records

# Python limits how many functions call each other at one time. In production, other functions call
# the function, and nobody knows how many. So the first process can go deeper than a program in
# production, and the second one not so deep. Then a result that depends on the limit is not stable.
MORE, LESS = 20, 100


class OutcomeError(ValueError):
    """The data does not describe an outcome."""


def returned(value: object, is_known: "Callable[[type], bool]") -> Data:
    """Describe a returned value.

    `is_known` tells if a class is exactly the one in its source file. Two processes can only
    compare the names of their classes, and one name can belong to two classes. For example, after
    `importlib.reload`, two records with equal fields are not equal.
    """
    return {RETURNED: value_as_data(value, is_known)}


def raised(error: BaseException) -> Data:
    """Describe an error by its exact class. Its text can be different each time."""
    return {RAISED: name_of(type(error))}


def value_as_data(value: object, is_known: "Callable[[type], bool]", depth: int = 0) -> Data:
    """Describe a value. This does not call a method of the project."""
    kind = type(value)
    if isinstance(value, str) and kind is str and not is_text(value):
        return {"type": OTHER, "class": "builtins.str with a surrogate"}
    if kind is bool or kind is str:
        return {"type": kind.__name__, "value": value}
    if kind is int:
        return {"type": "int", "value": str(value)}
    fields = vars(kind).get("__dataclass_fields__")
    if type(fields) is not dict or depth == DEEPEST or not is_known(kind):
        return {"type": OTHER, "class": name_of(kind)}
    try:
        parts = {name: object.__getattribute__(value, name) for name in fields}
    except AttributeError as error:  # for example, from `object.__new__`
        raise OutcomeError(f"a field of {name_of(kind)} has no value") from error
    return {
        "type": "record",
        "class": name_of(kind),
        "fields": {name: value_as_data(part, is_known, depth + 1) for name, part in parts.items()},
    }


def is_text(value: str) -> bool:
    """Return True for a real text. A file with a part of a character can change its meaning."""
    try:
        value.encode()
    except UnicodeEncodeError:
        return False
    return True


def name_of(cls: type) -> str:
    return f"{cls.__module__}.{cls.__qualname__}"


def set_limits(limits: dict[int, int]) -> None:
    """Set limits that the project cannot remove."""
    import resource  # Windows does not have it, and the checker reads this file too

    for kind, limit in limits.items():
        _, most = resource.getrlimit(kind)
        limit = limit if most == resource.RLIM_INFINITY else min(limit, most)
        resource.setrlimit(kind, (limit, limit))
    del sys.modules["resource"]  # the project must import it itself


class Run:
    """What one process did. Only the project and this file ran until then."""

    def __init__(self) -> None:
        self.outcomes: list[Data] = []  # in the order of the inputs
        self.function: Any = None
        self.names: dict[str, dict[str, Any]] = {}  # of each known module, before the first call
        self.classes: dict[int, tuple[str, type]] = {}  # of the results, with their names
        self.at_import: list[CodeType] = []  # all code that started
        self.at_call: list[CodeType] = []
        # Each text and module that Python ran, with the file and the module that asked for it.
        self.units: list[tuple[CodeType, str, str]] = []
        self.module: str | None = None  # its import failed
        self.error: BaseException | None = None  # the last one
        self.failure: str | None = None  # the reason why the outcomes have no meaning


class Watch:
    """Collect all code that runs, also through another name or in another thread.

    The model and the code must be independent. py-fv cannot read each code, so look at what runs.
    The start of a function is not enough. A generator or a thread can start during an import, and
    calculate the results later.
    """

    def __init__(self, started: "list[CodeType]") -> None:
        self.started = started

    def __enter__(self) -> None:
        monitoring, started = sys.monitoring, self.started
        known: set[int] = set()  # equal functions of two files are not the same object
        free = [number for number in range(6) if not monitoring.get_tool(number)]
        if not free:
            raise OutcomeError("other tools use all places of sys.monitoring")

        def start(code: "CodeType", *_: object) -> object:
            if id(code) not in known:
                known.add(id(code))
                started.append(code)
            return monitoring.DISABLE  # one report for each place is enough

        self.tool = free[0]
        monitoring.use_tool_id(self.tool, "pyfv")
        monitoring.register_callback(self.tool, monitoring.events.INSTRUCTION, start)
        monitoring.set_events(self.tool, monitoring.events.INSTRUCTION)
        monitoring.restart_events()  # an earlier block can have the same function

    def __exit__(self, *_: object) -> None:
        sys.monitoring.set_events(self.tool, 0)
        sys.monitoring.free_tool_id(self.tool)


def main(request: str, answer: str) -> None:
    with open(request, "rb") as file:
        asked = marshal.load(file)
    run, process = Run(), os.getpid()
    sys.argv[:] = ["pyfv"]
    if not asked["is_alone"]:
        load_pyfv(asked["own_path"])
    if asked["limits"]:
        set_limits(asked["limits"])
    finders, hooks = [*sys.meta_path], [*sys.path_hooks]
    prefix, limit = sys.pycache_prefix, sys.getrecursionlimit()
    sys.path[:] = asked["path"]
    try:
        if asked["function"] is None:
            import_all(run, asked["modules"])
        else:
            # Python does not notice each change of a file, so it can use old bytecode. This folder
            # is new, so Python compiles the source of each module again.
            sys.pycache_prefix = f"{request}.cache"
            note_units(run)
            run_project(run, asked)
    except OutcomeError as error:
        run.failure = str(error)
    if os.getpid() != process:  # `os.fork` made a second process
        os._exit(1)
    # From here, the project does not run any more. It could change these values. For example, some
    # tools change the code of each module during its import, and py-fv must stay the same.
    sys.meta_path[:], sys.path_hooks[:], sys.pycache_prefix = finders, hooks, prefix
    sys.path_importer_cache.clear()
    sys.setrecursionlimit(limit)
    load_pyfv(asked["own_path"])
    sys.path[:] = asked["path"]
    sys.modules[asked["check"]].check(run, asked["content"], request, answer)


def load_pyfv(path: list[str]) -> None:
    """Load exactly this copy of py-fv, and its libraries from the path of the checker."""
    if "pyfv" in sys.modules:
        return
    sys.path[:] = path
    from importlib.util import module_from_spec, spec_from_file_location

    file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "__init__.py")
    spec = spec_from_file_location("pyfv", file)
    assert spec and spec.loader
    sys.modules["pyfv"] = module_from_spec(spec)
    spec.loader.exec_module(sys.modules["pyfv"])
    __import__("pyfv.trial")  # it also loads `worker.py`


def note_units(run: Run) -> None:
    def note(event: str, arguments: "tuple[Any, ...]") -> None:
        if event == "exec":
            try:
                caller = sys._getframe(1)
            except ValueError:  # a function in C called it
                return
            name = caller.f_globals.get("__name__", "")
            run.units.append((arguments[0], caller.f_code.co_filename, name))

    sys.addaudithook(note)


def run_project(run: Run, asked: "dict[str, Any]") -> None:
    is_alone, (module, name) = asked["is_alone"], asked["function"]
    if is_alone:
        with Watch(run.at_import):
            import_all(run, asked["modules"])
    else:  # here, a module can call its own function during the import
        import_all(run, asked["modules"])
    if run.module is not None:
        return
    run.function = getattr(sys.modules.get(module), name, None)
    if run.function is None:
        return
    for known in asked["files"]:
        if known in sys.modules:
            run.names[known] = {**getattr(sys.modules[known], "__dict__", {})}
    limit, less = sys.getrecursionlimit(), 0
    if is_alone:
        sys.setrecursionlimit(limit + MORE)
    else:
        less = min(LESS, limit // 2)  # the project can have a very low limit
    with Watch(run.at_call):
        call_all(run, asked, less)


def import_all(run: Run, modules: list[str]) -> None:
    for module in modules:
        try:
            __import__(module)
        except BaseException as error:
            run.module, run.error = module, error
            return


def call_all(run: Run, asked: "dict[str, Any]", frames: int) -> None:
    if frames:
        return call_all(run, asked, frames - 1)
    for positions, names in asked["calls"]:
        run.outcomes.append(outcome_of(run, positions, names, asked["limit_errors"]))


def outcome_of(
    run: Run, positions: "list[Any]", names: "dict[str, Any]", limit_errors: list[int]
) -> Data:
    def is_known(cls: type) -> bool:
        run.classes[id(cls)] = name_of(cls), cls
        return True  # `trial.py` checks each class later

    try:
        value = run.function(*positions, **names)
    except BaseException as error:
        run.error = error
        is_limit = isinstance(error, OSError) and error.errno in limit_errors
        if is_limit or isinstance(error, MemoryError):
            reason = "it needs more memory or output than the limits permit"
            raise OutcomeError(reason) from error
        return raised(error)
    return returned(value, is_known)


if __name__ == "__main__":
    main(*sys.argv[1:])
