"""Compare the specification of each case with the one in a base version.

The specification is the registration of the case and every project file that its model and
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
from pyfv.snapshot import Snapshot, fingerprint, take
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
    with tempfile.TemporaryDirectory(prefix="pyfv-") as directory:
        archive = git(root, "archive", "--format=tar", commit)
        with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
            tar.extractall(directory, filter="data")
        base = (Path(directory) / project.relative_to(root)).resolve()
        old, new = read_cases(base), read_cases(project)
        results = [compare_case(name, old.get(name), new.get(name), base, project) for name in new]
        results += [
            Comparison(name, "CASE REMOVED", needs_approval=True) for name in old if name not in new
        ]
        before, after = read_systems(base), read_systems(project)
        for name in before | after:
            results.append(compare_system(name, before.get(name), after.get(name), base, project))
    return commit, results


def compare_system(
    name: str, old: System | None, new: System | None, base: Path, project: Path
) -> Comparison:
    if new is None:
        return Comparison(name, "SYSTEM REMOVED", needs_approval=True)
    if old is None:
        return Comparison(name, "NEW SYSTEM", ("review the specification and its .cfg file",))
    changes = [] if old == new else ["registration"]
    changes += changed_files(system_files(base, old), system_files(project, new))
    if not changes:
        return Comparison(name, "SPECIFICATION UNCHANGED")
    return Comparison(name, "SPECIFICATION CHANGED", tuple(changes), needs_approval=True)


def system_files(project: Path, system: System) -> Snapshot:
    files = {str(f.relative_to(project)): fingerprint(f) for f in spec_files(project, system)}
    return take(project, system.modules) | {name: (name, digest) for name, digest in files.items()}


def compare_case(
    name: str, old: Case | None, new: Case | None, base: Path, project: Path
) -> Comparison:
    assert new is not None
    after = take(project, new.spec_modules)
    if new.code_module in after:
        details = (f"{new.code_module} is loaded by the model, so the model is not independent",)
        return Comparison(name, "MODEL DEPENDS ON THE CODE", details, needs_approval=True)
    if old is None:
        return Comparison(name, "NEW CASE", ("review the model and its types",))

    before = take(base, old.spec_modules)
    changes = [f"registration: {k}" for k in ("code", "model", "rules") if old[k] != new[k]]
    changes += changed_files(before, after)
    if not changes:
        return Comparison(name, "MODEL UNCHANGED")
    if old.code == new.code:
        changes += check_old_model(name, new, before, base, project)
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


def check_old_model(name: str, case: Case, spec: Snapshot, base: Path, project: Path) -> list[str]:
    """Tell the reviewer if the new code still agrees with the old model.

    The base tree gets the files of the new code, except files of the old specification.
    """
    protected = {path for path, _ in spec.values()}
    for path, _ in take(project, [case.code_module]).values():
        if path not in protected:
            (base / path).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(project / path, base / path)
    command = [sys.executable, "-P", "-B", "-m", "pyfv.cli", str(base), "--only", name]
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    if result.returncode == 0:
        return ["The new code still agrees with the old model."]
    lines = result.stdout.splitlines()[1:] or result.stderr.splitlines()[-1:]
    return ["The new code does not agree with the old model:", *lines]
