"""Compare the specification of each case with the one in a base version.

The specification is the registration of the case and every repository file that its model and
rules depend on. This includes the shared types, because a proof assumes them. If the
specification is the same as in the base version, then the normal check already proves the new
code against the base model. If it is different, a person must approve the change.
"""

import io
import shutil
import subprocess
import sys
import tarfile
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pyfv.annotations import is_record
from pyfv.config import Case, System, read_cases, read_systems
from pyfv.prove import goals_for
from pyfv.snapshot import MISSING, Snapshot, Tree, file_of, fingerprint, shown, take
from pyfv.source import Untranslatable, load
from pyfv.tla import spec_files
from pyfv.translate import fresh, rules_of


@dataclass(frozen=True, slots=True)
class Comparison:
    case: str
    summary: str
    details: tuple[str, ...] = ()
    needs_approval: bool = False


class BaseError(Exception):
    """The base version cannot be read."""


def git(directory: Path, *arguments: str) -> bytes:
    result = subprocess.run(["git", *arguments], cwd=directory, capture_output=True, check=False)
    if result.returncode != 0:
        raise BaseError(f"git {arguments[0]}: {result.stderr.decode().strip()}")
    return result.stdout


def compare_with_base(project: Path, ref: str) -> tuple[str, list[Comparison]]:
    """Return the base commit, and one comparison for each case in either version.

    The modules of the new version must be loaded.
    """
    root = Path(git(project, "rev-parse", "--show-toplevel").decode().strip()).resolve()
    commit = git(project, "merge-base", ref, "HEAD").decode().strip()
    tracked = names(git(root, "ls-files", "-z"))
    new_tree = Tree(root, project, tracked, tuple(sys.path), Path.cwd(), root)
    with tempfile.TemporaryDirectory(prefix="pyfv-") as directory:
        archive = git(root, "archive", "--format=tar", commit)
        try:
            with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
                tar.extractall(directory, filter="data")
        except tarfile.TarError as error:
            raise BaseError(f"cannot copy the base version: {error}") from error
        tracked = names(git(root, "ls-tree", "-r", "-z", "--name-only", commit))
        base = new_tree.moved_to(Path(directory).resolve(), tracked)
        old, new = read_cases(base.project), read_cases(project)
        results = [compare_case(name, old.get(name), new[name], base, new_tree) for name in new]
        results += [
            Comparison(name, "CASE REMOVED", needs_approval=True) for name in old if name not in new
        ]
        before, after = read_systems(base.project), read_systems(project)
        for name in before | after:
            results.append(compare_system(name, before.get(name), after.get(name), base, new_tree))
    return commit, results


def names(output: bytes) -> frozenset[str]:
    return frozenset(output.decode(errors="surrogateescape").split("\0"))


def files_of(tree: Tree, references: Iterable[str | None]) -> Snapshot:
    return take(tree, [reference.partition(":")[0] for reference in references if reference])


def check_readable(references: Iterable[str]) -> None:
    """The comparison is about text. So the text must be the complete meaning of the model."""
    for reference in references:
        try:
            read_everything(load(reference))
        except (Untranslatable, RecursionError) as error:
            raise BaseError(f"py-fv cannot read {reference}: {error}") from error


def read_everything(target: Any) -> None:
    """Do the same work as the proof, without the solvers."""
    if is_record(target):
        rules_of(target, fresh(target, "value"))
    else:
        goals_for(target, target, None)


def compare_system(
    name: str, old: System | None, new: System | None, base: Tree, tree: Tree
) -> Comparison:
    if new is None:
        return Comparison(name, "SYSTEM REMOVED", needs_approval=True)
    if old is None:
        return Comparison(name, "NEW SYSTEM", ("review the specification and its .cfg file",))
    check_readable(new.operators.values())
    changes = [] if old == new else ["registration"]
    changes += changed_files(system_files(base, old), system_files(tree, new))
    if not changes:
        return Comparison(name, "SPECIFICATION UNCHANGED")
    return Comparison(name, "SPECIFICATION CHANGED", tuple(changes), needs_approval=True)


def system_files(tree: Tree, system: System) -> Snapshot:
    files = {
        str(file.relative_to(tree.project, walk_up=True)): fingerprint(file)
        for file in spec_files(tree.project, system)
    }
    operators = files_of(tree, system.operators.values())
    return operators | {name: (name, digest) for name, digest in files.items()}


def compare_case(name: str, old: Case | None, new: Case, base: Tree, tree: Tree) -> Comparison:
    after = files_of(tree, [new.model, new.rules])
    # Compare the paths too, because one file can have two module names.
    code = file_of(tree, new.code.partition(":")[0])
    if code and shown(tree, code) in {path for path, _ in after.values()}:
        details = (f"the model uses {shown(tree, code)}, so the model is not independent",)
        return Comparison(name, "MODEL DEPENDS ON THE CODE", details, needs_approval=True)
    check_readable([reference for reference in (new.model, new.rules) if reference])
    if old is None:
        return Comparison(name, "NEW CASE", ("review the model and its types",))

    before = files_of(base, [old.model, old.rules])
    changes = [f"registration: {k}" for k in ("code", "model", "rules") if old[k] != new[k]]
    changes += changed_files(before, after)
    if not changes:
        return Comparison(name, "MODEL UNCHANGED")
    if any(digest == MISSING for _, digest in before.values()):
        changes.append("The old model needs files that moved, so py-fv did not check it.")
    elif old.code == new.code:
        changes += check_old_model(name, before, after, base, tree)
    return Comparison(name, "MODEL CHANGED", tuple(changes), needs_approval=True)


def changed_files(before: Snapshot, after: Snapshot) -> list[str]:
    different = {
        entry[0]
        for module in before.keys() | after.keys()
        if before.get(module) != after.get(module)
        for entry in (before.get(module), after.get(module))
        if entry
    }
    return sorted(different)


def check_old_model(
    name: str, before: Snapshot, after: Snapshot, base: Tree, new: Tree
) -> list[str]:
    """Tell the reviewer if the new code still agrees with the old specification.

    This uses a copy of the new version, in which all files of the specification are the old ones.
    """
    listed = names(git(new.root, "ls-files", "-z", "--cached", "--others", "--exclude-standard"))
    with tempfile.TemporaryDirectory(prefix="pyfv-") as directory:
        copy = new.moved_to(Path(directory).resolve(), new.tracked)
        for file in filter(None, listed):
            source, target = new.root / file, copy.root / file
            if source.is_symlink() or source.is_file():
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target, follow_symlinks=False)
        for path, _ in after.values():
            (copy.project / path).unlink(missing_ok=True)
        for path in ("pyproject.toml", *(path for path, _ in before.values())):
            (copy.project / path).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(base.project / path, copy.project / path)
        copy.folder.mkdir(parents=True, exist_ok=True)
        result = run_cli(copy, "--only", name)
    if result.returncode == 0:
        return ["The new code agrees with the old specification."]
    if not result.stdout:
        error = (result.stderr.splitlines() or ["unknown error"])[-1]
        return [f"The new code does not run with the old specification: {error}"]
    return ["The new code does not agree with the old specification:", *result.stdout.splitlines()]


def run_cli(tree: Tree, *options: str) -> subprocess.CompletedProcess[str]:
    """Check a tree in a new process. Import py-fv first, because the tree can contain one too."""
    code = (
        f"import sys; from pyfv.cli import main; sys.path[:] = {list(tree.search_path)!r}; "
        "raise SystemExit(main())"
    )
    command = [sys.executable, "-P", "-B", "-c", code, str(tree.project), *options]
    return subprocess.run(command, cwd=tree.folder, capture_output=True, text=True, check=False)
