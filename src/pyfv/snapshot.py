"""List the repository files that a module depends on, with a hash of each.

A new process imports the modules. So it sees the files that Python really uses, also if a new
file hides an old one. Each file must belong to the compared version of the repository or to an
installed package. Without this rule, a change in another folder could stay unnoticed.
"""

import ast
import contextlib
import hashlib
import importlib
import inspect
import json
import os
import subprocess
import sys
import sysconfig
import typing
from dataclasses import dataclass
from functools import cache
from importlib import metadata
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from urllib.request import url2pathname

type Snapshot = dict[str, tuple[str, str]]  # module or file -> (path from the project, hash)

# This takes the place of a hash, if the base version has no file of its own for a module.
MISSING = "the base version does not have this file"

STANDARD = {Path(sysconfig.get_path(kind)).resolve() for kind in ("stdlib", "platstdlib")}


@dataclass(frozen=True, slots=True)
class Tree:
    """One version of the repository, and how Python runs in it."""

    root: Path
    project: Path
    tracked: frozenset[str]  # the files in git
    search_path: tuple[str, ...]
    folder: Path  # the current directory
    repository: Path  # the root of the new version


def fingerprint(path: Path) -> str:
    """Hash a file. Comments and formatting do not change the hash of Python code."""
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


def take(tree: Tree, modules: list[str]) -> Snapshot:
    result = run("pyfv.snapshot", tree, str(tree.project), *modules)
    if result.returncode != 0:
        reason = (result.stderr.strip().splitlines() or ["unknown error"])[-1]
        raise RuntimeError(f"cannot import {', '.join(modules)}: {reason}")
    loaded, opened = json.loads(result.stdout.splitlines()[-1])
    found: Snapshot = {}
    for name, file in [*loaded.items(), *((None, file) for file in opened)]:
        if path := repository_file(tree, name, Path(file)):
            is_own = path.is_relative_to(tree.root)
            start = tree.root if is_own else tree.repository
            project = start / tree.project.relative_to(tree.root)
            shown = str(path.relative_to(project, walk_up=True))
            found[name or shown] = (shown, fingerprint(path) if is_own else MISSING)
    return found


def repository_file(tree: Tree, module: str | None, file: Path) -> Path | None:
    """Return the real path of a file in the repository. Return None for an installed file."""
    path = file.resolve()
    if package := installed_copies(tree.repository).get(path):
        raise RuntimeError(f"the package {package} is installed as a copy. Install it as editable")
    if path.is_relative_to(tree.root):
        inside = path.relative_to(tree.root)
        ignored = is_installed(path, inside) and inside.as_posix() not in tree.tracked
        return None if ignored else path
    if path.is_relative_to(tree.repository) and not is_installed(path, path):
        return path
    if module and not is_installed(path, path) and not is_installed(file, file):
        raise RuntimeError(f"{module} is not in this git repository: {path}")
    return None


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


def evaluate_types(module: Any) -> None:
    """Evaluate the types in a module, because Python can do it later than the import."""
    for value in list(vars(module).values()):
        with contextlib.suppress(Exception):  # the proof reports a type that has an error
            if isinstance(value, typing.TypeAliasType):
                _ = value.__value__
            elif inspect.isfunction(value) or inspect.isclass(value):
                typing.get_type_hints(value)


def main() -> None:
    opened: set[str] = set()

    def watch(event: str, arguments: tuple[Any, ...]) -> None:
        if event == "open" and isinstance(arguments[0], str | bytes) and "r" in str(arguments[1]):
            opened.add(os.path.abspath(os.fsdecode(arguments[0])))

    project, *modules = sys.argv[1:]
    sys.path.insert(0, project)
    sys.addaudithook(watch)
    for module in modules:
        importlib.import_module(module)
    loaded = {
        name: os.path.abspath(file)
        for name, module in list(sys.modules.items())
        if name.partition(".")[0] not in ("pyfv", "sitecustomize", "usercustomize")
        and (file := getattr(module, "__file__", None))
    }
    for name, file in loaded.items():
        if not is_installed(Path(file), Path(file)):
            evaluate_types(sys.modules[name])
    code = {*loaded.values(), *(f for f in opened if f.endswith(".pyc"))}
    print(json.dumps([loaded, sorted(f for f in opened - code if os.path.isfile(f))]))
