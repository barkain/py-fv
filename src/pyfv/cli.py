"""Command line: check every case and system that `pyproject.toml` registers."""

import argparse
import sys
from pathlib import Path

from pyfv.base import BaseError, compare_with_base, in_repository
from pyfv.config import ProgramError, read_cases, read_systems
from pyfv.git import GitError
from pyfv.snapshot import Tree
from pyfv.worker import Described, run

EXIT_CODES = (
    "Exit codes: 0 = all goals proved, 1 = a goal is not proved, 2 = the check cannot run, "
    "3 = a person must approve a changed specification."
)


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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pyfv", description=__doc__, epilog=EXIT_CODES)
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
    search_path = (str(project), *sys.path)
    tree = Tree(project, project, frozenset(), search_path, Path.cwd())
    try:
        tree = in_repository(tree) if has_base else tree
        answer = run(tree, cases, systems, tla=options.tla, compare=has_base, show=True)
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
    if not answer.passed:
        return 1
    if not accepted:
        return 3
    if not cases and not (systems and options.tla):
        print("Nothing was checked", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
