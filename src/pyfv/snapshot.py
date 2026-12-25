"""List the repository files that a specification consists of, with a hash of each.

py-fv reads a model as text. So the files that it reads are the complete meaning of the model
(`source.Proof.modules`). Each file must belong to the compared version of the repository or to an
installed package. Without this rule, a change in another folder could stay unnoticed.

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
from importlib.machinery import BuiltinImporter, FrozenImporter, ModuleSpec
from importlib.util import spec_from_file_location
from pathlib import Path
from types import ModuleType
from typing import Any
from urllib.parse import urlsplit
from urllib.request import url2pathname

from pyfv.source import Module, package_of


@dataclass(frozen=True, slots=True)
class File:
    """A file of a specification."""

    path: str  # from the project. An installed file has a complete path
    digest: str
    package: str = ""  # a relative import starts here, and one file can be in two packages
    is_installed: bool = False


type Snapshot = dict[str, File]  # module or file -> file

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
    options: tuple[str, ...] = ()  # the options of Python, for example `-O`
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

        Return None for a path that is in no version, for example a virtual environment.
        """
        inside = path_in(self.new.root, path) if self.new else None
        if self.new is None or inside is None:
            return None
        is_part = is_in_git(inside, self.new.tracked) or is_in_git(inside, self.tracked)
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
    """Return True for a file in git, a folder with files in git, or a path through a link."""
    is_through_link = any(parent.as_posix() in tracked for parent in inside.parents)
    return is_through_link or any(inside.as_posix() in s for s in (tracked, folders(tracked)))


@cache
def folders(tracked: frozenset[str]) -> frozenset[str]:
    return frozenset(parent.as_posix() for file in tracked for parent in Path(file).parents)


@dataclass(frozen=True, slots=True)
class CopyFinder:
    """Let an import hook find the files of a copy.

    A hook can know only the paths of the new version. For example, this is true for a package
    that is installed as editable, and for a link in `site-packages`.
    """

    hook: Any
    copy: Tree

    def __getattr__(self, name: str) -> Any:
        return getattr(self.hook, name)  # for example `find_distributions`

    def find_spec(
        self, name: str, path: Sequence[str] | None = None, target: ModuleType | None = None
    ) -> ModuleSpec | None:
        spec: ModuleSpec | None = self.hook.find_spec(name, path, target)
        if spec is None:
            return None
        places = spec.submodule_search_locations
        if places is not None:
            moved = [str(self.copy.twin(Path(place)) or place) for place in places]
            places = places if moved == list(places) else moved
        file = self.copy.twin(Path(spec.origin)) if spec.origin else None
        if file is None:
            spec.submodule_search_locations = places
            return spec
        found = spec_from_file_location(name, file, submodule_search_locations=places)
        return found if file.exists() else None


def enter(tree: Tree) -> None:
    """Let this process import the files of a version. It must not have imported any yet."""
    sys.path[:] = tree.search_path
    if tree.new is None:
        return
    sys.meta_path[:] = [
        hook if hook is BuiltinImporter or hook is FrozenImporter else CopyFinder(hook, tree)
        for hook in sys.meta_path
    ]


# --- Files of a specification ----------------------------------------------------------------


def fingerprint(content: bytes, *, is_python: bool) -> str:
    """Hash a file. Comments and formatting do not change the hash of Python code."""
    text = ast.dump(ast.parse(content)).encode() if is_python else content
    return hashlib.sha256(text).hexdigest()


def take(tree: Tree, modules: Iterable[str]) -> Snapshot:
    """Return the files of modules. This process must have imported this version."""
    found = {name: file_of(tree, name) for name in modules}
    return {name: file for name, file in found.items() if file}


def file_of(tree: Tree, name: str) -> File | None:
    """Return the file of a loaded module, or None if it has no file."""
    module = Module(name)
    if module.path is None:
        return None
    path, package = repository_file(tree, name, module.path), package_of(module)
    if path is None:
        # The code of a project can choose between two installed files, for example in `sys.path`.
        path = module.path.resolve()
        digest = fingerprint(path.read_bytes(), is_python=False)
        return File(str(path), digest, package, is_installed=True)
    is_own = path.is_relative_to(tree.root)
    digest = fingerprint(path.read_bytes(), is_python=True) if is_own else MISSING
    return File(shown(tree, path), digest, package)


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
