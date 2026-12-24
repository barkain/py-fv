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
from dataclasses import dataclass
from pathlib import Path

from pyfv.config import Case, System, read_cases, read_systems
from pyfv.snapshot import MISSING, Snapshot, Tree, fingerprint, run, take
from pyfv.tla import spec_files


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
    """Return the base commit, and one comparison for each case in either version."""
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
        base = base_tree(new_tree, Path(directory).resolve(), tracked)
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


def base_tree(new: Tree, root: Path, tracked: frozenset[str]) -> Tree:
    """Use the folders of the base version, also for shared code outside the project."""

    def moved(path: str | Path) -> Path:
        real = Path(path).resolve()
        old = root / real.relative_to(new.root) if real.is_relative_to(new.root) else real
        return old if old.exists() else Path(path)

    project = root / new.project.relative_to(new.root)
    search_path = tuple(str(moved(path)) for path in new.search_path)
    return Tree(root, project, tracked, search_path, moved(new.folder), new.root)


def compare_system(
    name: str, old: System | None, new: System | None, base: Tree, tree: Tree
) -> Comparison:
    if new is None:
        return Comparison(name, "SYSTEM REMOVED", needs_approval=True)
    if old is None:
        return Comparison(name, "NEW SYSTEM", ("review the specification and its .cfg file",))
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
    operators = take(tree, [(reference, None) for reference in system.operators.values()])
    return operators | {name: (name, digest) for name, digest in files.items()}


def compare_case(name: str, old: Case | None, new: Case, base: Tree, tree: Tree) -> Comparison:
    after, code = take(tree, [(new.model, new.rules)]), take(tree, [(new.code, None)])
    # Compare the paths too, because one file can have two module names.
    paths = {path for path, _ in after.values()}
    if new.code_module in after or code.get(new.code_module, ("",))[0] in paths:
        details = (f"{new.code_module} is loaded by the model, so the model is not independent",)
        return Comparison(name, "MODEL DEPENDS ON THE CODE", details, needs_approval=True)
    if old is None:
        return Comparison(name, "NEW CASE", ("review the model and its types",))

    before = take(base, [(old.model, old.rules)])
    changes = [f"registration: {k}" for k in ("code", "model", "rules") if old[k] != new[k]]
    changes += changed_files(before, after)
    if not changes:
        return Comparison(name, "MODEL UNCHANGED")
    if any(digest == MISSING for _, digest in before.values()):
        changes.append("The old model needs files that moved, so py-fv did not check it.")
    elif old.code == new.code:
        changes += check_old_model(name, code, before, base, tree)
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


def check_old_model(name: str, code: Snapshot, spec: Snapshot, base: Tree, tree: Tree) -> list[str]:
    """Tell the reviewer if the new code still agrees with the old model.

    The base tree gets the files of the new code, except files of the old specification.
    """
    protected = {path for path, _ in spec.values()}
    for path, _ in code.values():
        if path not in protected:
            (base.project / path).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(tree.project / path, base.project / path)
    result = run("pyfv.cli", base, str(base.project), "--only", name)
    if result.returncode == 0:
        different = {path for path, _ in set(code.values()) - set(spec.values())}
        if shared := ", ".join(sorted(different & protected)):
            return [f"The new code agrees with the old model if it uses the old {shared}."]
        return ["The new code still agrees with the old model."]
    lines = result.stdout.splitlines()[1:] or result.stderr.splitlines()[-1:]
    return ["The new code does not agree with the old model:", *lines]
