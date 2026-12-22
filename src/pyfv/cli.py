"""Command line: check every case that `pyproject.toml` registers."""

import argparse
import importlib
import sys
from pathlib import Path
from typing import Any

from pyfv.base import BaseError, compare_with_base
from pyfv.config import read_cases
from pyfv.prove import Report, prove

EXIT_CODES = (
    "Exit codes: 0 = all goals proved, 1 = a goal is not proved, 2 = the check cannot run, "
    "3 = a person must approve a changed specification."
)


def hidden_modules(project: Path) -> list[str]:
    """Return project files that hide a module which the checker has already loaded.

    Production would use the project file, but the checker would use the other module.
    """
    names = {name.partition(".")[0] for name in sys.modules}
    files = [f"{name}{end}" for name in names for end in (".py", "/__init__.py")]
    return sorted(file for file in files if (project / file).exists())


def load(reference: str) -> Any:
    module, _, name = reference.partition(":")
    return getattr(importlib.import_module(module), name)


def show(name: str, report: Report) -> None:
    if report.untranslatable:
        print(f"{name}: NOT TRANSLATABLE\n  {report.untranslatable}")
        return
    proved = len(report.checks) - len(report.failures)
    print(f"{name}: {'PROVED' if report.ok else 'FAILED'} ({proved}/{len(report.checks)} goals)")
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


def show_comparison(project: Path, ref: str) -> bool:
    """Print the comparison with the base version. Return True if nothing needs approval."""
    commit, comparisons = compare_with_base(project, ref)
    print(f"\nSpecification compared with {ref} ({commit[:7]}):")
    for item in comparisons:
        print(f"{item.case}: {item.summary}")
        for line in item.details:
            print(f"  {line}")
    return not any(item.needs_approval for item in comparisons)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pyfv", description=__doc__, epilog=EXIT_CODES)
    parser.add_argument("project", nargs="?", type=Path, default=Path("."))
    parser.add_argument("--only", metavar="CASE", help="check one case")
    parser.add_argument("--base", metavar="REF", help="compare the models with this git version")
    parser.add_argument(
        "--accept-model-changes",
        action="store_true",
        help="show model changes, but do not fail. Use it only after a review",
    )
    options = parser.parse_args(argv)
    project: Path = options.project.resolve()
    cases = read_cases(project)
    if options.only:
        cases = {name: case for name, case in cases.items() if name == options.only}
    if not cases and not options.base:
        print("No matching cases in [tool.pyfv.cases]", file=sys.stderr)
        return 2
    if hidden := hidden_modules(project):
        print(f"These files hide an installed module: {', '.join(hidden)}", file=sys.stderr)
        return 2
    sys.path.insert(0, str(project))
    passed = True
    for name, case in cases.items():
        rules = load(case.rules) if case.rules else None
        report = prove(load(case.code), load(case.model), rules)
        show(name, report)
        passed &= report.ok

    accepted = True
    if options.base:
        try:
            accepted = show_comparison(project, options.base)
        except (BaseError, RuntimeError) as error:
            print(f"Cannot compare with {options.base}: {error}", file=sys.stderr)
            return 2
        if not accepted:
            print("\nA person must approve the changes to the specification.")
        accepted |= options.accept_model_changes
    if not passed:
        return 1
    return 0 if accepted else 3


if __name__ == "__main__":
    raise SystemExit(main())
