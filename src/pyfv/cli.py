"""Command line: check every case that `pyproject.toml` registers."""

import argparse
import importlib
import sys
import tomllib
from pathlib import Path
from typing import Any

from pyfv.prove import Report, prove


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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pyfv", description=__doc__)
    parser.add_argument("project", nargs="?", type=Path, default=Path("."))
    project: Path = parser.parse_args(argv).project.resolve()
    config = tomllib.loads((project / "pyproject.toml").read_text())
    cases: dict[str, dict[str, str]] = config.get("tool", {}).get("pyfv", {}).get("cases", {})
    if not cases:
        print("No cases in [tool.pyfv.cases]", file=sys.stderr)
        return 2
    sys.path.insert(0, str(project))
    passed = True
    for name, case in cases.items():
        rules = load(case["rules"]) if "rules" in case else None
        report = prove(load(case["code"]), load(case["model"]), rules)
        show(name, report)
        passed &= report.ok
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
