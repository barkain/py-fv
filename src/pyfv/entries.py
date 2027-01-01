"""Notice each file that appears in a project, or disappears, while the workers run.

`Changes` in `plain.py` looks at each action that Python reports. But Python does not report all of
them, for example `os.mkfifo`. So py-fv itself also compares the names of all files. It needs no
folders, because Python reports each new one.
"""

import os
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

from pyfv.plain import text_of_changes


class Entries:
    """The files in a project before the first worker starts."""

    def __init__(self, root: Path) -> None:
        self.root = str(root)
        self.before = entries_of(self.root)

    def problem(self) -> str | None:
        """Return a text with all files that are new, missing or replaced."""
        found = {path for path, _ in self.before.items() ^ entries_of(self.root).items()}
        return (
            text_of_changes(os.path.relpath(path, self.root) for path in found) if found else None
        )


def entries_of(root: str) -> dict[str, int]:
    """Return the inode of each file, link and named pipe. This reads only the folders."""
    found: dict[str, int] = {}
    folders = [root]
    while folders:
        folder = folders.pop()
        # Nobody can import a file from a folder that py-fv cannot read.
        with suppress(OSError), opened(folder) as place, os.scandir(place) as entries:
            for entry in entries:
                path = os.path.join(folder, entry.name)
                if entry.is_dir(follow_symlinks=False):
                    if entry.name != ".git":  # py-fv itself uses git
                        folders.append(path)
                elif not is_bytecode(entry):
                    found[path] = entry.inode()
    return found


def is_bytecode(entry: os.DirEntry[str]) -> bool:
    """Python can write such a file at any time, and then it has a content."""
    return entry.name.endswith(".pyc") and entry.stat(follow_symlinks=False).st_size > 0


@contextmanager
def opened(folder: str) -> Iterator[int | str]:
    """Open a folder. If possible, this does not change the time of its last access."""
    try:
        number = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOATIME)
    except (AttributeError, PermissionError):  # only Linux has this, and only for the owner
        yield folder
        return
    try:
        yield number
    finally:
        os.close(number)
