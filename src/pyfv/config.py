"""Read the registered cases and systems from `pyproject.toml`, and import their modules."""

import importlib
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True, slots=True)
class Case:
    """References have the form `package.module:function`."""

    code: str
    model: str
    rules: str | None = None

    def __getitem__(self, key: str) -> str | None:
        return {"code": self.code, "model": self.model, "rules": self.rules}[key]

    @property
    def references(self) -> list[str]:
        return [reference for reference in (self.code, self.model, self.rules) if reference]


@dataclass(frozen=True, slots=True)
class System:
    """A TLA+ specification, and the Python models that become TLA+ operators in it."""

    spec: str
    operators: dict[str, str]


def read_settings(project: Path, kind: str) -> dict[str, Any]:
    path = project / "pyproject.toml"
    if not path.exists():
        return {}
    tool = tomllib.loads(path.read_text()).get("tool", {})
    settings: dict[str, Any] = tool.get("pyfv", {}).get(kind, {})
    return settings


def unknown_tables(project: Path) -> list[str]:
    """Return names that py-fv does not read, for example `case` instead of `cases`."""
    path = project / "pyproject.toml"
    tool = tomllib.loads(path.read_text()).get("tool", {}) if path.exists() else {}
    return sorted(tool.get("pyfv", {}).keys() - {"cases", "systems"})


def read_cases(project: Path) -> dict[str, Case]:
    return {name: Case(**case) for name, case in read_settings(project, "cases").items()}


def read_systems(project: Path) -> dict[str, System]:
    return {name: System(**system) for name, system in read_settings(project, "systems").items()}


class ProgramError(Exception):
    """py-fv cannot import the modules of the project."""


def hidden_modules(project: Path) -> list[str]:
    """Return project files that hide a module which the checker has already loaded.

    Production would use the project file, but the checker would use the other module.
    """
    names = {name.partition(".")[0] for name in sys.modules}
    files = [f"{name}{end}" for name in names for end in (".py", "/__init__.py")]
    return sorted(file for file in files if (project / file).exists())


def import_program(project: Path, cases: dict[str, Case], systems: dict[str, System]) -> None:
    """Import all modules before any check, because one module can change another one."""
    if hidden := hidden_modules(project):
        raise ProgramError(f"These files hide an installed module: {', '.join(hidden)}")
    references = [reference for case in cases.values() for reference in case.references]
    references += [reference for item in systems.values() for reference in item.operators.values()]
    for module in (reference.partition(":")[0] for reference in references):
        try:
            importlib.import_module(module)
        except SystemExit as error:  # its exit code 0 would look like a successful check
            raise ProgramError(f"The import of {module} stops the interpreter") from error
