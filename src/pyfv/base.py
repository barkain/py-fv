"""Compare the specification of each case with the one in a base version.

The specification is the registration of the case and every repository file that its model and
rules depend on. This includes the shared types, because a proof assumes them. If the
specification is the same as in the base version, then the normal check already proves the new
code against the base model. If it is different, a person must approve the change.

py-fv does the same work for both versions: it imports the version, and then `describe` looks at
the loaded modules. The base version needs a new process for this.
"""

import io
import json
import os
import pickle
import shutil
import subprocess
import sys
import tarfile
import tempfile
from contextlib import suppress
from dataclasses import asdict, dataclass
from functools import partial
from pathlib import Path
from typing import Any

from pyfv.annotations import is_record
from pyfv.config import Case, System, import_program, read_cases, read_systems
from pyfv.prove import goals_for
from pyfv.snapshot import MISSING, Snapshot, Tree, file_of, fingerprint, shown, take
from pyfv.source import Untranslatable, load, one_proof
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


@dataclass(frozen=True, slots=True)
class Specification:
    """The Python files of one case or system."""

    files: Snapshot
    problem: str | None = None  # why py-fv cannot read the model


def compare_with_base(
    project: Path, ref: str, search_path: tuple[str, ...]
) -> tuple[str, list[Comparison]]:
    """Return the base commit, and one comparison for each case in either version.

    This process must have imported the new version. `search_path` is `sys.path` before that.
    """
    root = Path(git(project, "rev-parse", "--show-toplevel").decode().strip()).resolve()
    commit = git(project, "merge-base", ref, "HEAD").decode().strip()
    tracked = names(git(root, "ls-files", "-z"))
    tree = Tree(root, project, tracked, search_path, Path.cwd())
    with tempfile.TemporaryDirectory(prefix="pyfv-") as directory:
        archive = git(root, "archive", "--format=tar", commit)
        try:
            with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
                tar.extractall(directory, filter="data")
        except tarfile.TarError as error:
            raise BaseError(f"cannot copy the base version: {error}") from error
        tracked = names(git(root, "ls-tree", "-r", "-z", "--name-only", commit))
        base = tree.moved_to(Path(directory).resolve(), tracked)
        before, after = describe_copy(base), describe(tree)
        old, new = read_cases(base.project), read_cases(project)
        results = [
            compare_case(name, old.get(name), new[name], before, after[f"case {name}"], base, tree)
            for name in new
        ]
        results += [
            Comparison(name, "CASE REMOVED", needs_approval=True) for name in old if name not in new
        ]
        first, second = read_systems(base.project), read_systems(project)
        for name in first | second:
            results.append(
                compare_system(name, first.get(name), second.get(name), before, after, base, tree)
            )
    return commit, results


def names(output: bytes) -> frozenset[str]:
    return frozenset(filter(None, output.decode(errors="surrogateescape").split("\0")))


def describe(tree: Tree) -> dict[str, Specification]:
    """Describe each case and each system. This process must have imported this version."""
    used = {
        f"case {name}": [reference for reference in (case.model, case.rules) if reference]
        for name, case in read_cases(tree.project).items()
    }
    for name, system in read_systems(tree.project).items():
        used[f"system {name}"] = list(system.operators.values())
    return {
        name: Specification(
            take(tree, [reference.partition(":")[0] for reference in references]),
            next(filter(None, map(problem_of, references)), None),
        )
        for name, references in used.items()
    }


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
    if not (read_cases(copy.project) or read_systems(copy.project)):
        return {}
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
        command, cwd=copy.folder, input=pickle.dumps(copy), capture_output=True, check=False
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
    files = {
        str(file.relative_to(tree.project, walk_up=True)): fingerprint(file)
        for file in spec_files(tree.project, system)
    }
    return {name: (name, digest) for name, digest in files.items()}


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
    code = {shown(tree, file) for file in map(partial(file_of, tree), code_modules(new)) if file}
    if shared := code & {path for path, _ in after.files.values()}:
        details = (f"the model uses {', '.join(shared)}, so the model is not independent",)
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
        changes.append("The old model needs files that moved, so py-fv did not check it.")
    elif old.code == new.code:
        changes += check_old_model(name, earlier.files, after.files, base, tree)
    return Comparison(name, "MODEL CHANGED", tuple(changes), needs_approval=True)


def code_modules(case: Case) -> set[str]:
    """Return the module of the registration, and the one that really contains the function."""
    modules = {case.code.partition(":")[0]}
    with suppress(Untranslatable):  # then the check of this case fails too
        modules.add(load(case.code).__module__)
    return modules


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
