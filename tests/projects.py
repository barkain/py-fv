"""Projects for the tests of the command, and the schema of its JSON report."""

import json
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

DOCS = Path(__file__).parent.parent / "docs"
SCHEMA = json.loads((DOCS / "report.schema.json").read_text())
Draft202012Validator.check_schema(SCHEMA)

type Edit = Callable[[Path], None]
type Json = dict[str, Any]


def closed(schema: Any) -> Any:
    """Reject each field that the schema does not describe. A reader must accept a new one."""
    if isinstance(schema, list):
        return [closed(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    found = {key: closed(value) for key, value in schema.items()}
    return found | ({"additionalProperties": False} if "properties" in found else {})


VALIDATOR = Draft202012Validator(closed(SCHEMA))


def git(folder: Path, *arguments: str) -> None:
    identity = ["-c", "user.name=test", "-c", "user.email=test@example.com"]
    settings = [*identity, "-c", "commit.gpgsign=false"]
    subprocess.run(["git", *settings, *arguments], cwd=folder, check=True, capture_output=True)


def pyfv(project: Path, *options: str) -> subprocess.CompletedProcess[str]:
    command = [sys.executable, "-B", "-m", "pyfv.cli", project.name, *options]
    return subprocess.run(command, cwd=project.parent, capture_output=True, text=True)


def replace(file: str, old: str, new: str) -> Edit:
    def edit(project: Path) -> None:
        text = (project / file).read_text()
        assert old in text
        (project / file).write_text(text.replace(old, new))

    return edit


def write_case(folder: Path, code: str, model: str) -> Path:
    folder.mkdir(exist_ok=True)
    case = 'f = { code = "implementation:f", model = "reference:f" }'
    (folder / "pyproject.toml").write_text(f"[tool.pyfv.cases]\n{case}\n")
    (folder / "implementation.py").write_text(code)
    (folder / "reference.py").write_text(model)
    return folder


DEFECT = replace("shop/billing.py", "price - paid if", "price if")
