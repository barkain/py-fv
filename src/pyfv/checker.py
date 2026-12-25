"""Check every case and system that `pyproject.toml` registers.

This process decides and prints each verdict. It never imports the project: `cli` starts it without
the folders of the project, and a worker translates the project.
"""

import argparse
import signal
import sys
from pathlib import Path
from subprocess import SubprocessError

from pyfv.base import BaseError, compare_with_base, in_repository
from pyfv.config import ProgramError, read_cases, read_systems
from pyfv.git import GitError
from pyfv.proving import decide
from pyfv.snapshot import Tree
from pyfv.tla import ToolsError, check_system
from pyfv.worker import Answer, Described, Systems, run

EXIT_CODES = (
    "Exit codes: 0 = all goals proved, 1 = a goal is not proved, 2 = the check cannot run, "
    "3 = a person must approve a changed specification."
)


def show_verdicts(project: Path, answer: Answer, systems: Systems, *, tla: bool) -> bool:
    """Print the verdict of each case and system. Return True if all of them passed."""
    passed, trivial, errors = True, [], []
    for name, translation in answer.cases.items():
        report = decide(translation)
        print(*report.lines(name), sep="\n", flush=True)
        passed &= report.ok
        trivial += [name] if report.depends_on_code else []
    for name, system in systems.items():
        if not tla:
            print(f"{name}: NOT CHECKED (use --tla)")
            continue
        try:
            result = check_system(project, system, answer.systems[name])
        except (ToolsError, OSError, ValueError, SubprocessError) as error:
            errors.append(f"Cannot check {name}: {error}")
            continue
        print(f"{name}: {result.summary}", *(f"  {line}" for line in result.details), sep="\n")
        passed &= result.ok
    if trivial:
        names = ", ".join(trivial)
        errors.append(f"The code and the model must be independent: {names}")
    if errors:
        raise ProgramError("\n".join(errors))
    return passed


def show_comparison(tree: Tree, ref: str, described: Described | str) -> bool:
    """Print the comparison with the base version. Return True if nothing needs approval."""
    if isinstance(described, str):
        raise BaseError(described)
    commit, comparisons = compare_with_base(tree, ref, described)
    print(f"\nSpecification compared with {ref} ({commit[:7]}):")
    for item in comparisons:
        print(f"{item.case}: {item.summary}")
        for line in item.details:
            print(f"  {line}")
    return not any(item.needs_approval for item in comparisons)


def main(argv: list[str], search_path: list[str], options_of_python: list[str]) -> int:
    # As an exception, the signal also stops the programs that this process waits for.
    signal.signal(signal.SIGTERM, lambda number, _: sys.exit(128 + number))
    text = "Prove that Python code gives the same result as a reviewed model."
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
    options = parser.parse_args(argv)
    project: Path = options.project.absolute()
    if not project.is_dir():
        print(f"{options.project} is not a folder", file=sys.stderr)
        return 2
    try:
        cases, systems = read_cases(project), read_systems(project)
    except ProgramError as error:
        print(error, file=sys.stderr)
        return 2
    if options.only is not None:
        cases = {name: case for name, case in cases.items() if name == options.only}
        systems = {name: item for name, item in systems.items() if name == options.only}
    if not cases and not systems and (options.only is not None or options.base is None):
        print("No matching cases or systems in [tool.pyfv]", file=sys.stderr)
        return 2
    has_base = options.base is not None
    search_path = [str(project), *search_path]
    start = (tuple(search_path), Path.cwd(), tuple(options_of_python))
    tree = Tree(project, project, frozenset(), *start)
    try:
        tree = in_repository(tree) if has_base else tree
        answer = run(tree, cases, systems if options.tla else {}, compare=has_base, show=True)
        passed = show_verdicts(project, answer, systems, tla=options.tla)
    except (GitError, OSError) as error:
        print(f"Cannot compare with {options.base}: {error}", file=sys.stderr)
        return 2
    except ProgramError as error:
        print(error, file=sys.stderr)
        return 2
    accepted = True
    if has_base:
        try:
            accepted = show_comparison(tree, options.base, answer.described)
        except (BaseError, GitError, ProgramError, RuntimeError) as error:
            print(f"Cannot compare with {options.base}: {error}", file=sys.stderr)
            return 2
        if not accepted:
            print("\nA person must approve the changes to the specification.")
        accepted |= options.accept_model_changes
    if not passed:
        return 1
    if not accepted:
        return 3
    if not cases and not (systems and options.tla):
        print("Nothing was checked", file=sys.stderr)
        return 2
    return 0
