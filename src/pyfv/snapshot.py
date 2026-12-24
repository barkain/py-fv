"""List the repository files that a module depends on, with a hash of each.

A new process loads and translates the models, as the proof does. So it sees the files that
Python really uses, also if a new file hides an old one or if a type reads a file later. Each file
must belong to the compared version of the repository or to an installed package. Without this
rule, a change in another folder could stay unnoticed.
"""

import ast
import contextlib
import hashlib
import json
import os
import subprocess
import sys
import sysconfig
from dataclasses import dataclass
from functools import cache
from importlib import metadata
from pathlib import Path
from types import FrameType
from typing import Any
from urllib.parse import urlsplit
from urllib.request import url2pathname
from zoneinfo import TZPATH

from pyfv.config import load
from pyfv.prove import goals_for
from pyfv.translate import fresh, rules_of

type Snapshot = dict[str, tuple[str, str]]  # module or file -> (path from the project, hash)
type Target = tuple[str, str | None]  # a model or a class, and its rules

# This takes the place of a hash, if the base version has no file of its own.
MISSING = "the base version does not have this file"

# These folders belong to Python or to the operating system.
PACKAGE = Path(__file__).resolve().parent
STANDARD = {
    Path(folder).resolve()
    for folder in (sysconfig.get_path("stdlib"), sysconfig.get_path("platstdlib"), *TZPATH)
}

# The result of these actions can change without a change of a file that py-fv sees.
ACTIONS = {"subprocess.Popen", "os.system", "os.posix_spawn", "os.exec", "socket.connect"}
ACTIONS |= {"sqlite3.connect"}
EVENTS = ACTIONS | {"open", "os.listdir", "os.scandir"}


@dataclass(frozen=True, slots=True)
class Tree:
    """One version of the repository, and how Python runs in it."""

    root: Path
    project: Path
    tracked: frozenset[str]  # the files in git
    search_path: tuple[str, ...]
    folder: Path  # the current directory
    repository: Path  # the root of the new version

    @property
    def is_base(self) -> bool:
        return self.root != self.repository


def fingerprint(path: Path) -> str:
    """Hash a file, or the names in a folder. Comments and formatting of Python do not count."""
    if path.is_dir():
        names = sorted(item.name for item in path.iterdir() if item.name != "__pycache__")
        return hashlib.sha256(json.dumps(names).encode()).hexdigest()
    content = path.read_bytes()
    if path.suffix == ".py":
        content = ast.dump(ast.parse(content)).encode()
    return hashlib.sha256(content).hexdigest()


def run(module: str, tree: Tree, *arguments: str) -> subprocess.CompletedProcess[str]:
    """Run a part of py-fv in a tree. Import it first, because the tree can contain a py-fv too."""
    code = (
        f"import sys; from {module} import main; sys.path[:] = {list(tree.search_path)!r}; "
        "raise SystemExit(main())"
    )
    command = [sys.executable, "-P", "-B", "-c", code, *arguments]
    return subprocess.run(command, cwd=tree.folder, capture_output=True, text=True, check=False)


def take(tree: Tree, targets: list[Target]) -> Snapshot:
    """Return the files that the targets depend on."""
    result = run("pyfv.snapshot", tree, str(tree.project), json.dumps(targets))
    if result.returncode != 0:
        reason = (result.stderr.strip().splitlines() or ["unknown error"])[-1]
        raise RuntimeError(f"cannot load {', '.join(name for name, _ in targets)}: {reason}")
    loaded, opened, actions = json.loads(result.stdout.splitlines()[-1])
    if actions and not tree.is_base:
        raise RuntimeError(f"a model uses {actions[0]}, so py-fv cannot compare its result")
    found: Snapshot = {action: (action, MISSING) for action in actions}
    files: list[tuple[str | None, str, bool]] = [(name, f, True) for name, f in loaded.items()]
    files += [(None, file, by_project) for file, by_project in opened.items()]
    for name, file, by_project in files:
        path = repository_file(tree, name, Path(file), by_project)
        if path is None:
            continue
        is_own = path.is_relative_to(tree.root)
        shown = str(path)
        if is_own or path.is_relative_to(tree.repository):
            root = tree.root if is_own else tree.repository
            project = root / tree.project.relative_to(tree.root)
            shown = str(path.relative_to(project, walk_up=True))
        found[name or shown] = (shown, fingerprint(path) if is_own else MISSING)
    return found


def repository_file(tree: Tree, module: str | None, file: Path, by_project: bool) -> Path | None:
    """Return the real path of a file that a pull request can change, or None.

    Reject a file if py-fv cannot find its base version. But the base version itself can use such
    a file, because a pull request must be able to correct this. A person reviews that change.
    """
    path = file.resolve()
    package = installed_copies(tree.repository).get(path)
    if path.is_relative_to(tree.root) and not package:
        inside = path.relative_to(tree.root)
        ignored = is_installed(path, inside) and inside.as_posix() not in tree.tracked
        return None if ignored else path
    if not package and (is_installed(path, path) or is_installed(file, file) or not by_project):
        return None
    if tree.is_base:
        return path
    if package:
        raise RuntimeError(f"the package {package} is installed as a copy. Install it as editable")
    user = module or "a file that the model reads"
    raise RuntimeError(f"{user} is not in this git repository: {path}")


def is_installed(path: Path, folders: Path) -> bool:
    is_package = not {"site-packages", "dist-packages"}.isdisjoint(folders.parts)
    return is_package or any(path.is_relative_to(folder) for folder in STANDARD)


@cache
def installed_copies(repository: Path) -> dict[Path, str]:
    """Return the files of packages that are copies of a folder in the repository."""
    files: dict[Path, str] = {}
    for package in metadata.distributions():
        source: dict[str, Any] = json.loads(package.read_text("direct_url.json") or "{}")
        url = urlsplit(source.get("url", ""))
        is_copy = url.scheme == "file" and not source.get("dir_info", {}).get("editable")
        if is_copy and Path(url2pathname(url.path)).resolve().is_relative_to(repository):
            for file in package.files or ():
                files[Path(str(package.locate_file(file))).resolve()] = package.name
    return files


def translate(target: Any, rules: Any) -> None:
    """Do the same work as the proof, without the solvers. This evaluates every type."""
    if isinstance(target, type):
        rules_of(target, fresh(target, "value"))
    else:
        goals_for(target, target, rules)


def is_called_by_project(frame: FrameType | None) -> bool:
    """Return False if py-fv or the import of an installed package does this."""
    while frame:
        name = frame.f_code.co_filename
        path = Path(name).resolve()
        if name.startswith("<frozen importlib") or path.is_relative_to(PACKAGE):
            return False
        if not name.startswith("<") and not is_installed(path, Path(name)):
            return True
        frame = frame.f_back
    return True  # the start of a thread


def main() -> None:
    opened: dict[str, bool] = {}  # file or folder -> code of the project reads it
    actions: set[str] = set()

    def watch(event: str, arguments: tuple[Any, ...]) -> None:
        by_project = event in EVENTS and is_called_by_project(sys._getframe(1))
        if event in ACTIONS and by_project:
            actions.add(event)
        is_read = event == "open" and arguments[2] & (os.O_WRONLY | os.O_RDWR) != os.O_WRONLY
        is_list = event in ("os.listdir", "os.scandir") and by_project
        if (is_read or is_list) and not isinstance(arguments[0], int):
            file = os.path.abspath(os.fsdecode(arguments[0] or "."))
            opened[file] = opened.get(file, False) or by_project

    project, targets = sys.argv[1], json.loads(sys.argv[2])
    sys.path.insert(0, project)
    sys.addaudithook(watch)
    for target, rules in targets:
        functions = load(target), load(rules) if rules else None
        with contextlib.suppress(Exception):  # the proof reports this error
            translate(*functions)
    loaded = {
        name: os.path.abspath(file)
        for name, module in list(sys.modules.items())
        if name.partition(".")[0] not in ("pyfv", "sitecustomize", "usercustomize")
        and (file := getattr(module, "__file__", None))
    }
    code = {*loaded.values(), *(file for file in opened if file.endswith(".pyc"))}
    files = [file for file in opened if os.path.isfile(file) or os.path.isdir(file)]
    data = {file: opened[file] for file in files if file not in code}
    print(json.dumps([loaded, data, sorted(actions)]))
