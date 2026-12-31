"""Import the project in a process of its own, as a program in production does.

It is also the only place where py-fv calls a function of the project. For its own work, py-fv loads
many modules of Python. So an `import` that is missing in the project can work in a process of
py-fv, and nobody notices it. This file only uses modules that Python always loads at its start. It
loads py-fv after the last call, and then `trial.py` checks everything that happened. For a proof,
there is no call, and `worker.py` translates the project.

Other parts of py-fv can import this file.
"""

import sys

STARTED_WITH = {*sys.modules}  # Python itself loaded these modules

import _frozen_importlib as frozen  # noqa: E402
import _frozen_importlib_external as external  # noqa: E402
import marshal  # noqa: E402
import os  # noqa: E402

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
        inside = path_in(self.new, path, self.tracked)
        if inside is None or not is_in_git(inside, self.tracked, self.folders):
            return None
        return self.place(inside)

    def place(self, inside: str) -> str:
        """Return the place in this copy for a path from the root. A copy has its own links."""
        return without_dots(os.path.join(self.root, inside))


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


def without_dots(path: str) -> str:
    """Follow the links before each `..`, as the operating system does."""
    parts = path.split(os.sep)
    end = len(parts) - parts[::-1].index("..") if ".." in parts else 0
    start = os.path.realpath(os.sep.join(parts[:end])) if end else os.sep
    return os.path.normpath(os.path.join(start, *parts[end:]))


def path_in(root: str, path: str, tracked: "frozenset[str]" = frozenset()) -> str | None:
    """Return a path from the root, or None if it is outside.

    Links in the repository stay in the path, because another version can have other links. If
    such a link is in `tracked`, then a `..` after it stays too: it goes back from the target.
    """
    path = os.path.join(os.getcwd(), path)
    if not is_inside(root, os.path.realpath(path)):
        return None
    parts = path.split(os.sep)
    last = len(parts) - parts[::-1].index("..") if ".." in parts else 0
    place = os.sep
    for end, part in enumerate(parts[:last], 1):
        step = os.path.dirname(place) if part == ".." else os.path.join(place, part)
        if is_inside(root, step) and os.path.relpath(step, root) in tracked:
            return os.path.join(os.path.relpath(step, root), *parts[end:])
        place = os.path.realpath(step)
    path = without_dots(path)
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
        self.before = [*sys.meta_path], [*sys.path_hooks], sys.pycache_prefix
        self.limit = sys.getrecursionlimit()


class Watch:
    """Collect all code that runs, also through another name or in another thread.

    The model and the code must be independent. py-fv cannot read each code, so look at what runs.
    The start of a function is not enough. A generator or a thread can start during an import, and
    calculate the results later.
    """

    def __init__(self, started: "list[CodeType]", *, is_active: bool = True) -> None:
        self.started, self.is_active = started, is_active

    def __enter__(self) -> None:
        if not self.is_active:
            return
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
        if not self.is_active:
            return
        sys.monitoring.set_events(self.tool, 0)
        sys.monitoring.free_tool_id(self.tool)


def prepare(request: str) -> "tuple[Run, dict[str, Any]]":
    """Do everything before the import. The project must not see any of it."""
    with open(request, "rb") as file:
        asked = marshal.load(file)
    sys.argv[:] = ["pyfv"]
    if not asked["is_alone"]:
        load_pyfv(asked["own_path"])
    if asked["limits"]:
        set_limits(asked["limits"])
    run = Run()
    enter(asked["path"], Copy(*asked["copy"]) if asked["copy"] else None)
    compile_each_source()
    if asked["function"] is not None:
        note_units(run)
    if asked["is_alone"]:  # for example, Python does not load `os` with the option `-S`
        for name in {*sys.modules} - STARTED_WITH:
            del sys.modules[name]
    return run, asked


GET_CODE = external.SourceLoader.get_code
LIBRARY = os.path.dirname(os.__file__)  # py-fv never translates a function of these files


def compile_each_source() -> None:
    """Never use old bytecode, and write no new one.

    Python does not notice each change of a file. So new bytecode could hide the next change from
    your program. There are settings for this too, but the project can read them.
    """

    def get_code(self: "Any", name: str) -> "CodeType | None":
        path = self.get_filename(name)
        own = f"{LIBRARY}/{name.replace('.', '/')}"
        if path in (f"{own}.py", f"{own}/__init__.py"):
            return GET_CODE(self, name)
        code: CodeType = self.source_to_code(self.get_data(path), path)
        return code

    external.SourceLoader.get_code = get_code  # type: ignore[method-assign, assignment]


def finish(run: Run, asked: "dict[str, Any]", request: str, answer: str) -> None:
    """Load py-fv, and check what happened. From here, the project does not run any more.

    It could change these values. For example, some tools change the code of each module during its
    import, and py-fv must stay the same.
    """
    sys.meta_path[:], sys.path_hooks[:], sys.pycache_prefix = run.before
    external.SourceLoader.get_code = GET_CODE  # type: ignore[method-assign]
    sys.path_importer_cache.clear()
    sys.setrecursionlimit(run.limit)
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


def call(run: Run, asked: "dict[str, Any]") -> None:
    module, name = asked["function"]
    run.function = getattr(sys.modules.get(module), name, None)
    if run.function is None:
        return
    for known in asked["files"]:
        if known in sys.modules:
            run.names[known] = {**getattr(sys.modules[known], "__dict__", {})}
    limit, less = sys.getrecursionlimit(), 0
    if asked["is_alone"]:
        sys.setrecursionlimit(limit + MORE)
    else:
        less = min(LESS, limit // 2)  # the project can have a very low limit
    with Watch(run.at_call):
        call_all(run, asked, less)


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
    # No function starts the import. Python limits how many functions call each other, so the import
    # must be exactly as deep as in a program.
    request, answer = sys.argv[1:]
    run, asked = prepare(request)
    process, has_call = os.getpid(), asked["function"] is not None
    try:
        # In the second run, a module can call its own function during the import.
        with Watch(run.at_import, is_active=has_call and asked["is_alone"]):
            for module in asked["modules"]:
                try:
                    __import__(module)
                except BaseException as error:
                    run.module, run.error = module, error
                    break
        if has_call and run.module is None:
            call(run, asked)
    except OutcomeError as error:
        run.failure = str(error)
    if os.getpid() != process:  # `os.fork` made a second process
        os._exit(1)
    finish(run, asked, request, answer)
