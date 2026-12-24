"""List the repository files that a specification consists of, with a hash of each.

py-fv reads a model as text, and it finds each name through the `import` statements. So the files
of these modules are the complete meaning of the model. Each file must belong to the compared
version of the repository or to an installed package. Without this rule, a change in another
folder could stay unnoticed.

Only Python knows which file an `import` loads, because a program can change this. So py-fv
imports each version in a process of its own, and then it looks at the loaded modules.
"""

import ast
import hashlib
import json
import sys
import sysconfig
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from functools import cache
from importlib import metadata
from importlib.machinery import BuiltinImporter, FrozenImporter, ModuleSpec, PathFinder
from importlib.util import spec_from_file_location
from pathlib import Path
from types import ModuleType
from typing import Any
from urllib.parse import urlsplit
from urllib.request import url2pathname

from pyfv.source import Module, imports, package_of, read

type Snapshot = dict[str, tuple[str, str]]  # module or file -> (path from the project, hash)

# This takes the place of a hash, if the version has no file of its own.
MISSING = "this version does not have the file"

STANDARD = {Path(sysconfig.get_path(name)).resolve() for name in ("stdlib", "platstdlib")}


# --- Versions of the repository --------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Tree:
    """One version of the repository, and how Python starts in it."""

    root: Path
    project: Path
    tracked: frozenset[str]  # the files in git
    search_path: tuple[str, ...]  # before the program runs, because it can change `sys.path`
    folder: Path  # the current directory
    new: "Tree | None" = None  # the checked version, if this is a copy with other files

    def moved_to(self, root: Path, tracked: frozenset[str]) -> "Tree":
        """Use the same folders in another copy, also for shared code outside the project."""
        copy = replace(self, root=root, tracked=tracked, new=self)
        folders = [(folder, copy.twin(Path(folder))) for folder in self.search_path]
        project, folder = path_in(self.root, self.project), path_in(self.root, self.folder)
        if project is None:
            raise RuntimeError(f"{self.project} is not in this git repository")
        return replace(
            copy,
            project=root / project,
            folder=root / folder if folder else self.folder,
            search_path=tuple(str(twin or folder) for folder, twin in folders),
        )

    def twin(self, path: Path) -> Path | None:
        """Return the place in this copy for a path of the new version.

        Return None for a path that belongs to no version, for example a virtual environment.
        """
        inside = path_in(self.new.root, path) if self.new else None
        if self.new is None or inside is None:
            return None
        is_part = is_in_git(inside, self.new.tracked) or (self.root / inside).exists()
        return self.root / inside if is_part else None


def path_in(root: Path, path: Path) -> Path | None:
    """Return a path from the root, or None if it is outside.

    Links in the repository stay in the path, because another version can have other links.
    """
    path = path.absolute()
    if ".." in path.parts:
        end = len(path.parts) - path.parts[::-1].index("..")
        path = Path(*path.parts[:end]).resolve().joinpath(*path.parts[end:])
    if path.resolve().is_relative_to(root):
        for parent in reversed([path, *path.parents]):
            if (real := parent.resolve()).is_relative_to(root):
                return real.relative_to(root) / path.relative_to(parent)
    return None


def is_in_git(inside: Path, tracked: frozenset[str]) -> bool:
    """Return True for a file in git, a folder with such files, and a path through a link."""
    name = inside.as_posix()
    parents = {parent.as_posix() for parent in inside.parents}
    return any(
        name in (file, ".") or file.startswith(f"{name}/") or file in parents for file in tracked
    )


@dataclass(frozen=True, slots=True)
class OldFiles:
    """Correct an import hook that knows only the new version, for example of setuptools."""

    hook: Any
    copy: Tree

    def find_spec(
        self, name: str, path: Sequence[str] | None = None, target: ModuleType | None = None
    ) -> ModuleSpec | None:
        spec: ModuleSpec | None = self.hook.find_spec(name, path, target)
        file = self.copy.twin(Path(spec.origin)) if spec and spec.origin else None
        if spec is None or file is None:
            return spec
        folders = None if spec.submodule_search_locations is None else [str(file.parent)]
        found = spec_from_file_location(name, file, submodule_search_locations=folders)
        return found if file.exists() else None


@dataclass(frozen=True, slots=True)
class GeneratedFiles:
    """Find files that are not in git, for example `_version.py`. A copy does not have them."""

    copy: Tree

    def find_spec(
        self, name: str, path: Sequence[str] | None = None, target: ModuleType | None = None
    ) -> ModuleSpec | None:
        root, new = self.copy.root, self.copy.new
        if new is None:
            return None
        inner = [Path(p).relative_to(root) for p in path or () if Path(p).is_relative_to(root)]
        folders = [str(new.root / folder) for folder in inner] if path else list(new.search_path)
        spec = PathFinder.find_spec(name, folders)
        inside = path_in(new.root, Path(spec.origin)) if spec and spec.origin else None
        return spec if inside and not is_in_git(inside, new.tracked) else None


def enter(copy: Tree) -> None:
    """Let this process import the files of a copy. It must not have imported the project yet."""
    standard = (BuiltinImporter, FrozenImporter, PathFinder)
    hooks = [
        hook if any(hook is known for known in standard) else OldFiles(hook, copy)
        for hook in sys.meta_path
    ]
    sys.path[:] = copy.search_path
    sys.meta_path[:] = [*hooks, GeneratedFiles(copy)]


# --- Files of a specification ----------------------------------------------------------------


def fingerprint(path: Path) -> str:
    """Hash a file. Comments and formatting do not change the hash of Python code."""
    content = path.read_bytes()
    if path.suffix == ".py":
        content = ast.dump(ast.parse(content)).encode()
    return hashlib.sha256(content).hexdigest()


def take(tree: Tree, modules: Iterable[str]) -> Snapshot:
    """Return the files of these modules, and of all modules that they import.

    This process must have imported this version.
    """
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
    """Return the file of a loaded module, if a pull request can change it. Else return None."""
    file = Module(module).path
    return repository_file(tree, module, file) if file else None


def shown(tree: Tree, path: Path) -> str:
    """Return a path from the project. It is the same in each version."""
    for version in (tree, tree.new):
        if version and path.is_relative_to(version.root):
            return str(path.relative_to(version.project.resolve(), walk_up=True))
    return str(path)


def repository_file(tree: Tree, module: str, file: Path) -> Path | None:
    """Return the real path of a file that a pull request can change, or None.

    Reject a file if py-fv cannot find its base version. But the base version itself can use such
    a file, because a pull request must be able to correct this. A person reviews that change.
    """
    path = file.resolve()
    package = installed_copies((tree.new or tree).root).get(path)
    if path.is_relative_to(tree.root) and not package:
        inside = path.relative_to(tree.root)
        ignored = is_installed(path, inside) and inside.as_posix() not in tree.tracked
        return None if ignored else path
    if not package and (is_installed(path, path) or is_installed(file, file)):
        return None
    if tree.new:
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
