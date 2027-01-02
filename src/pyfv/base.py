"""Compare the specification of each case with the one in a base version.

The specification is the registration of the case and every repository file that py-fv reads for
its model and rules. This includes the shared types, because a proof assumes them. If the
specification is the same as in the base version, then the normal check already proves the new
code against the base model. If it is different, a person must approve the change.

Each version runs in processes of its own (`worker`), and this process imports neither of them. All
processes share the databases and the files outside of git. So py-fv reads the models of both
versions before any production code can change what they mean.
"""

import os
import shutil
import tempfile
from collections.abc import Callable, Iterable, Iterator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import asdict, dataclass, field, replace
from enum import StrEnum
from functools import partial
from pathlib import Path

from pyfv.config import PROVE, TEST, Case, ProgramError, System, read_cases, read_systems
from pyfv.git import (
    GitError,
    checkout,
    common_version,
    files,
    git,
    link_other_files,
    reason_against,
)
from pyfv.permits import lost_inputs
from pyfv.proving import Report, decide
from pyfv.snapshot import MISSING, File, Snapshot, Tree, fingerprint
from pyfv.tla import checked_by, spec_files
from pyfv.worker import (
    Answer,
    Described,
    ImportFails,
    Registered,
    Specification,
    read_models,
    run,
    with_same_entries,
)


class Summary(StrEnum):
    """The result of a comparison."""

    MODEL_UNCHANGED = "MODEL UNCHANGED"
    MODEL_CHANGED = "MODEL CHANGED"
    MODEL_NOT_COMPARED = "MODEL NOT COMPARED"
    MODEL_DEPENDS_ON_THE_CODE = "MODEL DEPENDS ON THE CODE"
    NEW_CASE = "NEW CASE"
    CASE_REMOVED = "CASE REMOVED"
    SPECIFICATION_UNCHANGED = "SPECIFICATION UNCHANGED"
    SPECIFICATION_CHANGED = "SPECIFICATION CHANGED"
    SPECIFICATION_NOT_COMPARED = "SPECIFICATION NOT COMPARED"
    NEW_SYSTEM = "NEW SYSTEM"
    SYSTEM_REMOVED = "SYSTEM REMOVED"
    PROJECT_REMOVED = "PROJECT REMOVED"
    PROJECT_NOT_COMPARED = "PROJECT NOT COMPARED"
    CHANGED_IN_ANOTHER_PROJECT = "CHANGED IN ANOTHER PROJECT"

    @property
    def is_unchanged(self) -> bool:
        return self in (Summary.MODEL_UNCHANGED, Summary.SPECIFICATION_UNCHANGED)

    @property
    def is_new(self) -> bool:
        return self in (Summary.NEW_CASE, Summary.NEW_SYSTEM)

    @property
    def is_compared(self) -> bool:
        """Return False if nobody knows what changed."""
        return "NOT COMPARED" not in self and self is not Summary.MODEL_DEPENDS_ON_THE_CODE

    @property
    def loses_all(self) -> bool:
        """Return True if this version does not check something at all any more."""
        return self.endswith("REMOVED")

    @property
    def needs_approval(self) -> bool:
        """Return True for each change. The base version has nothing to compare with a new case."""
        return not self.is_unchanged and not self.is_new

    @property
    def is_present(self) -> bool:
        """Return True if it is about a case or a system that this version registers."""
        return self.kind != "project" and not self.is_removed

    @property
    def is_removed(self) -> bool:
        return self in (Summary.CASE_REMOVED, Summary.SYSTEM_REMOVED)

    @property
    def kind(self) -> str:
        """Tell what the name means: a case, a system, or something in another project."""
        if "PROJECT" in self:
            return "project"
        return "case" if "CASE" in self or "MODEL" in self else "system"


@dataclass(frozen=True, slots=True)
class OldModel:
    """The check of the new code with the old specification. It never replaces an approval."""

    message: str
    files: tuple[str, ...] = ()  # the old files that the new code also uses
    report: Report | None = None  # None if this check is not possible

    @property
    def agrees(self) -> bool | None:
        """Tell if the new code and the old model agree. None means that this is not certain."""
        if self.report is None or self.files:  # an old file is not a part of the new code
            return None
        if self.report.ok:
            return True
        return False if self.report.has_other_result else None


@dataclass(frozen=True, slots=True)
class Comparison:
    name: str
    summary: Summary
    details: tuple[str, ...] = ()
    old_model: OldModel | None = None
    lost: tuple[str, ...] = ()  # what the base version checks, and this version perhaps does not

    def lines(self) -> list[str]:
        lines = [*self.details, *self.lost]
        if self.old_model:
            lines.append(self.old_model.message)
            report = self.old_model.report
            lines += report.lines(self.name) if report and not report.ok else []
        return lines


class BaseError(Exception):
    """The base version cannot be read."""


class StateError(Exception):
    """The base version changed something, or nobody knows it. So no later result is certain."""


PROBLEMS = (BaseError, GitError, RuntimeError, OSError)  # the other results stay certain


@dataclass(frozen=True, slots=True)
class Base:
    """The base version. The worker described it before all production code."""

    commit: str
    tree: Tree
    registered: Registered
    described: Described | str  # a text says why py-fv cannot compare this version
    others: list[Comparison]  # the other projects in the repository
    changes: list[str] = field(default_factory=list)  # by the proofs with an old model


def in_repository(tree: Tree) -> Tree:
    """Add the git repository of the project."""
    root = Path(git(tree.project, "rev-parse", "--show-toplevel").rstrip("\n")).resolve()
    return replace(tree, root=root, tracked=files(root, "ls-files"))


def translate_and_compare(
    tree: Tree, ref: str, new: Registered, translate: Callable[..., Answer]
) -> tuple[Answer, tuple[str, list[Comparison]] | str]:
    """Translate the new version, and compare it with the base version.

    Return the base commit with all comparisons, or the reason why there are none. `new` is the
    registration that planned the run, because an import can change the file. `translate` is `run`
    with its arguments. It reads the new models first, and then the old ones.
    """
    answer: Answer | None = None
    base: Base | str = ""  # a text says why there is none
    try:
        with ExitStack() as stack:

            def read_base() -> None:
                nonlocal base
                try:
                    base = stack.enter_context(base_version(tree, ref, new))
                except PROBLEMS as error:
                    base = str(error)

            answer = translate(before_code=read_base)
            if isinstance(base, str):
                return answer, base
            if isinstance(answer.described, str):
                return answer, answer.described
            return answer, (base.commit, compare_with_base(base, tree, new, answer.described))
    except PROBLEMS as error:
        if answer is None:
            raise
        return answer, str(error)


@contextmanager
def base_version(tree: Tree, ref: str, new: Registered) -> Iterator[Base]:
    """Make a checkout of the base version, and read its models."""
    if reason := reason_against(tree.root):
        raise BaseError(reason)
    commit = common_version(tree.project, ref)
    with checkout(tree.root, commit) as (directory, missing):
        link_other_files(tree.root, directory)
        tracked = files(tree.root, "ls-tree", "-r", "--name-only", commit)
        base = tree.moved_to(directory, tracked)
        try:
            check_registration(tree)
        except ProgramError as error:
            raise BaseError(str(error)) from error
        old = new
        before: Described | str = {}
        if missing:
            before = f"these submodules are not available: {', '.join(missing)}"
        try:
            old = registered(base)
        except ProgramError as error:  # a pull request must be able to correct this
            before = str(error)
        is_new = bool(new[0].keys() - old[0] or new[1].keys() - old[1])
        others = other_projects(base, tree, is_new=is_new)
        if any(old) and not before:
            try:
                # The checked version uses the same files outside of git.
                before = with_same_entries(tree, partial(read_models, base, *old))
            except ImportFails as error:
                before = str(error)
            except ProgramError as error:
                raise StateError(str(error)) from error
        yield Base(commit, base, old, before, others)


def compare_with_base(
    base: Base, tree: Tree, new: Registered, after: Described
) -> list[Comparison]:
    """Return one comparison for each case and each system in either version.

    `after` describes the new version.
    """
    old = base.registered
    comparisons = [
        compare_case(name, old[0].get(name), case, after[f"case {name}"], base, tree)
        for name, case in new[0].items()
    ]
    comparisons += [Comparison(name, Summary.CASE_REMOVED) for name in old[0] if name not in new[0]]
    comparisons += [
        compare_system(name, old[1].get(name), new[1].get(name), after, base, tree)
        for name in old[1] | new[1]
    ]
    return comparisons + base.others


def check_registration(tree: Tree) -> None:
    if not (tree.project / "pyproject.toml").resolve().is_relative_to(tree.root):
        raise ProgramError("pyproject.toml is not in this git repository")


def registered(tree: Tree) -> Registered:
    check_registration(tree)
    return read_cases(tree.project), read_systems(tree.project)


def other_projects(base: Tree, tree: Tree, *, is_new: bool) -> list[Comparison]:
    """Compare the registrations of the other projects in the repository.

    A case can move to this project with a changed model. Then it looks new here (`is_new`), and
    perhaps nobody checks its old project any more.
    """
    found = []
    own = Path(os.path.relpath(base.project.resolve(), base.root))
    # The submodules are a part of this checkout too.
    for file in sorted(base.root.rglob("pyproject.toml")):
        folder = file.parent.relative_to(base.root)
        before, after = (content(each.root / folder / file.name) for each in (base, tree))
        if folder == own or b"pyfv" not in before:
            continue
        # A link in the place of the old project leads to another project.
        is_same_place = real_place(base, folder) == real_place(tree, folder)
        details = ("compare its models with the new cases",)
        try:
            old = registered(replace(base, project=base.root / folder))
        except ProgramError as error:
            if before != after or not is_same_place:
                why = (f"the base version is not correct: {error}", *details)
                found.append(Comparison(str(folder), Summary.PROJECT_NOT_COMPARED, why))
            continue
        new: Registered = {}, {}
        if is_same_place:
            with suppress(ProgramError):
                new = registered(replace(tree, project=tree.root / folder))
        if any(old) and not any(new):
            found.append(Comparison(str(folder), Summary.PROJECT_REMOVED, details))
        elif is_new:
            changed = lost_in_another_project(old, new)
            found += [
                Comparison(
                    f"{folder}: {name}", Summary.CHANGED_IN_ANOTHER_PROJECT, details, lost=lost
                )
                for name, lost in changed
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
    after: Described,
    base: Base,
    tree: Tree,
) -> Comparison:
    if new is None:
        return Comparison(name, Summary.SYSTEM_REMOVED)
    if old is None:
        details = ("review the specification and its .cfg file",)
        return Comparison(name, Summary.NEW_SYSTEM, details)
    current = readable(after[f"system {name}"])
    if current.installed:
        return installed(name, Summary.SPECIFICATION_NOT_COMPARED, current)
    if isinstance(base.described, str):
        return not_compared(name, Summary.SPECIFICATION_NOT_COMPARED, base.described)
    earlier = base.described[f"system {name}"]
    changes = [] if old == new else ["registration"]
    files_before = earlier.files | tla_files(base.tree, old)
    files_after = current.files | tla_files(tree, new)
    changes += sorted(changed_files(files_before, files_after).values())
    changes += [earlier.problem] if earlier.problem else []
    if not changes:
        return Comparison(name, Summary.SPECIFICATION_UNCHANGED)
    settings = not_checked(checked_by(base.tree.project, old) - checked_by(tree.project, new))
    lost = (*lost_by_system(old, new), *settings)
    return Comparison(name, Summary.SPECIFICATION_CHANGED, tuple(changes), lost=lost)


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


def installed(name: str, summary: Summary, found: Specification) -> Comparison:
    """Git does not contain this version, so a change could stay unnoticed."""
    details = ("Python uses an installed package, and not a file of this repository:",)
    return Comparison(name, summary, details + found.installed)


def not_compared(name: str, summary: Summary, reason: str) -> Comparison:
    """The old specification can have another meaning, so a person must look at it."""
    details = (f"The base version does not run here: {reason}",)
    return Comparison(name, summary, details)


def compare_case(
    name: str, old: Case | None, new: Case, after: Specification, base: Base, tree: Tree
) -> Comparison:
    """Compare the model, and also what the case requires. A person must always see both."""
    before = base.described
    found = compare_model(name, old, new, after, base, tree)
    changes = changed_requirement(old, new) if old else []
    summary = found.summary
    outside = after.outside
    if summary is Summary.MODEL_UNCHANGED and not outside and not isinstance(before, str):
        outside = before[f"case {name}"].outside  # for example, a file that does not exist now
    if outside and summary is not Summary.MODEL_DEPENDS_ON_THE_CODE:
        summary = Summary.MODEL_NOT_COMPARED
    elif changes and summary is Summary.MODEL_UNCHANGED:
        summary = Summary.MODEL_CHANGED
    lost = (*found.lost, *(lost_by_case(old, new) if old else ()))
    return replace(found, summary=summary, details=(*found.details, *outside, *changes), lost=lost)


def compare_model(
    name: str, old: Case | None, new: Case, after: Specification, base: Base, tree: Tree
) -> Comparison:
    # Compare the paths too, because one file can have two module names.
    if after.code in {file.path for file in after.files.values()}:
        details = (f"the model uses {after.code}, so the model is not independent",)
        return Comparison(name, Summary.MODEL_DEPENDS_ON_THE_CODE, details)
    readable(after)
    if after.installed:
        return installed(name, Summary.MODEL_NOT_COMPARED, after)
    if old is None:
        return Comparison(name, Summary.NEW_CASE, ("review the model and its types",))
    if isinstance(base.described, str):
        return not_compared(name, Summary.MODEL_NOT_COMPARED, base.described)

    earlier, parts = base.described[f"case {name}"], old.by_part()
    changes = [f"registration: {k}" for k, own in new.by_part().items() if parts[k] != own]
    files_before, files_after = earlier.files, after.files
    is_same_way = (PROVE in old.require) == (PROVE in new.require)
    if not is_same_way:  # a proof and a test do not use the same list of files
        common = files_before.keys() & files_after.keys()
        files_before, files_after = (
            {module: files[module] for module in common} for files in (files_before, files_after)
        )
    changes += sorted(changed_files(files_before, files_after).values())
    if not changes and not earlier.problem:
        return Comparison(name, Summary.MODEL_UNCHANGED)
    old_model = None
    if earlier.problem:
        changes.append(f"The old model is not complete: {earlier.problem}")
    elif any(file.digest == MISSING for file in earlier.files.values()):
        changes.append("The old model needs files that are not in the base version.")
    elif old.code == new.code and PROVE in new.require and is_same_way:
        old_model = check_old_model(name, old, earlier.files, after, base, tree)
    lost = lost_inputs(earlier.permitted, after.permitted)
    return Comparison(
        name, Summary.MODEL_CHANGED, tuple(changes), old_model, () if lost is None else (lost,)
    )


def changed_requirement(old: Case, new: Case) -> list[str]:
    """Describe each change of the methods and of the plan."""
    changes = []
    if old.require != new.require:
        before, after = (", ".join(case.require) for case in (old, new))
        changes.append(f"registration: require = {after} (before: {before})")
    if old.testing and new.testing:
        plan, present = asdict(old.testing), asdict(new.testing)
        changes += [
            f"registration: testing.{name} = {value} (before: {plan[name]})"
            for name, value in present.items()
            if value != plan[name]
        ]
    return changes


def lost_in_another_project(old: Registered, new: Registered) -> list[tuple[str, tuple[str, ...]]]:
    """Return each case and each system that is different there now, and what it lost."""
    gone = ("That project does not check it any more",)
    (cases, systems), (new_cases, new_systems) = old, new
    found = [
        (name, lost_by_case(case, new_cases[name]) if name in new_cases else gone)
        for name, case in cases.items()
        if new_cases.get(name) != case
    ]
    return found + [
        (name, lost_by_system(system, new_systems[name]) if name in new_systems else gone)
        for name, system in systems.items()
        if new_systems.get(name) != system
    ]


def lost_by_case(old: Case, new: Case) -> tuple[str, ...]:
    """Describe what the registration of the base version checks, and the new one does not."""
    names = {PROVE: "a proof", TEST: "generated tests"}
    lost = [names[method] for method in old.require if method not in new.require]
    lines = [f"This version does not require {what} any more" for what in lost]
    lines += not_checked({old.code} - {new.code})
    lines += not_checked({old.rules} - {new.rules, None})
    if old.testing and new.testing and new.testing.samples < old.testing.samples:
        lines.append("This version requires fewer inputs")
    return tuple(lines)


def lost_by_system(old: System, new: System) -> tuple[str, ...]:
    return not_checked(old.operators.keys() - new.operators.keys())


def not_checked(names: Iterable[str | None]) -> tuple[str, ...]:
    return tuple(
        f"This version does not check {name} any more" for name in sorted(filter(None, names))
    )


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
    name: str, old: Case, before: Snapshot, after: Specification, base: Base, new: Tree
) -> OldModel:
    """Tell the reviewer if the new code still agrees with the old specification.

    This uses a copy of the new version, in which all files of the specification are the old ones.
    """
    unknown = "py-fv does not know whether the new code agrees with the old specification"
    if base.changes:
        return OldModel(f"{unknown}, because an earlier check changed something")
    with tempfile.TemporaryDirectory(prefix="pyfv-") as directory:
        root = Path(directory).resolve()
        try:
            fill(root, before, after, base.tree, new)
        except BaseError:  # for example, an old file is a folder now
            return OldModel("The old specification does not fit into the folders of the new code.")
        copy = new.moved_to(root, new.tracked | base.tree.tracked)
        try:
            if registered(copy)[0].get(name) != old:
                return OldModel("The new code does not run with the old registration.")
            answer = with_same_entries(new, partial(run, copy, {name: old}, {}, compare=True))
        except ProgramError as error:
            if not isinstance(error, ImportFails):
                base.changes.append(str(error))
            return OldModel(f"The new code does not run with the old specification: {error}")
    # The program can choose its files, so look at the ones that it really uses. Production code
    # ran before this, and it can change the choice of the old model, for example in a database.
    used = answer.described
    if isinstance(used, str):
        return OldModel(f"The new code does not run with the old specification: {used}")
    if used[f"case {name}"].files != before:
        return OldModel("The new code does not use the files of the old specification.")
    # The code can use a file of the old specification too, for example a type. If this is the
    # file of the code itself, then the check would use the old code.
    replaced = changed_files(after.files_of_code, used[f"case {name}"].files_of_code)
    if after.code in replaced or used[f"case {name}"].code != after.code:
        reason = f"The old specification contains {after.code}, the file of the code"
        return OldModel(f"{reason}. So it cannot check the new code.")
    return old_model_of(decide(answer.cases[name]), tuple(sorted(replaced)))


def fill(root: Path, before: Snapshot, after: Specification, base: Tree, new: Tree) -> None:
    """Write the new version with the old specification into an empty folder.

    A link can move the project to another folder. So the old files have their place in the project
    of the new version.
    """
    for file in files(new.root, "ls-files", "--cached", "--others", "--exclude-standard"):
        source = new.root / file
        is_real = source.parent == source.parent.resolve()  # else git lists an old file
        if is_real and (source.is_symlink() or source.is_file()):
            put(root, Path(file), source)
    link_other_files(new.root, root)
    for module, own in after.files.items():
        is_moved = module in before and before[module].path != own.path
        if is_moved and not own.is_installed:  # it can hide the old file
            put(root, place(new, own.path), None)
    old_files = [file.path for file in before.values() if not file.is_installed]
    for path in ("pyproject.toml", *old_files):
        source = base.root / place(base, path)
        put(root, place(new, path), source.resolve())  # a link would use a new file


def old_model_of(report: Report, old_files: tuple[str, ...]) -> OldModel:
    condition = f", if it uses the old version of {', '.join(old_files)}" if old_files else ""
    if report.ok:
        text = f"The new code agrees with the old specification{condition}."
    elif report.has_other_result:
        text = f"The new code does not agree with the old specification{condition}:"
    else:
        start = "py-fv does not know whether the new code agrees with the old specification"
        text = f"{start}{condition}:"
    return OldModel(text, old_files, report)


def place(tree: Tree, path: str) -> Path:
    """Return the path from the root of the repository for a path from the project."""
    found = Path(os.path.normpath(tree.project.resolve() / path))
    if not found.is_relative_to(tree.root):
        raise BaseError(f"{path} is not in this git repository")
    return found.relative_to(tree.root)


def put(root: Path, path: Path, source: Path | None) -> None:
    """Replace a file of a copy. Never write through a link, because it can leave the copy."""
    for parent in reversed(path.parents):
        if (root / parent).is_symlink() or (root / parent).is_file():
            (root / parent).unlink()
    target = root / path
    if target.is_dir() and not target.is_symlink():
        raise BaseError(f"{path} is a folder")
    target.unlink(missing_ok=True)
    if source:
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target, follow_symlinks=False)
