"""Check every case and system that `pyproject.toml` registers.

This process decides and prints each verdict. It never imports the project: `cli` starts it without
the folders of the project, and a worker translates the project. Other workers run the functions of
a case, but only with `--replay` or if the case requires generated tests.
"""

import argparse
import os
import signal
import sys
import traceback
from collections.abc import Callable
from contextlib import suppress
from functools import partial
from pathlib import Path
from subprocess import SubprocessError

from pyfv.base import StateError, in_repository, translate_and_compare
from pyfv.config import PROVE, TEST, Case, ProgramError, System, read_cases, read_systems
from pyfv.evaluation import EvaluationError
from pyfv.git import GitError, checkout_of
from pyfv.inputs import Found, InputError, check_reports, read_inputs
from pyfv.limits import SECONDS
from pyfv.proving import decide
from pyfv.replay import WITHOUT_RESULT, Replay, replay, save_differences
from pyfv.reporting import (
    Compared,
    Issue,
    Options,
    Run,
    Subject,
    as_json,
    lines_of,
    lines_of_comparison,
    lines_of_decision,
    one_block,
    printable,
)
from pyfv.snapshot import Tree
from pyfv.testing import NOT_TESTED, run_tests
from pyfv.tla import Operators, ToolsError, check_system
from pyfv.worker import Answer, Identity, Registered, run

EXIT_CODES = (
    "Exit codes: 0 = each required proof and test succeeds, 1 = one of them fails, 2 = the check "
    "is not complete, 3 = a person must approve a changed specification. With --replay: 0 = the "
    "results are equal for all inputs, 1 = they are not, 2 = an input has no result. With --gate, "
    "a new case or system also gives 3, and each missing part gives 2."
)

MOST_NAMES = 10  # the files in one message

type Show = Callable[[list[str]], None]


class Stop(Exception):
    """The check cannot continue. The run keeps all results up to this point."""

    def __init__(self, *issues: Issue) -> None:
        super().__init__(*(issue.message for issue in issues))
        self.issues = issues


def check(found: Run, search_path: list[str], options_of_python: list[str], show: Show) -> None:
    """Fill the run, and show each result as soon as it is available."""
    options = found.options
    project = Path(options.project).absolute()
    registered = select(found, project)
    cases = {s.name: s.registered for s in found.subjects if isinstance(s.registered, Case)}
    systems = {s.name: s.registered for s in found.subjects if isinstance(s.registered, System)}
    start = (tuple([str(project), *search_path]), Path.cwd(), tuple(options_of_python))
    tree = Tree(project, project, frozenset(), *start)
    has_base = options.base is not None
    if any(TEST in case.require for case in cases.values()):
        tree = with_files_in_git(tree)
    problem = None
    try:
        tree = in_repository(tree) if has_base else tree
        used = systems if options.tla else {}
        translate = partial(run, tree, cases, used, compare=has_base, show=True)
        if options.base is None:
            answer = translate()
        else:
            answer, compared = translate_and_compare(tree, options.base, registered, translate)
            if isinstance(compared, str):
                message = f"Cannot compare with {options.base}: {compared}"
                problem = Issue("base_unavailable", message)
            else:
                commit, items = compared
                found.compared = Compared(commit, tuple(items))
        issues = check_subjects(found, tree, answer, show)
    except (GitError, StateError, OSError) as error:
        code = "base_unavailable" if has_base else "program_error"
        message = f"Cannot compare with {options.base}: {error}" if has_base else str(error)
        raise Stop(Issue(code, message)) from error
    except ProgramError as error:
        raise Stop(Issue("program_error", str(error))) from error
    if options.base is not None and found.compared:
        show(lines_of_comparison(options.base, found.compared))
    if problem:
        issues.append(problem)
    if issues:
        raise Stop(*issues)
    needs_approval = found.needs_approval and not options.accepts_changes
    if not needs_approval and not any(subject.results for subject in found.subjects):
        raise Stop(Issue("nothing_checked", "Nothing was checked"))


def check_commit(
    found: Run, search_path: list[str], options_of_python: list[str], show: Show
) -> None:
    """Check exactly the files of one commit, for the strict rules."""
    project, issues = Path(found.options.project).absolute(), list[Issue]()
    select(found, project)
    try:
        before = checkout_of(project)
        found.head, found.place = before.head, before.place
        if before.changes:
            found.is_dirty = True
            names = ", ".join(before.changes[:MOST_NAMES])
            message = f"These files are not the ones of the commit {before.head[:7]}: {names}"
            raise Stop(Issue("stale_checkout", message))
        try:
            check(found, search_path, options_of_python, show)
        except Stop as stop:
            issues += stop.issues
        found.is_dirty = checkout_of(project) != before
    except (GitError, OSError) as error:
        message = f"Cannot compare with {found.options.base}: {error}"
        raise Stop(*issues, Issue("base_unavailable", message)) from error
    if found.is_dirty:
        message = "The commit or a file of the repository changed during the check"
        issues.append(Issue("stale_checkout", message))
    if issues:
        raise Stop(*issues)


def check_replay(
    found: Run, search_path: list[str], options_of_python: list[str], show: Show
) -> None:
    """Run the functions of one case with saved inputs. This does not prove anything."""
    options = found.options
    project = Path(options.project).absolute()
    if os.name != "posix":
        raise Stop(Issue("replay_unavailable", "--replay needs Linux or macOS"))
    cases, _ = select(found, project)
    found.subjects = [s for s in found.subjects if isinstance(s.registered, Case)]
    if not found.subjects:
        raise Stop(Issue("no_match", f"{options.only} is not a case"))
    [subject] = found.subjects
    name, case = subject.name, subject.registered
    assert isinstance(case, Case) and options.replay is not None
    if PROVE not in case.require:
        message = f"{name} requires no proof, so it has no failed goal for --replay"
        raise Stop(Issue("replay_unavailable", message, (subject,)))
    # The files about a case know only its functions.
    case = case.functions
    cases = {other: registered.functions for other, registered in cases.items()}
    try:
        given = read_inputs(Path(options.replay), name, cases)
    except (InputError, OSError) as error:
        raise Stop(Issue("invalid_input", str(error))) from error
    folder = Path(options.save) if options.save is not None else None
    before = Found((), ())
    try:
        if folder and os.path.lexists(folder):
            if not folder.is_dir():
                raise InputError(f"{folder} is not a folder")
            before = read_inputs(folder, name, cases)
    except (InputError, OSError) as error:
        raise Stop(Issue("not_saved", f"Cannot save an input: {error}", (subject,))) from error
    if not given.inputs:
        raise Stop(Issue("nothing_checked", f"{options.replay} has no failed input for {name}"))
    start = (tuple([str(project), *search_path]), Path.cwd(), tuple(options_of_python))
    tree = Tree(project, project, frozenset(), *start)
    try:
        answer = run(tree, {name: case}, {}, compare=False, show=True, seconds=SECONDS)
    except (ProgramError, OSError) as error:
        raise Stop(Issue("program_error", str(error))) from error
    identity = subject.identity = answer.identities[name]
    if answer.cases[name].depends_on_code:
        raise Stop(not_independent([subject]))
    if identity.problem:
        raise Stop(Issue("program_error", identity.problem, (subject,)))
    try:
        # The inputs in the folder do not run, but its files must not contradict the other ones.
        known = given | before
        others = check_reports(known, name, cases, identity, answer.cases[name])
    except InputError as error:
        raise Stop(Issue("invalid_input", str(error), (subject,))) from error
    except (EvaluationError, OSError) as error:
        message = f"Cannot check the inputs of {name}: {error}"
        raise Stop(Issue("tool_error", message, (subject,))) from error
    items = replay(tree, case, identity, given.inputs, others)
    problem = None
    if folder:
        try:
            items = save_differences(
                folder, before.saved, case, identity, items, given.used_reports
            )
        except (InputError, OSError) as error:
            problem = Issue("not_saved", f"Cannot save an input: {error}", (subject,))
    used = {item.saved_as for item in items}
    unused = tuple(each for each in known.unused(cases) if each.file not in used)
    subject.result = Replay(tuple(items), unused, given.used_reports)
    show(lines_of(subject))
    if problem:
        raise Stop(problem)
    if any(item.outcome in WITHOUT_RESULT for item in items):
        message = f"Not all inputs of {name} have a result"
        raise Stop(Issue("incomplete_replay", message, (subject,)))


def select(found: Run, project: Path) -> Registered:
    """Add all selected cases and systems to the run, before any check. Return all of them."""
    options = found.options
    if not project.is_dir():
        raise Stop(Issue("project_not_found", f"{options.project} is not a folder"))
    try:
        cases, systems = read_cases(project), read_systems(project)
    except ProgramError as error:
        raise Stop(Issue("invalid_registration", str(error))) from error
    subjects = [Subject(name, case) for name, case in cases.items()]
    subjects += [
        Subject(name, system, is_skipped=not options.tla) for name, system in systems.items()
    ]
    found.subjects = [s for s in subjects if options.only in (None, s.name)]
    if not found.subjects and (options.only is not None or options.base is None):
        raise Stop(Issue("no_match", "No matching cases or systems in [tool.pyfv]"))
    is_selected = len(found.subjects) < len(subjects)
    found.is_partial = is_selected or any(subject.is_skipped for subject in subjects)
    found.is_planned = True
    return cases, systems


def check_subjects(found: Run, tree: Tree, answer: Answer, show: Show) -> list[Issue]:
    trivial, issues = [], []
    for subject in found.subjects:
        if isinstance(subject.registered, Case):
            subject.identity = answer.identities[subject.name]
            if PROVE in subject.required:
                report = subject.result = decide(answer.cases[subject.name])
                trivial += [subject] if report.depends_on_code else []
        elif not subject.is_skipped:
            operators = answer.systems[subject.name]
            issues += check_one_system(subject, subject.registered, tree.project, operators)
        if TEST not in subject.required:
            show(lines_of(subject))
    # A test runs functions, and they can change a file. So all tests come after all other checks.
    for subject in found.subjects:
        if TEST in subject.required and isinstance(subject.registered, Case):
            assert subject.identity
            issues += test_one_case(subject, subject.registered, tree, subject.identity)
            show(lines_of(subject))
    if trivial:
        issues.append(not_independent(trivial))
    return issues


def not_independent(subjects: list[Subject]) -> Issue:
    names = ", ".join(subject.name for subject in subjects)
    message = f"The code and the model must be independent: {names}"
    return Issue("not_independent", message, tuple(subjects))


def test_one_case(subject: Subject, case: Case, tree: Tree, identity: Identity) -> list[Issue]:
    assert case.testing is not None
    name = subject.name
    if os.name != "posix":
        reason = "the generated tests need Linux or macOS"
        return [Issue("tool_error", f"Cannot test {name}: {reason}", (subject,))]
    try:
        tested = run_tests(tree, case, case.testing, files=identity.files)
        subject.tested = tested
    except OSError as error:
        return [Issue("tool_error", f"Cannot test {name}: {error}", (subject,))]
    if tested.summary == NOT_TESTED:
        message = f"The generated tests of {name} are not complete"
        return [Issue("not_tested", message, (subject,))]
    return []


def with_files_in_git(tree: Tree) -> Tree:
    """Let a test find a file of the project that has the path of an installed package."""
    with suppress(GitError, OSError):  # a test does not need a repository
        return in_repository(tree)
    return tree


def check_one_system(
    subject: Subject, system: System, project: Path, operators: Operators
) -> list[Issue]:
    try:
        subject.result = check_system(project, system, operators)
    except (ToolsError, OSError, ValueError, SubprocessError) as error:
        return [Issue("tool_error", f"Cannot check {subject.name}: {error}", (subject,))]
    return []


def show_text(lines: list[str]) -> None:
    """Print each text as exactly one line. A name with `\\n` could imitate a result."""
    if lines:
        print(*map(printable, lines), sep="\n", flush=True)


def main(argv: list[str], search_path: list[str], options_of_python: list[str]) -> int:
    # As an exception, the signal also stops the programs that this process waits for.
    signal.signal(signal.SIGTERM, lambda number, _: sys.exit(128 + number))
    text = "Check that Python code gives the same result as a reviewed model, with a proof for all "
    text += "inputs. A case can also require generated tests. They RUN its code and its model."
    parser = argparse.ArgumentParser(prog="pyfv", description=text, epilog=EXIT_CODES)
    parser.add_argument("project", nargs="?", type=Path, default=Path("."))
    parser.add_argument("--only", metavar="NAME", help="check one case or system")
    parser.add_argument("--tla", action="store_true", help="check the TLA+ systems, needs Java")
    parser.add_argument("--base", metavar="REF", help="compare the models with this git version")
    parser.add_argument(
        "--accept-model-changes",
        action="store_true",
        help="show model changes, but do not fail. Use it only after a review",
    )
    parser.add_argument(
        "--format",
        choices=("text", "json"),
        default="text",
        help="the form of the results on the standard output",
    )
    parser.add_argument(
        "--replay",
        metavar="PATH",
        help="RUN the code and the model of the case --only NAME with the inputs from a JSON "
        "report, from a saved input, or from a folder of them. This is not a proof",
    )
    parser.add_argument(
        "--save", metavar="FOLDER", help="save each input for which --replay finds a difference"
    )
    parser.add_argument(
        "--gate",
        action="store_true",
        help="use the strict rules for a protected CI job. It needs --base and a clean checkout",
    )
    options = parser.parse_args(argv)
    if options.gate and options.base is None:
        parser.error("--gate compares the models with the approved version, so it needs --base REF")
    if options.gate and (
        options.only is not None or options.accept_model_changes or options.replay is not None
    ):
        parser.error(
            "--gate checks everything. Use it without --only, --accept-model-changes and --replay"
        )
    if options.replay is not None and options.only is None:
        parser.error("--replay runs the functions of the project, so it needs --only NAME")
    if options.replay is not None and (
        options.tla or options.base is not None or options.accept_model_changes
    ):
        parser.error("--replay is not a check. Use it without --tla and --base")
    if options.save is not None and options.replay is None:
        parser.error("--save needs --replay")
    if "" in (options.replay, options.save):
        parser.error("--replay and --save need a path")
    found = Run(
        Options(
            project=str(options.project),
            only=options.only,
            tla=options.tla,
            base=options.base,
            accepts_changes=options.accept_model_changes,
            replay=options.replay,
            save=options.save,
            gate=options.gate,
        )
    )
    is_text = options.format == "text"
    try:
        work = check if options.replay is None else check_replay
        work = check_commit if options.gate else work
        work(found, search_path, options_of_python, show_text if is_text else lambda _: None)
    except Stop as stop:
        found.issues += stop.issues
        for issue in stop.issues:
            print(*map(printable, one_block(issue.message)), sep="\n", file=sys.stderr)
    except Exception as error:  # a mistake in py-fv: the report must still say what is missing
        traceback.print_exc()
        found.issues.append(Issue("tool_error", f"py-fv stopped: {type(error).__name__}: {error}"))
    if not is_text:
        print(as_json(found), flush=True)
    elif decision := found.decision:
        show_text(lines_of_decision(decision))
    return found.exit_code
