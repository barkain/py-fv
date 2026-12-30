"""Import the project in a process of its own, as a program in production does.

It is also the only place where py-fv calls a function of the project. For its own work, py-fv loads
many modules of Python. So an `import` that is missing in the project can work in a process of
py-fv, and nobody notices it. This file only uses modules that Python always loads at its start. It
loads py-fv after the last call, and then `trial.py` checks everything that happened. For a proof,
there is no call, and `worker.py` translates the project.

Other parts of py-fv can import this file.
"""

import _frozen_importlib as frozen
import _frozen_importlib_external as external
import marshal
import os
import sys

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from importlib.machinery import ModuleSpec
    from types import CodeType, ModuleType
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


# --- The files of another version ------------------------------------------------------------


class Copy:
    """A copy of the repository with other files."""

    def __init__(self, root: str, new: str, tracked: "frozenset[str]") -> None:
        self.root, self.new = root, new  # the folder of the copy, and of the checked version
        self.tracked, self.folders = tracked, folders_of(tracked)  # of both versions

    def twin(self, path: str) -> str | None:
        """Return the place in this copy for a path of the new version.

        Return None for a path that is in no version, for example a virtual environment.
        """
        inside = path_in(self.new, path)
        if inside is None or not is_in_git(inside, self.tracked, self.folders):
            return None
        return os.path.normpath(os.path.join(self.root, inside))


def folders_of(tracked: "frozenset[str]") -> "frozenset[str]":
    folders = {"."}
    for file in tracked:
        while (file := file.rpartition("/")[0]) and file not in folders:
            folders.add(file)
    return frozenset(folders)


def is_in_git(inside: str, tracked: "frozenset[str]", folders: "frozenset[str]") -> bool:
    """Return True for a file in git, a folder with files in git, or a path through a link."""
    name = inside.replace(os.sep, "/")
    parts = name.split("/")
    is_through_link = any("/".join(parts[:end]) in tracked for end in range(1, len(parts)))
    return is_through_link or name in tracked or name in folders


def path_in(root: str, path: str) -> str | None:
    """Return a path from the root, or None if it is outside.

    Links in the repository stay in the path, because another version can have other links.
    """
    parts = os.path.join(os.getcwd(), path).split(os.sep)
    if ".." in parts:
        end = len(parts) - parts[::-1].index("..")
        parts = [os.path.realpath(os.sep.join(parts[:end])), *parts[end:]]
    path = os.path.normpath(os.sep.join(parts))
    if not is_inside(root, os.path.realpath(path)):
        return None
    inside, parent = ".", path
    while True:  # the highest folder in the root counts
        if is_inside(root, real := os.path.realpath(parent)):
            rest = os.path.relpath(path, parent)
            inside = os.path.normpath(os.path.join(os.path.relpath(real, root), rest))
        if parent == os.path.dirname(parent):
            return inside
        parent = os.path.dirname(parent)


def is_inside(root: str, path: str) -> bool:
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


class CopyFinder:
    """Let an import hook find the files of a copy.

    A hook can know only the paths of the new version. For example, this is true for a package
    that is installed as editable, and for a link in `site-packages`.
    """

    def __init__(self, hook: "Any", copy: Copy) -> None:
        self.hook, self.copy = hook, copy

    def __getattr__(self, name: str) -> "Any":
        return getattr(self.hook, name)  # for example `find_distributions`

    def find_spec(
        self,
        name: str,
        path: "Sequence[str] | None" = None,
        target: "ModuleType | None" = None,
    ) -> "ModuleSpec | None":
        place = self.copy.twin
        if self.hook is external.PathFinder:  # the copy can have files that the new one lacks
            path = [place(folder) or folder for folder in (sys.path if path is None else path)]
        spec: ModuleSpec | None = self.hook.find_spec(name, path, target)
        if spec is None:
            return None
        places = spec.submodule_search_locations
        if places is not None:
            moved = [place(folder) or folder for folder in places]
            places = moved if any(is_inside(self.copy.root, p) for p in moved) else places
        file = place(spec.origin) if spec.origin else None
        if file is None:
            spec.submodule_search_locations = places
            return spec
        found = external.spec_from_file_location(name, file, submodule_search_locations=places)
        return found if os.path.exists(file) else None


def enter(path: "Sequence[str]", copy: "Copy | None") -> None:
    """Let this process import the files of a version. It must not have imported any yet."""
    sys.path[:] = path
    if copy is not None:
        own = (frozen.BuiltinImporter, frozen.FrozenImporter)
        hooks = [hook if hook in own else CopyFinder(hook, copy) for hook in sys.meta_path]
        sys.meta_path[:] = hooks


# --- One process -----------------------------------------------------------------------------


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
    enter(asked["path"], Copy(*asked["copy"]) if asked["copy"] else None)
    # Python does not notice each change of a file, so it can use old bytecode. This folder is new,
    # so Python compiles the source of each module again.
    sys.pycache_prefix = f"{request}.cache"
    try:
        if asked["function"] is None:
            import_all(run, asked["modules"])
        else:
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
    if asked["is_alone"]:
        load_pyfv(asked["own_path"])
    sys.path[:] = asked["path"]
    sys.modules[asked["check"]].check(run, asked["content"], request, answer)


def load_pyfv(path: list[str]) -> None:
    """Load exactly this copy of py-fv, and its libraries from the path of the checker."""
    for name in [*sys.modules]:  # the project can use another copy, or only a part of it
        if name.partition(".")[0] == "pyfv":
            del sys.modules[name]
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
