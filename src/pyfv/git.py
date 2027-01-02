"""Read the versions of a project from git."""

import os
import subprocess
import tempfile
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

# git sets these variables for its hooks. They would replace the repository of the folder.
LOCAL = {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX", "GIT_COMMON_DIR"}
LOCAL |= {"GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE"}

SETTINGS = ["-c", f"core.hooksPath={os.devnull}", "-c", "submodule.recurse=false"]
SETTINGS += ["-c", "core.sparseCheckout=false"]  # the base version needs all files
SUBMODULE = "160000"


class GitError(Exception):
    """git cannot do this."""


@dataclass(frozen=True, slots=True)
class Checkout:
    """The version in a folder."""

    head: str  # the commit
    place: str  # the path of the folder from the root of the repository
    changes: tuple[str, ...]  # the files that are not as in this commit


def environment() -> dict[str, str]:
    """Return the environment without the variables of a git hook."""
    own = {name: value for name, value in os.environ.items() if name not in LOCAL}
    return {**own, "GIT_LFS_SKIP_SMUDGE": "1"}  # use a local LFS file, but do not download one


def git(directory: Path, *arguments: str, stdin: str = "", codes: tuple[int, ...] = (0,)) -> str:
    """Return the output. The program can end with one of these exit codes."""
    command = ["git", *SETTINGS, *arguments]
    given = stdin.encode(errors="surrogateescape")
    result = subprocess.run(
        command, cwd=directory, env=environment(), input=given, capture_output=True, check=False
    )
    if result.returncode not in codes:
        name = next(word for word in arguments if not word.startswith("-"))
        raise GitError(f"git {name}: {result.stderr.decode(errors='replace').strip()}")
    return result.stdout.decode(errors="surrogateescape")


def files(directory: Path, *arguments: str) -> frozenset[str]:
    """Return the output of a git command that lists files with the option `-z`."""
    return frozenset(filter(None, git(directory, *arguments, "-z").split("\0")))


def checkout_of(directory: Path) -> Checkout:
    """Compare the complete repository with HEAD. This leaves out the files that git ignores."""
    root = root_of(directory)
    place = directory.resolve().relative_to(root.resolve()).as_posix()
    changes = tuple(sorted(set(changes_in(root))))
    return Checkout(git(root, "rev-parse", "HEAD").strip(), place, changes)


def root_of(directory: Path) -> Path:
    return Path(git(directory, "rev-parse", "--show-toplevel").removesuffix("\n"))


def changes_in(root: Path) -> Iterator[str]:
    """Yield each difference between HEAD and a repository with all its submodules."""
    options = ("--porcelain", "--no-renames", "--untracked-files=no", "--ignore-submodules=dirty")
    yield from (line[3:] for line in files(root, "--no-optional-locks", "status", *options))
    # A person can tell git not to look at a file. Then `status` does not show its changes.
    yield from (line[2:] for line in files(root, "ls-files", "-v") if line[0] != "H")
    yield from other_entries(root, files(root, "ls-files"))
    for name in submodules(root, "ls-files", "--stage"):
        inner = root / name
        # Without its own repository, git uses the outer one, and `status` shows no difference.
        if inner.is_dir() and root_of(inner).samefile(inner):
            yield from (f"{name}/{change}" for change in changes_in(inner))
        else:
            yield f"{name} (a submodule without its files)"


def other_entries(root: Path, tracked: frozenset[str]) -> Iterator[str]:
    """Yield what is in the folder, but not in git, and what git does not ignore.

    `git status` shows only ordinary files. But Python can also see a named pipe, a socket, an
    empty folder, and a folder that git cannot read.
    """
    parents = {""}
    for name in tracked:
        while (name := name.rpartition("/")[0]) not in parents:
            parents.add(name)
    folders = [""]
    while folders:
        inner, others = list[str](), dict[str, bool]()
        for folder in folders:
            try:
                entries = [(e.name, e.is_dir(follow_symlinks=False)) for e in scandir(root, folder)]
            except OSError:
                entries = []
            if not entries:
                yield f"{folder}/"
            for entry, is_folder in entries:
                name = f"{folder}/{entry}" if folder else entry
                if is_folder and name in parents:
                    inner.append(name)
                elif name not in tracked and name != ".git":
                    others[name] = is_folder
        for name in others.keys() - ignored(root, others):
            if others[name] and not name.endswith("/.git"):
                inner.append(name)
            else:
                yield name
        folders = inner


def scandir(root: Path, folder: str) -> list[os.DirEntry[str]]:
    with os.scandir(root / folder) as entries:
        return list(entries)


def ignored(root: Path, names: Iterable[str]) -> set[str]:
    """Return the names that git ignores. They are not in the index."""
    command = ("check-ignore", "--no-index", "-z", "--stdin")  # the index reads `*` as a pattern
    given = "".join(f"./{name}\0" for name in names)  # without `./`, a `:` has another meaning
    found = git(root, *command, stdin=given, codes=(0, 1)).split("\0")
    return {name.removeprefix("./") for name in found}


def common_version(directory: Path, ref: str) -> str:
    """Return the version in which the work on HEAD started. Reject a wrong or ambiguous one."""
    found = git(directory, "merge-base", "--all", ref, "HEAD").split()
    if len(found) > 1:
        raise GitError(
            f"HEAD and {ref} have {len(found)} common versions, for example after a hotfix that is "
            f"in both. Merge {ref} into this branch first"
        )
    is_shallow = git(directory, "rev-parse", "--is-shallow-repository").strip() == "true"
    if is_shallow and found[0] != git(directory, "rev-parse", f"{ref}^{{commit}}").strip():
        raise GitError(
            "the history is not complete, so the common version can be a wrong one. Use "
            "`git fetch --unshallow`"
        )
    return found[0]


def reason_against(root: Path) -> str | None:
    """Return the reason if this folder does not show the complete version."""
    if outer := git(root, "rev-parse", "--show-superproject-working-tree").strip():
        return (
            f"{root} is a submodule of {outer}. The versions of a pull request belong to {outer}. "
            "Use a clone of the submodule to check its own versions"
        )
    # `S` means that git does not expect the file on the disk.
    skipped = (line[2:] for line in files(root, "ls-files", "-v") if line[0] in "Ss")
    if missing := sorted(name for name in skipped if not os.path.lexists(root / name)):
        return (
            f"this is a sparse checkout. It does not contain {missing[0]}, for example. Use "
            "`git sparse-checkout disable`"
        )
    return None


@contextmanager
def checkout(source: Path, commit: str) -> Iterator[tuple[Path, list[str]]]:
    """Make a temporary checkout, and also return the submodules that are not available.

    An archive is not enough. It leaves out submodules, `.git` and the files with `export-ignore`.
    """
    added: list[tuple[Path, Path]] = []
    with tempfile.TemporaryDirectory(prefix="pyfv-") as directory:
        target = Path(directory).resolve()
        try:
            yield target, add(source, commit, target, added)
        finally:
            for repository, place in reversed(added):
                git(repository, "worktree", "remove", "--force", str(place))


def add(source: Path, commit: str, target: Path, added: list[tuple[Path, Path]]) -> list[str]:
    git(source, "worktree", "add", "--quiet", "--detach", str(target), commit)
    added.append((source, target))
    present = submodules(source, "ls-files", "--stage")
    missing = []
    for path, version in submodules(source, "ls-tree", "-r", commit).items():
        if (source / path / ".git").exists():
            try:
                inner = add(source / path, version, target / path, added)
                missing += [f"{path}/{name}" for name in inner]
            except GitError:
                missing.append(path)
        elif path not in present:  # else the new version works without its files too
            missing.append(path)
    return missing


def submodules(directory: Path, *listing: str) -> dict[str, str]:
    """Return the path and the commit of each submodule."""
    found = {}
    for line in files(directory, *listing):
        head, _, path = line.partition("\t")
        if head.startswith(SUBMODULE):
            found[path] = next(word for word in head.split()[1:] if len(word) >= 40)
    return found


def link_other_files(source: Path, target: Path) -> None:
    """Give a copy the files that are not in git, for example `_version.py`."""
    for name in files(source, "ls-files", "--others", "--directory", "--no-empty-directory"):
        link = target / name.rstrip("/")
        is_inside = link.parent.is_dir() and link.parent.resolve().is_relative_to(target)
        if is_inside and not os.path.lexists(link) and link.name != "__pycache__":
            link.symlink_to(source / name)
