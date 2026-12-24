"""Compare the specification of each case with the one in a base version.

The specification is the registration of the case and every repository file that py-fv reads for
its model and rules. This includes the shared types, because a proof assumes them. If the
specification is the same as in the base version, then the normal check already proves the new
code against the base model. If it is different, a person must approve the change.

py-fv does the same work for both versions: it imports the version, and then `describe` looks at
the loaded modules. The base version needs a new process for this.
"""

import json
import os
import pickle
import shutil
import subprocess
import sys
import tempfile
from contextlib import suppress
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

from pyfv.annotations import is_record
from pyfv.config import (
    Case,
    ProgramError,
    System,
    import_program,
    read_cases,
    read_systems,
)
from pyfv.git import checkout, environment, files, git, link_other_files
from pyfv.isolation import Untranslatable, one_proof
from pyfv.prove import goals_for
from pyfv.snapshot import MISSING, Snapshot, Tree, file_of, fingerprint, shown, take
from pyfv.source import load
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


@dataclass(frozen=True, slots=True)
class Specification:
    """The Python files of one case or system."""

    files: Snapshot
    problem: str | None = None  # why py-fv cannot read the model


type Registered = tuple[dict[str, Case], dict[str, System]]


def compare_with_base(
    project: Path, ref: str, search_path: tuple[str, ...]
) -> tuple[str, list[Comparison]]:
    """Return the base commit, and one comparison for each case in either version.

    This process must have imported the new version. `search_path` is `sys.path` before that.
    """
    root = Path(git(project, "rev-parse", "--show-toplevel").rstrip("\n")).resolve()
    commit = git(project, "merge-base", ref, "HEAD").strip()
    tree = Tree(root, project, files(root, "ls-files"), search_path, Path.cwd())
    with checkout(root, commit) as (directory, missing):
        link_other_files(root, directory)
        base = tree.moved_to(directory, files(root, "ls-tree", "-r", "--name-only", commit))
        after = describe(tree)
        new = old = registered(tree)
        before: dict[str, Specification] | str = {}
        try:
            old = registered(base)
            if missing:
                before = f"these submodules are not available: {', '.join(missing)}"
            elif any(old):
                before = describe_copy(base)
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
        comparisons += removed_from_other_projects(base, tree)
    return commit, comparisons


def registered(tree: Tree) -> Registered:
    if not (tree.project / "pyproject.toml").resolve().is_relative_to(tree.root):
        raise ProgramError("pyproject.toml is not in this git repository")
    return read_cases(tree.project), read_systems(tree.project)


def removed_from_other_projects(base: Tree, tree: Tree) -> list[Comparison]:
    """Return what the other projects of the repository no longer register.

    It can be in this project now, and then it looks new. So a person must compare the models.
    """
    removed = []
    for file in sorted(name for name in base.tracked if Path(name).name == "pyproject.toml"):
        folder = Path(file).parent
        if (base.root / folder).resolve() == base.project.resolve():
            continue
        try:
            old = registered(replace(base, project=base.root / folder))
        except ProgramError:  # for example a file for a test
            continue
        new: Registered = {}, {}
        with suppress(ProgramError):
            new = registered(replace(tree, project=tree.root / folder))
        names = sorted([*(old[0].keys() - new[0].keys()), *(old[1].keys() - new[1].keys())])
        if names and not any(new):
            titles = [(str(folder), "PROJECT REMOVED")]
        else:
            titles = [(f"{folder}: {name}", "REMOVED FROM ANOTHER PROJECT") for name in names]
        details = ("compare its models with the new cases",)
        removed += [Comparison(title, summary, details, True) for title, summary in titles]
    return removed


def describe(tree: Tree) -> dict[str, Specification]:
    """Describe each case and each system. This process must have imported this version."""
    used = {
        f"case {name}": [
            reference for reference in (case.model, case.rules) if reference is not None
        ]
        for name, case in read_cases(tree.project).items()
    }
    for name, system in read_systems(tree.project).items():
        used[f"system {name}"] = list(system.operators.values())
    described = {}
    for name, references in used.items():
        with one_proof() as proof:
            problem = next(filter(None, map(problem_of, references)), None)
        described[name] = Specification(take(tree, proof.modules), problem)
    return described


def problem_of(reference: str) -> str | None:
    """The comparison is about text. So the text must be the complete meaning of the model."""
    try:
        read_everything(load(reference))
    except (Untranslatable, RecursionError) as error:
        return f"py-fv cannot read {reference}: {error}"
    return None


def read_everything(target: Any) -> None:
    """Do the same work as the proof, without the solvers."""
    if is_record(target):
        with one_proof():
            rules_of(target, fresh(target, "value"))
    else:
        goals_for(target, target, None)


def describe_copy(copy: Tree) -> dict[str, Specification] | str:
    """Describe another version in a new process. Return a text if this version does not run."""
    result = run(copy, "base.answer(copy)")
    if result.returncode != 0 or not result.stdout:
        return (result.stderr.splitlines() or ["the program stops during the import"])[-1]
    return {
        name: Specification({k: (path, digest) for k, (path, digest) in files.items()}, problem)
        for name, (files, problem) in json.loads(result.stdout).items()
    }


def answer(copy: Tree) -> None:
    """Describe the version of this process for `describe_copy`."""
    with os.fdopen(os.dup(1), "w") as output:
        os.dup2(2, 1)  # the project can print something too
        import_program(copy.project, read_cases(copy.project), read_systems(copy.project))
        described = {name: list(asdict(item).values()) for name, item in describe(copy).items()}
        json.dump(described, output)


def run(copy: Tree, action: str, *options: str) -> subprocess.CompletedProcess[str]:
    """Do something with a copy in a new process. Import py-fv first, because it can be in it."""
    code = (
        "import pickle, sys; from pyfv import base, cli, snapshot; "
        f"copy = pickle.load(sys.stdin.buffer); snapshot.enter(copy); raise SystemExit({action})"
    )
    copy.folder.mkdir(parents=True, exist_ok=True)
    command = [sys.executable, "-P", "-B", "-c", code, str(copy.project), *options]
    result = subprocess.run(
        command,
        cwd=copy.folder,
        env=environment(),
        input=pickle.dumps(copy),
        capture_output=True,
        check=False,
    )
    output, errors = (text.decode(errors="replace") for text in (result.stdout, result.stderr))
    return subprocess.CompletedProcess(command, result.returncode, output, errors)


def compare_system(
    name: str,
    old: System | None,
    new: System | None,
    before: dict[str, Specification] | str,
    after: dict[str, Specification],
    base: Tree,
    tree: Tree,
) -> Comparison:
    if new is None:
        return Comparison(name, "SYSTEM REMOVED", needs_approval=True)
    if old is None:
        return Comparison(name, "NEW SYSTEM", ("review the specification and its .cfg file",))
    current = readable(after[f"system {name}"])
    if isinstance(before, str):
        return not_compared(name, "SPECIFICATION", before)
    earlier = before[f"system {name}"]
    changes = [] if old == new else ["registration"]
    changes += changed_files(
        earlier.files | tla_files(base, old), current.files | tla_files(tree, new)
    )
    changes += [earlier.problem] if earlier.problem else []
    if not changes:
        return Comparison(name, "SPECIFICATION UNCHANGED")
    return Comparison(name, "SPECIFICATION CHANGED", tuple(changes), needs_approval=True)


def tla_files(tree: Tree, system: System) -> Snapshot:
    found: Snapshot = {}
    for file in spec_files(tree.project, system):
        name = str(file.relative_to(tree.project, walk_up=True))
        is_own = file.resolve().is_relative_to(tree.root)
        if not is_own and not tree.new:
            raise RuntimeError(f"{name} is not in this git repository")
        found[name] = (name, fingerprint(file.read_bytes(), is_python=False) if is_own else MISSING)
    return found


def readable(specification: Specification) -> Specification:
    if specification.problem:
        raise BaseError(specification.problem)
    return specification


def not_compared(name: str, what: str, reason: str) -> Comparison:
    """The old specification can have another meaning, so a person must look at it."""
    details = (f"The base version does not run here: {reason}",)
    return Comparison(name, f"{what} NOT COMPARED", details, needs_approval=True)


def compare_case(
    name: str,
    old: Case | None,
    new: Case,
    before: dict[str, Specification] | str,
    after: Specification,
    base: Tree,
    tree: Tree,
) -> Comparison:
    # Compare the paths too, because one file can have two module names.
    file = file_of(tree, code_module(new))
    if file and shown(tree, file) in {path for path, _ in after.files.values()}:
        details = (f"the model uses {shown(tree, file)}, so the model is not independent",)
        return Comparison(name, "MODEL DEPENDS ON THE CODE", details, needs_approval=True)
    readable(after)
    if old is None:
        return Comparison(name, "NEW CASE", ("review the model and its types",))
    if isinstance(before, str):
        return not_compared(name, "MODEL", before)

    earlier = before[f"case {name}"]
    changes = [f"registration: {k}" for k in ("code", "model", "rules") if old[k] != new[k]]
    changes += changed_files(earlier.files, after.files)
    if not changes and not earlier.problem:
        return Comparison(name, "MODEL UNCHANGED")
    if earlier.problem:
        changes.append(f"The old model is not complete: {earlier.problem}")
    elif any(digest == MISSING for _, digest in earlier.files.values()):
        changes.append("The old model needs files that are not in the base version.")
    elif old.code == new.code:
        changes += check_old_model(name, earlier.files, after.files, base, tree)
    return Comparison(name, "MODEL CHANGED", tuple(changes), needs_approval=True)


def code_module(case: Case) -> str:
    """Return the module that really contains the function. The registration can use another one."""
    try:
        return str(load(case.code).__module__)
    except Untranslatable:  # then the check of this case fails too
        return case.code.partition(":")[0]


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
    with tempfile.TemporaryDirectory(prefix="pyfv-") as directory:
        copy = new.moved_to(Path(directory).resolve(), new.tracked | base.tracked)
        for file in files(new.root, "ls-files", "--cached", "--others", "--exclude-standard"):
            source = new.root / file
            is_real = source.parent == source.parent.resolve()  # else git lists an old file
            if is_real and (source.is_symlink() or source.is_file()):
                put(copy, Path(file), source)
        link_other_files(new.root, copy.root)
        for module, (path, _) in after.items():
            if module in before and before[module][0] != path:  # it can hide the old file
                put(copy, place(new, path), None)
        for path in ("pyproject.toml", *(path for path, _ in before.values())):
            put(copy, place(base, path), base.root / place(base, path))
        # The program can choose its files, so look at the ones that it really uses.
        used = describe_copy(copy)
        if isinstance(used, str):
            return [f"The new code does not run with the old specification: {used}"]
        if used[f"case {name}"].files != before:
            return ["The new code does not use the files of the old specification."]
        result = run(copy, "cli.main()", "--only", name)
    if result.returncode == 0:
        return ["The new code agrees with the old specification."]
    if not result.stdout:
        error = (result.stderr.splitlines() or ["unknown error"])[-1]
        return [f"The new code does not run with the old specification: {error}"]
    return ["The new code does not agree with the old specification:", *result.stdout.splitlines()]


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
