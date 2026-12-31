"""Notice each file that changes while the processes of a check import a project.

Each process must start with the same files. If the import of the code writes a file, a later
process can load another model, and nobody would see it. So this module asks the file system for
the state of each file before and after the processes. It reads no content, and it needs no git.
"""

import os
import site
import stat
import sys
import sysconfig
import tempfile
import time
from collections.abc import Iterable, Iterator
from contextlib import suppress
from importlib.machinery import all_suffixes
from pathlib import Path

from pyfv.config import ProgramError

type State = dict[str, tuple[int, ...]]  # path -> what the file system tells about it

NOTHING = ()  # the state of a broken link, or of a folder that py-fv cannot read
SKIPPED = {".git", "__pycache__"}
CACHE = "CACHEDIR.TAG"  # tools mark a folder with this file, if its content can disappear
SUFFIXES = tuple(all_suffixes())
OUTPUT = (1, 2)  # a file with the output of py-fv itself always changes
MOST_NAMES = 5


class FilesChanged(ProgramError):
    """The processes of a check could load different files."""


class Watch:
    """The files of a project before its import."""

    def __init__(self, root: Path, project: Path, search_path: Iterable[str]) -> None:
        self.root = root
        self.own = tuple(dict.fromkeys((str(root), str(repository_of(project)))))
        self.other = tuple(search_path)
        self.start = time.time_ns()
        self.before = self.state()

    def state(self) -> State:
        found: State = {}
        seen = set(places([*other_folders(), *OUTPUT])) - set(places(self.own))
        for folder in self.own:
            add_folder(folder, found, seen, is_own=True)
        for folder in self.other:
            add_folder(folder, found, seen, is_own=False)
        return found

    def reject_changes(self, loaded: Iterable[str]) -> None:
        if problem := self.problem(loaded):
            raise FilesChanged(problem)

    def problem(self, loaded: Iterable[str] = ()) -> str | None:
        """Tell which files changed. A loaded file can also be in a folder that is not watched."""
        after = self.state()
        found = set[str]()
        if after != self.before:
            found = {path for path, _ in self.before.items() ^ after.items()}
        for file in loaded:
            with suppress(OSError):
                status = os.stat(file)
                is_new = status.st_ctime_ns >= self.start
                if is_new and state_of(status) not in after.values():
                    found.add(file)
        if not found:
            return None
        names = sorted(self.shown(path) for path in found)
        more = f" and {len(names) - MOST_NAMES} more" if len(names) > MOST_NAMES else ""
        return (
            f"files changed during the import of the project: {', '.join(names[:MOST_NAMES])}{more}"
            ". Each process of a check must find the same files"
        )

    def shown(self, path: str) -> str:
        is_own = any(Path(path).is_relative_to(folder) for folder in self.own)
        return os.path.relpath(path, self.root) if is_own else path


def repository_of(project: Path) -> Path:
    """Return the folder with the repository. Without a repository, this is the project."""
    folder = project.resolve()
    return next((p for p in (folder, *folder.parents) if os.path.lexists(p / ".git")), folder)


def other_folders() -> list[str]:
    """Return the folders of Python, of the installed packages, and for temporary files."""
    found = [sysconfig.get_path(name) for name in ("stdlib", "platstdlib", "purelib", "platlib")]
    found += [*site.getsitepackages(), site.getusersitepackages(), tempfile.gettempdir()]
    return found + ([sys.prefix] if sys.prefix != sys.base_prefix else [])


def places(files: Iterable[str | int]) -> Iterator[tuple[int, int]]:
    """Return what identifies a file or a folder. Two paths can lead to the same one."""
    for file in files:
        with suppress(OSError):
            status = os.stat(file)
            yield status.st_dev, status.st_ino


def add_folder(start: str, found: State, seen: set[tuple[int, int]], *, is_own: bool) -> None:
    """Add all files of a folder, also through links, but not the ones in `seen`.

    A folder of the search path is perhaps not a part of the project (`is_own`). Then only the
    names are important that Python can import.
    """
    folders = [start]
    while folders:
        folder = folders.pop()
        try:
            status = os.stat(folder)
            place = status.st_dev, status.st_ino
            if not stat.S_ISDIR(status.st_mode):  # for example, a ZIP file in the search path
                found[folder] = state_of(status)
                continue
            entries = [] if place in seen else [*os.scandir(folder)]
        except OSError:
            found[folder] = NOTHING
            continue
        if folder != start and any(entry.name == CACHE for entry in entries):
            continue
        found[folder] = place
        seen.add(place)
        for entry in entries:
            path = entry.path
            try:
                is_folder = entry.is_dir()
                is_important = is_own or can_import(entry.name, is_folder=is_folder)
                if entry.name in SKIPPED or not is_important:
                    continue
                if is_folder:
                    folders.append(path)
                elif ((status := entry.stat()).st_dev, status.st_ino) not in seen:
                    found[path] = state_of(status)
            except OSError:
                found[path] = NOTHING


def can_import(name: str, *, is_folder: bool) -> bool:
    return name.isidentifier() if is_folder else name.endswith(SUFFIXES)


def state_of(status: os.stat_result) -> tuple[int, ...]:
    own = status.st_mode, status.st_dev, status.st_ino
    if not stat.S_ISREG(status.st_mode):  # the times of a device or a pipe can always change
        return own
    # A program can set the other time (`st_mtime_ns`), for example with `shutil.copy2`.
    return *own, status.st_size, status.st_mtime_ns, status.st_ctime_ns
