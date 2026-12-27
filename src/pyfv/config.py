"""Read the registered cases and systems from `pyproject.toml`, and import their modules."""

import importlib
import re
import sys
import tomllib
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pyfv.isolation import LIBRARIES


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
        all_of_them = (self.code, self.model, self.rules)
        return [reference for reference in all_of_them if reference is not None]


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
        content = tomllib.loads(path.read_text(encoding="utf-8"))
    except ValueError as error:
        raise ProgramError(f"pyproject.toml: {error}") from error
    settings = table(table(content, "tool"), "pyfv")
    if unknown := settings.keys() - {"cases", "systems"}:
        raise ProgramError(f"Unknown names in [tool.pyfv]: {', '.join(sorted(unknown))}")
    return table(settings, kind)


def table(content: dict[str, Any], name: str) -> dict[str, Any]:
    """Return a table, or an empty one if the file does not have it."""
    found = content.get(name, {})
    if type(found) is not dict:
        raise ProgramError(f"pyproject.toml: {name} must be a table")
    return found


def read_cases(project: Path) -> dict[str, Case]:
    return {name: create(Case, name, v) for name, v in read_settings(project, "cases").items()}


def read_systems(project: Path) -> dict[str, System]:
    return {name: create(System, name, v) for name, v in read_settings(project, "systems").items()}


def create[T: (Case, System)](kind: type[T], name: str, values: Any) -> T:
    """Check each value, because a wrong one must never mean that a check is left out."""
    try:
        made: T = kind(**values)
        check_registration(made)
    except (TypeError, ValueError) as error:
        raise ProgramError(f"The registration of {name} is not correct: {error}") from error
    return made


def check_registration(made: Case | System) -> None:
    if isinstance(made, Case):
        references = made.references
        if made.code == made.model:
            raise ValueError("the code and the model are the same function")
    else:
        if type(made.spec) is not str or not made.spec.endswith(".tla"):
            raise ValueError("spec must be the path of a .tla file")
        if type(made.operators) is not dict or not made.operators:
            raise ValueError("operators must be a table with one operator or more")
        for name in made.operators:
            if not re.fullmatch(r"[A-Za-z]\w*", name, re.ASCII):
                raise ValueError(f"{name!r} is not a name for a TLA+ operator")
        references = list(made.operators.values())
    for reference in references:
        if not is_reference(reference):
            raise ValueError(f"{reference!r} must have the form 'package.module:name'")


def is_reference(value: Any) -> bool:
    if type(value) is not str:
        return False
    module, _, name = value.partition(":")
    return all(part.isidentifier() for part in (*module.split("."), name))


def hidden_modules(project: Path) -> list[str]:
    """Return project files that hide a module which the checker has already loaded.

    Production would use the project file, but the checker would use the other module.
    """
    names = {name.partition(".")[0] for name in sys.modules} | {*LIBRARIES}
    files = [f"{name}{end}" for name in names for end in (".py", "/__init__.py")]
    return sorted(file for file in files if (project / file).exists())


def import_program(project: Path, cases: dict[str, Case], systems: dict[str, System]) -> None:
    """Import all modules before any check, because one module can change another one."""
    references = [reference for case in cases.values() for reference in case.references]
    references += [reference for item in systems.values() for reference in item.operators.values()]
    import_modules(project, [reference.partition(":")[0] for reference in references])


def import_modules(project: Path, modules: list[str]) -> None:
    if hidden := hidden_modules(project):
        raise ProgramError(f"These files hide an installed module: {', '.join(hidden)}")
    for module in modules:
        try:
            importlib.import_module(module)
        except SystemExit as error:  # its exit code 0 would look like a successful check
            raise ProgramError(f"The import of {module} stops the interpreter") from error
        except Exception as error:
            traceback.print_exception(error)
            reason = f"{type(error).__name__}: {error}"
            raise ProgramError(f"Cannot import {module}: {reason}") from error
    for module in modules:
        places = (project / f"{module.replace('.', '/')}{end}" for end in ("/__init__.py", ".py"))
        expected = next((file for file in places if file.is_file()), None)
        loaded = getattr(sys.modules.get(module), "__file__", None)
        if expected and (type(loaded) is not str or Path(loaded).resolve() != expected.resolve()):
            raise ProgramError(f"Python imports {module} from {loaded}, and not from {expected}")
