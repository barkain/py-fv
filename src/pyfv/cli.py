"""Command line: check every case and system that `pyproject.toml` registers."""

import argparse
import sys
from pathlib import Path

from pyfv.base import BaseError, compare_with_base
from pyfv.config import (
    Case,
    ProgramError,
    import_program,
    read_cases,
    read_systems,
)
from pyfv.git import GitError
from pyfv.isolation import Untranslatable
from pyfv.prove import Report, prove
from pyfv.source import load
from pyfv.tla import ToolsError, check_system

EXIT_CODES = (
    "Exit codes: 0 = all goals proved, 1 = a goal is not proved, 2 = the check cannot run, "
    "3 = a person must approve a changed specification."
)


def check_case(case: Case) -> Report:
    try:
        rules = load(case.rules) if case.rules is not None else None
        return prove(load(case.code), load(case.model), rules)
    except Untranslatable as error:
        return Report((), str(error))


def show(name: str, report: Report) -> None:
    if report.untranslatable:
        print(f"{name}: NOT TRANSLATABLE\n  {report.untranslatable}")
        return
    proved = len(report.checks) - len(report.failures)
    print(f"{name}: {'PROVED' if report.ok else 'FAILED'} ({proved}/{len(report.checks)} goals)")
    if report.shared:
        print(f"  Not compared, because both sides use it: {', '.join(report.shared)}")
    seen: set[tuple[str, str]] = set()
    for check in report.failures:
        if (check.name, check.where) in seen:
            continue
        seen.add((check.name, check.where))
        place = f" [{check.where}]" if check.where else ""
        answers = ", ".join(f"{solver}: {answer}" for solver, answer in check.answers.items())
        print(f"  {check.status}: {check.name}{place} ({answers})")
        if check.example:
            print("    " + ", ".join(f"{k}={v}" for k, v in check.example.items()))
    if any(key.startswith("total ") for c in report.failures for key in c.example):
        print(
            "  Note: `total` values describe an unfinished loop. Real inputs may never reach them."
        )


def show_comparison(project: Path, ref: str, search_path: tuple[str, ...]) -> bool:
    """Print the comparison with the base version. Return True if nothing needs approval."""
    commit, comparisons = compare_with_base(project, ref, search_path)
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
    try:
        cases, systems = read_cases(project), read_systems(project)
    except ProgramError as error:
        print(error, file=sys.stderr)
        return 2
    everything = cases, systems
    if options.only is not None:
        cases = {name: case for name, case in cases.items() if name == options.only}
        systems = {name: item for name, item in systems.items() if name == options.only}
    if not cases and not systems and (options.only is not None or options.base is None):
        print("No matching cases or systems in [tool.pyfv]", file=sys.stderr)
        return 2
    sys.path.insert(0, str(project))
    search_path = tuple(sys.path)
    try:
        # The comparison always reads all cases.
        import_program(project, *((cases, systems) if options.base is None else everything))
    except ProgramError as error:
        print(error, file=sys.stderr)
        return 2
    passed = True
    for name, case in cases.items():
        report = check_case(case)
        show(name, report)
        passed &= report.ok

    for name, system in systems.items():
        if not options.tla:
            print(f"{name}: NOT CHECKED (use --tla)")
            continue
        try:
            result = check_system(project, system, load)
        except ToolsError as error:
            print(f"Cannot check {name}: {error}", file=sys.stderr)
            return 2
        print(f"{name}: {result.summary}")
        for line in result.details:
            print(f"  {line}")
        passed &= result.ok

    accepted = True
    if options.base is not None:
        try:
            accepted = show_comparison(project, options.base, search_path)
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


if __name__ == "__main__":
    raise SystemExit(main())
