"""Compare the specification of each case with the one in a base version.

The specification is the registration of the case and every repository file that py-fv reads for
its model and rules. This includes the shared types, because a proof assumes them. If the
specification is the same as in the base version, then the normal check already proves the new
code against the base model. If it is different, a person must approve the change.

py-fv does the same work for both versions, each in a process of its own (`worker`). This process
imports neither of them.
"""

import os
import shutil
import tempfile
from contextlib import suppress
from dataclasses import dataclass, replace
from pathlib import Path

from pyfv.config import Case, ProgramError, System, read_cases, read_systems
from pyfv.git import checkout, common_version, files, git, link_other_files, reason_against
from pyfv.proving import decide
from pyfv.snapshot import MISSING, File, Snapshot, Tree, fingerprint
from pyfv.tla import spec_files
from pyfv.worker import Cases, Described, Specification, Systems, run


@dataclass(frozen=True, slots=True)
class Comparison:
    case: str
    summary: str
    details: tuple[str, ...] = ()
    needs_approval: bool = False


class BaseError(Exception):
    """The base version cannot be read."""


type Registered = tuple[Cases, Systems]


def in_repository(tree: Tree) -> Tree:
    """Add the git repository of the project."""
    root = Path(git(tree.project, "rev-parse", "--show-toplevel").rstrip("\n")).resolve()
    return replace(tree, root=root, tracked=files(root, "ls-files"))


def compare_with_base(tree: Tree, ref: str, after: Described) -> tuple[str, list[Comparison]]:
    """Return the base commit, and one comparison for each case in either version.

    `after` describes the checked version. The worker did this after the proofs.
    """
    if reason := reason_against(tree.root):
        raise BaseError(reason)
    commit = common_version(tree.project, ref)
    with checkout(tree.root, commit) as (directory, missing):
        link_other_files(tree.root, directory)
        tracked = files(tree.root, "ls-tree", "-r", "--name-only", commit)
        base = tree.moved_to(directory, tracked)
        new = old = registered(tree)
        before: Described | str = {}
        try:
            old = registered(base)
            if missing:
                before = f"these submodules are not available: {', '.join(missing)}"
            elif any(old):
                before = run(base, {}, {}, compare=True).described
        except ProgramError as error:  # a pull request must be able to correct this
            before = str(error)
        comparisons = [
            compare_case(name, old[0].get(name), case, before, after[f"case {name}"], base, tree)
            for name, case in new[0].items()
        ]
        comparisons += [
            Comparison(name, "CASE REMOVED", needs_approval=True) for name in old[0].keys() - new[0]
        ]
        comparisons += [
            compare_system(name, old[1].get(name), new[1].get(name), before, after, base, tree)
            for name in old[1] | new[1]
        ]
        is_new = bool(new[0].keys() - old[0] or new[1].keys() - old[1])
        comparisons += other_projects(base, tree, is_new=is_new)
    return commit, comparisons


def registered(tree: Tree) -> Registered:
    if not (tree.project / "pyproject.toml").resolve().is_relative_to(tree.root):
        raise ProgramError("pyproject.toml is not in this git repository")
    return read_cases(tree.project), read_systems(tree.project)


def other_projects(base: Tree, tree: Tree, *, is_new: bool) -> list[Comparison]:
    """Compare the registrations of the other projects in the repository.

    A case can move to this project with a changed model. Then it looks new here (`is_new`), and
    perhaps nobody checks its old project any more.
    """
    found = []
    # The submodules are a part of this checkout too.
    for file in sorted(base.root.rglob("pyproject.toml")):
        folder = file.parent.relative_to(base.root)
        before, after = (content(each.root / folder / file.name) for each in (base, tree))
        if folder == place(base, ".") or b"pyfv" not in before:
            continue
        # A link in the place of the old project leads to another project.
        is_same_place = real_place(base, folder) == real_place(tree, folder)
        details = ("compare its models with the new cases",)
        try:
            old = registered(replace(base, project=base.root / folder))
        except ProgramError as error:
            if before != after or not is_same_place:
                why = (f"the base version is not correct: {error}", *details)
                found.append(Comparison(str(folder), "PROJECT NOT COMPARED", why, True))
            continue
        new: Registered = {}, {}
        if is_same_place:
            with suppress(ProgramError):
                new = registered(replace(tree, project=tree.root / folder))
        if any(old) and not any(new):
            found.append(Comparison(str(folder), "PROJECT REMOVED", details, True))
        elif is_new:
            cases = [name for name, case in old[0].items() if new[0].get(name) != case]
            systems = [name for name, system in old[1].items() if new[1].get(name) != system]
            found += [
                Comparison(f"{folder}: {name}", "CHANGED IN ANOTHER PROJECT", details, True)
                for name in (*cases, *systems)
            ]
    return found


def content(file: Path) -> bytes:
    return file.read_bytes() if file.is_file() else b""


def real_place(tree: Tree, folder: Path) -> str:
    return os.path.relpath((tree.root / folder / "pyproject.toml").resolve(), tree.root)


def compare_system(
    name: str,
    old: System | None,
    new: System | None,
    before: Described | str,
    after: Described,
    base: Tree,
    tree: Tree,
) -> Comparison:
    if new is None:
        return Comparison(name, "SYSTEM REMOVED", needs_approval=True)
    if old is None:
        return Comparison(name, "NEW SYSTEM", ("review the specification and its .cfg file",))
    current = readable(after[f"system {name}"])
    if current.installed:
        return installed(name, "SPECIFICATION", current)
    if isinstance(before, str):
        return not_compared(name, "SPECIFICATION", before)
    earlier = before[f"system {name}"]
    changes = [] if old == new else ["registration"]
    files_before = earlier.files | tla_files(base, old)
    files_after = current.files | tla_files(tree, new)
    changes += sorted(changed_files(files_before, files_after).values())
    changes += [earlier.problem] if earlier.problem else []
    if not changes:
        return Comparison(name, "SPECIFICATION UNCHANGED")
    return Comparison(name, "SPECIFICATION CHANGED", tuple(changes), needs_approval=True)


def tla_files(tree: Tree, system: System) -> Snapshot:
    found: Snapshot = {}
    if not tree.new and not (tree.project / system.spec).is_file():
        # Without this rule, two empty folders look the same, for example those of a submodule.
        raise BaseError(f"{system.spec} does not exist")
    for file in spec_files(tree.project, system):
        name = str(file.relative_to(tree.project, walk_up=True))
        is_own = file.resolve().is_relative_to(tree.root)
        if not is_own and not tree.new:
            raise RuntimeError(f"{name} is not in this git repository")
        digest = fingerprint(file.read_bytes(), is_python=False) if is_own else MISSING
        found[name] = File(name, digest)
    return found


def readable(specification: Specification) -> Specification:
    if specification.problem:
        raise BaseError(specification.problem)
    return specification


def installed(name: str, what: str, found: Specification) -> Comparison:
    """Git does not contain this version, so a change could stay unnoticed."""
    details = ("Python uses an installed package, and not a file of this repository:",)
    return Comparison(name, f"{what} NOT COMPARED", details + found.installed, needs_approval=True)


def not_compared(name: str, what: str, reason: str) -> Comparison:
    """The old specification can have another meaning, so a person must look at it."""
    details = (f"The base version does not run here: {reason}",)
    return Comparison(name, f"{what} NOT COMPARED", details, needs_approval=True)


def compare_case(
    name: str,
    old: Case | None,
    new: Case,
    before: Described | str,
    after: Specification,
    base: Tree,
    tree: Tree,
) -> Comparison:
    # Compare the paths too, because one file can have two module names.
    if after.code in {file.path for file in after.files.values()}:
        details = (f"the model uses {after.code}, so the model is not independent",)
        return Comparison(name, "MODEL DEPENDS ON THE CODE", details, needs_approval=True)
    readable(after)
    if after.installed:
        return installed(name, "MODEL", after)
    if old is None:
        return Comparison(name, "NEW CASE", ("review the model and its types",))
    if isinstance(before, str):
        return not_compared(name, "MODEL", before)

    earlier = before[f"case {name}"]
    changes = [f"registration: {k}" for k in ("code", "model", "rules") if old[k] != new[k]]
    changes += sorted(changed_files(earlier.files, after.files).values())
    if not changes and not earlier.problem:
        return Comparison(name, "MODEL UNCHANGED")
    if earlier.problem:
        changes.append(f"The old model is not complete: {earlier.problem}")
    elif any(file.digest == MISSING for file in earlier.files.values()):
        changes.append("The old model needs files that are not in the base version.")
    elif old.code == new.code:
        changes += check_old_model(name, earlier.files, after, base, tree)
    return Comparison(name, "MODEL CHANGED", tuple(changes), needs_approval=True)


def changed_files(before: Snapshot, after: Snapshot) -> dict[str, str]:
    """Return the path of each different file, with a description of the change."""
    different: dict[str, str] = {}
    for module in sorted(before.keys() | after.keys()):
        old, new = before.get(module), after.get(module)
        if old and new and old.path == new.path and old.package != new.package:
            different[new.path] = f"{new.path}: the module {module} is in another package"
        elif old != new:
            different |= {file.path: file.path for file in (old, new) if file}
    return different


def check_old_model(
    name: str, before: Snapshot, after: Specification, base: Tree, new: Tree
) -> list[str]:
    """Tell the reviewer if the new code still agrees with the old specification.

    This uses a copy of the new version, in which all files of the specification are the old ones.
    """
    with tempfile.TemporaryDirectory(prefix="pyfv-") as directory:
        copy = new.moved_to(Path(directory).resolve(), new.tracked | base.tracked)
        for file in files(new.root, "ls-files", "--cached", "--others", "--exclude-standard"):
            source = new.root / file
            is_real = source.parent == source.parent.resolve()  # else git lists an old file
            if is_real and (source.is_symlink() or source.is_file()):
                put(copy, Path(file), source)
        link_other_files(new.root, copy.root)
        for module, own in after.files.items():
            is_moved = module in before and before[module].path != own.path
            if is_moved and not own.is_installed:  # it can hide the old file
                put(copy, place(new, own.path), None)
        old_files = [file.path for file in before.values() if not file.is_installed]
        for path in ("pyproject.toml", *old_files):
            put(copy, place(base, path), base.root / place(base, path))
        try:
            answer = run(copy, {name: read_cases(copy.project)[name]}, {}, compare=True)
        except ProgramError as error:
            return [f"The new code does not run with the old specification: {error}"]
    # The program can choose its files, so look at the ones that it really uses.
    used = answer.described
    if isinstance(used, str):
        return [f"The new code does not run with the old specification: {used}"]
    if used[f"case {name}"].files != before:
        return ["The new code does not use the files of the old specification."]
    # The code can use a file of the old specification too, for example a type. If this is the
    # file of the code itself, then the check would use the old code.
    replaced = changed_files(after.files_of_code, used[f"case {name}"].files_of_code)
    if after.code in replaced or used[f"case {name}"].code != after.code:
        reason = f"The old specification contains {after.code}, the file of the code"
        return [f"{reason}. So it cannot check the new code."]
    condition = f", if it uses the old version of {', '.join(sorted(replaced))}" if replaced else ""
    report = decide(answer.cases[name])
    if report.ok:
        return [f"The new code agrees with the old specification{condition}."]
    text = f"The new code does not agree with the old specification{condition}:"
    return [text, *report.lines(name)]


def place(tree: Tree, path: str) -> Path:
    """Return the path from the root of the repository for a path from the project."""
    return Path(os.path.normpath(tree.project.resolve() / path)).relative_to(tree.root)


def put(copy: Tree, path: Path, source: Path | None) -> None:
    """Replace a file of a copy. Never write through a link, because it can leave the copy."""
    for parent in reversed(path.parents):
        if (copy.root / parent).is_symlink() or (copy.root / parent).is_file():
            (copy.root / parent).unlink()
    target = copy.root / path
    target.unlink(missing_ok=True)
    if source:
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target, follow_symlinks=False)
