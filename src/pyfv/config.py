"""Read the registered cases and systems from `pyproject.toml`, and import their modules."""

import importlib
import sys
import tomllib
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import Any


class ProgramError(Exception):
    """py-fv cannot read the registration or import the modules of a project."""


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
    """Read a table of [tool.pyfv]. Reject a name with a typing error, for example `case`."""
    path = project / "pyproject.toml"
    if not path.exists():
        return {}
    try:
        settings = tomllib.loads(path.read_text()).get("tool", {}).get("pyfv", {})
    except ValueError as error:
        raise ProgramError(f"pyproject.toml: {error}") from error
    if unknown := settings.keys() - {"cases", "systems"}:
        raise ProgramError(f"Unknown names in [tool.pyfv]: {', '.join(sorted(unknown))}")
    table: dict[str, Any] = settings.get(kind, {})
    return table


def read_cases(project: Path) -> dict[str, Case]:
    return {name: create(Case, name, v) for name, v in read_settings(project, "cases").items()}


def read_systems(project: Path) -> dict[str, System]:
    return {name: create(System, name, v) for name, v in read_settings(project, "systems").items()}


def create[T: (Case, System)](kind: type[T], name: str, values: dict[str, Any]) -> T:
    try:
        made: T = kind(**values)
        texts = made.references if isinstance(made, Case) else [made.spec, *made.operators.values()]
        if all(isinstance(text, str) for text in texts):
            return made
    except (AttributeError, TypeError) as error:
        raise ProgramError(f"The registration of {name} is not correct: {error}") from error
    raise ProgramError(f"The registration of {name} must contain only texts")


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
        except Exception as error:
            traceback.print_exception(error)
            reason = f"{type(error).__name__}: {error}"
            raise ProgramError(f"Cannot import {module}: {reason}") from error
