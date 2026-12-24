"""Read the registered cases and systems from `pyproject.toml`."""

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
    def code_module(self) -> str:
        return self.code.partition(":")[0]

    @property
    def spec_modules(self) -> list[str]:
        return sorted({ref.partition(":")[0] for ref in (self.model, self.rules) if ref})


@dataclass(frozen=True, slots=True)
class System:
    """A TLA+ specification, and the Python models that become TLA+ operators in it."""

    spec: str
    operators: dict[str, str]

    @property
    def modules(self) -> list[str]:
        return sorted({ref.partition(":")[0] for ref in self.operators.values()})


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
