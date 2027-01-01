"""Projects for the tests of the command, and the schema of its JSON report."""

import json
import subprocess
import sys
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator
from referencing import Registry, Resource

from pyfv.config import Case
from pyfv.inputs import Found, read_inputs
from pyfv.reports import proofs_in
from pyfv.schema import INPUT, REPORT, check_form, schema_in

DOCS = Path(__file__).parent.parent / "docs"
SCHEMA, SAVED_SCHEMA = schema_in(REPORT), schema_in(INPUT)
Draft202012Validator.check_schema(SCHEMA)
Draft202012Validator.check_schema(SAVED_SCHEMA)

type Edit = Callable[[Path], None]
type Json = dict[str, Any]


def log_line(file: Path, text: str) -> str:
    """Return code for an import that adds a line to a file. `text` is an expression.

    A change of a file stops the check. But Python does not report what a function in C does.
    """
    flags = "os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600"
    return (
        f"import ctypes, os\nlog_file = ctypes.CDLL(None).open({bytes(file)!r}, {flags})\n"
        f"os.write(log_file, (str({text}) + '\\n').encode())\nos.close(log_file)\n"
    )


def closed(schema: Any) -> Any:
    """Reject each field that the schema does not describe. A reader must accept a new one."""
    if isinstance(schema, list):
        return [closed(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    found = {key: closed(value) for key, value in schema.items()}
    return found | ({"additionalProperties": False} if "properties" in found else {})


VALIDATOR = Draft202012Validator(closed(SCHEMA))
NEIGHBOUR: Any = (SCHEMA["$id"], Resource.from_contents(SCHEMA))
SAVED = Draft202012Validator(SAVED_SCHEMA, registry=Registry().with_resources([NEIGHBOUR]))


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


# py-fv cannot read these functions, and each call writes a file.
WRITES = "def f(x: int) -> int:\n    open('runs', 'a').write('x')\n"
NOT_READ = {
    "a decorator": f"from functools import cache\n\n@cache\n{WRITES}    return x\n",
    "a local name": f"{WRITES}    from math import floor\n    return floor(x)\n",
}

DEFECT = replace("shop/billing.py", "price - paid if", "price if")
BILLING = ("--only", "billing")


# --- Reports and replays ----------------------------------------------------------------------


def edit(file: Path, old: str, new: str) -> None:
    text = file.read_text()
    assert old in text
    file.write_text(text.replace(old, new))


def validate(report: Json) -> None:
    """Each report has the form of the schema, and py-fv can read it again."""
    VALIDATOR.validate(report)
    check_form(report, REPORT)
    if report["scope"] != "replay":  # it contains no proof
        proofs_in(report)


VERSIONS = {"python": "3.12.0", "pyfv": None, "z3": None, "cvc5": None, "tlc": "1.7.4"}
OPTIONS = {"only": None, "tla": False, "base": None, "accept_model_changes": False}
OPTIONS |= {"replay": None, "save": None}
RUN = {"versions": VERSIONS, "project": ".", "options": OPTIONS, "head": None, "dirty": None}
CASE = Case("implementation:f", "reference:f")
ORIGIN: Json = {"references": asdict(CASE), "program": None}


def read(place: Path, name: str = "f", *others: str) -> Found:
    """Read the inputs of a project with these cases."""
    return read_inputs(place, name, dict.fromkeys((name, *others), CASE))


def report_of(project: Path, *options: str) -> Json:
    run = pyfv(project, *options, "--format", "json")
    report: Json = json.loads(run.stdout)
    validate(report)
    assert report["exit_code"] == run.returncode
    return report


def replayed(report: Json) -> Json:
    [subject] = report["subjects"]
    assert subject["required"] == ["prove"]
    assert subject["methods"]["prove"] == {"summary": "NOT RUN"}, "a replay is never a proof"
    assert (report["scope"], "PROVED" in json.dumps(report)) == ("replay", False)
    found: Json = subject["methods"]["replay"]
    return found


def outcomes(report: Json) -> list[str]:
    return [item["outcome"] for item in replayed(report)["inputs"]]


def failed_report(project: Path, *options: str) -> Json:
    report = report_of(project, *options)
    assert report["exit_code"] == 1
    (project.parent / "report.json").write_text(json.dumps(report))
    return report
