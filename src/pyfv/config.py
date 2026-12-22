"""Read the registered cases from `pyproject.toml`."""

import tomllib
from dataclasses import dataclass
from pathlib import Path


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


def read_cases(project: Path) -> dict[str, Case]:
    path = project / "pyproject.toml"
    if not path.exists():
        return {}
    tool = tomllib.loads(path.read_text()).get("tool", {})
    return {name: Case(**case) for name, case in tool.get("pyfv", {}).get("cases", {}).items()}
