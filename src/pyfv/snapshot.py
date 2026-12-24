"""List the repository files that a specification consists of, with a hash of each.

py-fv reads a model as text, and it finds each name through the `import` statements. So the files
of these modules are the complete meaning of the model. Each file must belong to the compared
version of the repository or to an installed package. Without this rule, a change in another
folder could stay unnoticed.
"""

import ast
import hashlib
import json
import sysconfig
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from functools import cache
from importlib import metadata
from importlib.machinery import (
    BYTECODE_SUFFIXES,
    EXTENSION_SUFFIXES,
    SOURCE_SUFFIXES,
    ExtensionFileLoader,
    FileFinder,
    SourceFileLoader,
    SourcelessFileLoader,
)
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from urllib.request import url2pathname

from pyfv.source import Module, imports, package_of, read

type Snapshot = dict[str, tuple[str, str]]  # module or file -> (path from the project, hash)

# This takes the place of a hash, if the base version has no file of its own.
MISSING = "the base version does not have this file"

STANDARD = {Path(sysconfig.get_path(name)).resolve() for name in ("stdlib", "platstdlib")}
LOADERS = [
    (ExtensionFileLoader, EXTENSION_SUFFIXES),
    (SourceFileLoader, SOURCE_SUFFIXES),
    (SourcelessFileLoader, BYTECODE_SUFFIXES),
]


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

    def moved_to(self, root: Path, tracked: frozenset[str]) -> "Tree":
        """Use the same folders in another copy, also for shared code outside the project."""

        def move(path: str | Path) -> Path:
            real = Path(path).resolve()
            return root / real.relative_to(self.root) if real.is_relative_to(self.root) else real

        folders = tuple(str(move(path)) for path in self.search_path)
        project, folder = move(self.project), move(self.folder)
        return Tree(root, project, tracked, folders, folder, self.repository)

    def locate(self, name: str) -> Path | None:
        """Find the file of a module. The new version is loaded, so Python knows its files."""
        loaded = Module(name).path
        if loaded and not self.is_base:
            return loaded
        if found := search(name, self.search_path):
            return found
        # An editable package can use another way to find its files.
        if loaded is None or not loaded.resolve().is_relative_to(self.repository):
            return None
        same = self.root / loaded.resolve().relative_to(self.repository)
        return same if same.exists() else loaded


def search(name: str, folders: Sequence[str]) -> Path | None:
    """Find the file of a module in the folders, in the same order as Python."""
    file = None
    for part in name.split("."):
        specs = [FileFinder(folder or ".", *LOADERS).find_spec(part) for folder in folders]
        found = [spec for spec in specs if spec]
        if module := next((spec for spec in found if spec.loader), None):
            file, folders = module.origin, module.submodule_search_locations or []
        else:  # a package without `__init__.py`
            file, folders = None, [f for s in found for f in s.submodule_search_locations or []]
    return Path(file) if file else None


def fingerprint(path: Path) -> str:
    """Hash a file. Comments and formatting do not change the hash of Python code."""
    content = path.read_bytes()
    if path.suffix == ".py":
        content = ast.dump(ast.parse(content)).encode()
    return hashlib.sha256(content).hexdigest()


def take(tree: Tree, modules: Iterable[str]) -> Snapshot:
    """Return the files of these modules, and of all modules that they import."""
    found: Snapshot = {}
    new, seen = list(modules), set[str]()
    while new:
        name = new.pop()
        if name in seen:
            continue
        seen.add(name)
        path = file_of(tree, name)
        if path is None:
            continue
        is_own = path.is_relative_to(tree.root)
        found[name] = (shown(tree, path), fingerprint(path) if is_own else MISSING)
        if is_own and path.suffix == ".py":
            new += imports(read(path.read_bytes()).tree, package_of(name, path))
    return found


def file_of(tree: Tree, module: str) -> Path | None:
    """Return the file of a module that a pull request can change, or None."""
    file = tree.locate(module)
    return repository_file(tree, module, file) if file else None


def shown(tree: Tree, path: Path) -> str:
    """Return a path from the project. It is the same in each version."""
    for root in (tree.root, tree.repository):
        if path.is_relative_to(root):
            project = root / tree.project.relative_to(tree.root)
            return str(path.relative_to(project, walk_up=True))
    return str(path)


def repository_file(tree: Tree, module: str, file: Path) -> Path | None:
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
    if not package and (is_installed(path, path) or is_installed(file, file)):
        return None
    if tree.is_base:
        return path
    if package:
        raise RuntimeError(f"the package {package} is installed as a copy. Install it as editable")
    raise RuntimeError(f"{module} is not in this git repository: {path}")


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
