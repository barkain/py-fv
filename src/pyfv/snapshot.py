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
import os
import re
import sysconfig
import tomllib
from collections.abc import Iterable
from contextlib import suppress
from dataclasses import dataclass, replace
from functools import cache
from importlib import metadata
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from urllib.request import url2pathname

from pyfv import plain
from pyfv.isolation import is_trusted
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
FROZEN = "<frozen "  # the name of a file that is inside of Python itself


# An absolute path in a longer text, such as an option.
PATH = re.compile(r"(?<![\w.~/-])/[^\s,;'\"]+")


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
        """Use the same folders in another copy, also for shared code outside the project.

        The copy must already contain its files, because its links can lead to other folders.
        """
        copy = plain.Copy(str(root), str(self.root), tracked | self.tracked)
        folders = [(folder, copy.twin(folder)) for folder in self.search_path]
        project, folder = (
            plain.path_in(copy.new, str(path), copy.tracked) for path in (self.project, self.folder)
        )
        if project is None:
            raise RuntimeError(f"{self.project} is not in this git repository")
        return replace(
            self,
            root=root,
            tracked=tracked,
            new=self,
            project=Path(copy.place(project)),
            folder=Path(copy.place(folder)) if folder else self.folder,
            search_path=tuple(twin or folder for folder, twin in folders),
        )

    def twin(self, path: Path) -> Path | None:
        """Return the place in this copy for a path of the new version.

        Return None for a path that is in no version, for example a virtual environment.
        """
        copy = copy_of(self)
        found = copy.twin(str(path)) if copy else None
        return Path(found) if found else None

    @property
    def parts_of_copy(self) -> tuple[str, str, frozenset[str]] | None:
        """Return what `plain.py` needs to find the files of this copy."""
        if self.new is None:
            return None
        return str(self.root), str(self.new.root), self.tracked | self.new.tracked

    def environment(self, variables: dict[str, str]) -> dict[str, str]:
        """Return the environment variables for this version.

        A program can find its files with an absolute path, for example in `PWD`. In a copy, such
        a path must lead to the copy.
        """
        if self.new is None:
            return variables
        return {
            name: os.pathsep.join(map(self.moved_text, value.split(os.pathsep)))
            for name, value in variables.items()
        }

    def moved_text(self, text: str) -> str:
        """Replace the paths of the new version in a text."""
        path = f"/{text.lstrip('/')}" if text.startswith("/") else text
        if os.path.isabs(path) and (place := self.twin(Path(path))):
            return text.removesuffix(path) + str(place)
        return PATH.sub(lambda found: str(self.twin(Path(found[0])) or found[0]), text)


@cache
def copy_of(tree: Tree) -> plain.Copy | None:
    return plain.Copy(*tree.parts_of_copy) if tree.parts_of_copy else None


def is_in_git(inside: Path, tracked: frozenset[str]) -> bool:
    return plain.is_in_git(inside.as_posix(), tracked, folders(tracked))


@cache
def folders(tracked: frozenset[str]) -> frozenset[str]:
    return plain.folders_of(tracked)


def path_in(tree: Tree, path: Path) -> Path | None:
    """Return a path from the root, or None if it is outside."""
    inside = plain.path_in(str(tree.root), str(path), tree.tracked)
    return None if inside is None else Path(inside)


def enter(tree: Tree) -> None:
    """Let this process import the files of a version. It must not have imported any yet."""
    plain.enter(tree.search_path, copy_of(tree))


# --- Files of a specification ----------------------------------------------------------------


def fingerprint(content: bytes, *, is_python: bool) -> str:
    """Hash a file. Comments and formatting do not change the hash of Python code."""
    text = meaning(ast.parse(content)).encode() if is_python else content
    return hashlib.sha256(text).hexdigest()


def meaning(node: Any) -> str:
    """Write a syntax tree as text. The text is the same in each version of Python.

    `ast.dump` is different. A new version can add a field, or leave out an empty one. So leave out
    each empty field here. Only the value `None` of a constant has a meaning. Python 3.12 also adds
    an empty text to some f-strings.
    """
    if isinstance(node, ast.JoinedStr):
        texts = [v for v in node.values if not (isinstance(v, ast.Constant) and v.value == "")]
        return f"JoinedStr({meaning(texts)})"
    if isinstance(node, list):
        return f"[{', '.join([meaning(item) for item in node])}]"
    if not isinstance(node, ast.AST):
        return ascii(node)  # `repr` depends on the version of Unicode
    is_constant = isinstance(node, ast.Constant | ast.MatchSingleton)
    fields = [
        f"{name}={meaning(value)}"
        for name, value in ast.iter_fields(node)
        if (value is not None and value != []) or (is_constant and name == "value")
    ]
    return f"{type(node).__name__}({', '.join(fields)})"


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
        if own := hidden_file(tree, name):
            raise RuntimeError(f"Python imports {name} from {module.path}, and not from {own}")
        # The code of a project can choose between two installed files, for example in `sys.path`.
        path = module.path.resolve()
        digest = fingerprint(path.read_bytes(), is_python=False)
        return File(str(path), digest, package, is_installed=True)
    is_own = path.is_relative_to(tree.root)
    digest = fingerprint(path.read_bytes(), is_python=True) if is_own else MISSING
    return File(shown(tree, path), digest, package)


def hidden_file(tree: Tree, module: str) -> Path | None:
    """Return a file in git for a module that Python loads from an installed package."""
    for folder in {str(tree.project): None, **dict.fromkeys(tree.search_path)}:
        for end in (".py", "/__init__.py"):
            file = Path(folder, f"{module.replace('.', '/')}{end}")
            inside = path_in(tree, file) if file.is_file() else None
            if inside and is_in_git(inside, tree.tracked):
                return file
    return None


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
    checked = tree.new or tree
    package = installed_copies(checked.root, checked.tracked).get(path)
    if path.is_relative_to(tree.root) and not package:
        inside = path.relative_to(tree.root)
        ignored = is_installed(path, inside) and not is_in_git(inside, tree.tracked)
        return None if ignored else path
    if not package and (is_installed(path, path) or is_installed(file, file)):
        return None
    if tree.new:
        return path
    if package:
        raise RuntimeError(f"the package {package} is installed as a copy. Install it as editable")
    raise RuntimeError(f"{module} is not in this git repository: {path}")


def installed_file(module: str) -> Path | None:
    """Return the file of a module if it is in a folder for installed packages."""
    path = Module(module).path
    path = path.resolve() if path else None  # an editable package can be a link
    return path if path and is_installed(path, path) else None


def is_installed(path: Path, folders: Path) -> bool:
    is_package = not {"site-packages", "dist-packages"}.isdisjoint(folders.parts)
    return is_package or any(path.is_relative_to(folder) for folder in STANDARD)


def is_library(file: str, tree: Tree) -> bool:
    """Return True for a file from Python, py-fv or an installed package.

    A file in git or in a submodule is never a library. A link can give it the path of a package.
    """
    if file.startswith(FROZEN) or is_trusted(file):
        return True
    real = Path(file).resolve()
    is_inside = real.is_relative_to(tree.root)
    if is_inside and is_in_git(real.relative_to(tree.root), tree.tracked):
        return False
    return is_installed(real, Path(file))


@cache
def installed_copies(repository: Path, tracked: frozenset[str]) -> dict[Path, str]:
    """Return the files of packages that are copies of a folder in the repository.

    `direct_url.json` tells the folder. But a package from an index does not have this file, so
    compare the name too. A job can build a package and install it from its own index.
    """
    files: dict[Path, str] = {}
    own_names = names_of_packages(repository, tracked)
    for package in metadata.distributions():
        source: dict[str, Any] = json.loads(package.read_text("direct_url.json") or "{}")
        url = urlsplit(source.get("url", ""))
        is_editable = source.get("dir_info", {}).get("editable")
        is_file = url.scheme == "file"
        is_from_here = is_file and Path(url2pathname(url.path)).resolve().is_relative_to(repository)
        # Only a real installation has the file `RECORD`. The folder `X.egg-info` is not one.
        is_unknown = not source and package.read_text("RECORD") is not None
        has_own_name = is_unknown and normal(str(package.name)) in own_names
        if (is_from_here and not is_editable) or has_own_name:
            for file in package.files or ():
                files[Path(str(package.locate_file(file))).resolve()] = package.name
    return files


def names_of_packages(repository: Path, tracked: frozenset[str]) -> set[str]:
    found = set[str]()
    for name in tracked:
        file = repository / name
        if file.name == "pyproject.toml" and file.is_file():
            with suppress(ValueError):  # not a correct TOML file
                project = tomllib.loads(file.read_text(errors="replace")).get("project")
                own = project.get("name") if isinstance(project, dict) else None
                found |= {normal(own)} if isinstance(own, str) else set()
    return found


def normal(package: str) -> str:
    return re.sub(r"[-_.]+", "-", package).lower()
