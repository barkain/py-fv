"""Check a TLA+ specification that uses Python models as its operators.

A person writes the system: processes, locks, crashes and time. The operators for the business
logic come from the Python models, through the same translation as the proofs. They are generated
for each run, so they cannot become outdated.
"""

import dataclasses
import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import z3

from pyfv.config import System
from pyfv.solve import Status, solve
from pyfv.source import Untranslatable
from pyfv.translate import (
    Record,
    Translator,
    Value,
    check_annotations,
    fresh,
    text_of,
)

TOOLS_URL = "https://github.com/tlaplus/tlaplus/releases/download/v1.7.4/tla2tools.jar"
TOOLS_SHA256 = "936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88"
TIMEOUT_S = 600
GOAL_TIMEOUT_MS = 20_000

INFIX = {
    z3.Z3_OP_AND: r"/\ ",
    z3.Z3_OP_OR: r"\/ ",
    z3.Z3_OP_IMPLIES: "=> ",
    z3.Z3_OP_EQ: "= ",
    z3.Z3_OP_DISTINCT: "# ",
    z3.Z3_OP_LE: "<= ",
    z3.Z3_OP_LT: "< ",
    z3.Z3_OP_GE: ">= ",
    z3.Z3_OP_GT: "> ",
    z3.Z3_OP_ADD: "+ ",
    z3.Z3_OP_SUB: "- ",
    z3.Z3_OP_MUL: "* ",
    z3.Z3_OP_IDIV: r"\div ",  # the divisor is a positive constant, so both round down
    z3.Z3_OP_MOD: "% ",
}


# In TLA+ and in Python, a backslash in a text starts a special character.
ESCAPES = {"\\": r"\\", '"': r"\"", "\n": r"\n", "\t": r"\t", "\r": r"\r", "\f": r"\f"}


class ToolsError(Exception):
    """TLC cannot run."""


@dataclass(frozen=True, slots=True)
class Result:
    ok: bool
    summary: str
    details: tuple[str, ...] = ()


# --- Python model to TLA+ --------------------------------------------------------------------


def quote(text: str | None) -> str:
    """Write a text as TLA+. Reject a character if it is not sure that TLC reads the same one."""
    if text is None or any(c not in ESCAPES and not c.isprintable() for c in text):
        raise Untranslatable(f"the text {text!r} has no TLA+ form")
    return '"' + "".join(ESCAPES.get(c, c) for c in text) + '"'


def expression(value: Value) -> str:
    """Write a symbolic value as TLA+. The names of the inputs are TLA+ names already."""
    if isinstance(value, Record):
        return "[" + ", ".join(f"{k} |-> {expression(v)}" for k, v in value.fields.items()) + "]"
    if z3.is_int_value(value):
        return str(value) if value.as_long() >= 0 else f"({value})"
    if z3.is_bv_value(value):
        return quote(text_of(value))
    kind = value.decl().kind()
    parts = [expression(child) for child in value.children()]
    match kind:
        case z3.Z3_OP_TRUE:
            return "TRUE"
        case z3.Z3_OP_FALSE:
            return "FALSE"
        case z3.Z3_OP_UNINTERPRETED if not parts:
            return str(value.decl().name())
        case z3.Z3_OP_ITE:
            return f"(IF {parts[0]} THEN {parts[1]} ELSE {parts[2]})"
        case z3.Z3_OP_NOT:
            return f"(~{parts[0]})"
        case z3.Z3_OP_UMINUS:
            return f"(-{parts[0]})"
        case z3.Z3_OP_AND | z3.Z3_OP_OR if len(parts) == 1:
            return parts[0]
        case z3.Z3_OP_DISTINCT if len(parts) != 2:
            pass
        case _ if kind in INFIX and len(parts) > 1:
            return "(" + f" {INFIX[kind]}".join(parts) + ")"
    raise Untranslatable(f"`{value.decl().name()}` has no TLA+ form")


def operator(name: str, target: Any) -> str:
    """Write a model function, or the rules of a dataclass, as a TLA+ operator."""
    is_class = isinstance(target, type) and dataclasses.is_dataclass(target)
    types = {"value": target} if is_class else check_annotations(target)
    inputs = {k: fresh(tp, k) for k, tp in types.items() if k != "return"}
    translator = Translator()
    with translator.given(name, *[(k, types[k], value) for k, value in inputs.items()]):
        if is_class:  # only what is true for every existing value, because a spec can assume it
            result = z3.And(z3.BoolVal(True), *translator.premises)
        else:
            result = translator.call(target, inputs)
    # TLA+ cannot show a wrong type or an error in Python, so prove that there is none.
    for goal in translator.goals:
        if solve(goal, GOAL_TIMEOUT_MS).status is not Status.PROVED:
            raise Untranslatable(f"{target.__name__}: not proved: {goal.name}")
    return f"{name}({', '.join(inputs)}) ==\n    {expression(result)}"


def generate(module: str, operators: dict[str, Any]) -> str:
    body = "\n\n".join(operator(name, target) for name, target in operators.items())
    if not body.isascii():
        raise Untranslatable("TLA+ supports only ASCII characters in names and texts")
    return f"---- MODULE {module} ----\nEXTENDS Integers\n\n{body}\n====\n"


# --- TLC -------------------------------------------------------------------------------------


def tools() -> Path:
    """Return the TLA+ tools. Download one fixed version, and check its hash on each run."""
    if own := os.environ.get("PYFV_TLA_TOOLS"):
        return Path(own)
    cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "pyfv"
    path = cache / f"tla2tools-{TOOLS_SHA256[:12]}.jar"
    if not path.exists():
        cache.mkdir(parents=True, exist_ok=True)
        try:
            with urllib.request.urlopen(TOOLS_URL, timeout=60) as response:
                content = response.read()
        except OSError as error:
            raise ToolsError(f"cannot download the TLA+ tools: {error}") from error
        with tempfile.NamedTemporaryFile(dir=cache, delete=False) as file:
            file.write(content)
        Path(file.name).replace(path)
    if hashlib.sha256(path.read_bytes()).hexdigest() != TOOLS_SHA256:
        raise ToolsError(f"{path} does not have the expected hash")
    return path


def spec_files(project: Path, system: System) -> list[Path]:
    folder = (project / system.spec).parent
    return sorted([*folder.glob("*.tla"), *folder.glob("*.cfg")])


def tlc(module: str, folder: Path) -> list[str]:
    """Return the command that checks one module.

    TLC writes its standard modules to the temporary folder of Java. With a shared folder, two
    TLC processes can disturb each other.
    """
    options = ["-XX:+UseParallelGC", f"-Djava.io.tmpdir={folder}"]
    return ["java", *options, "-cp", str(tools()), "tlc2.TLC", module]


def check_system(project: Path, system: System, load: Callable[[str], Any]) -> Result:
    """Generate the operators and explore every state of the specification."""
    spec = project / system.spec
    module = f"{spec.stem}Python"
    if not spec.with_suffix(".cfg").exists() or not spec.exists():
        return Result(False, "FAILED", (f"{system.spec} or its .cfg file does not exist",))
    settings = re.sub(r"\\\*.*", "", spec.with_suffix(".cfg").read_text())
    if not re.search(r"\b(INVARIANTS?|PROPERTY|PROPERTIES)\s+\w", settings):
        return Result(False, "FAILED", ("the .cfg file has no INVARIANT and no PROPERTY",))
    if (spec.parent / f"{module}.tla").exists():
        return Result(False, "FAILED", (f"{module}.tla must not exist: py-fv generates it",))
    try:
        text = generate(module, {name: load(ref) for name, ref in system.operators.items()})
    except Untranslatable as error:
        return Result(False, "NOT TRANSLATABLE", (str(error),))
    if shutil.which("java") is None:
        raise ToolsError("Java is not installed")

    with tempfile.TemporaryDirectory(prefix="pyfv-") as directory:
        for file in spec_files(project, system):
            shutil.copy(file, directory)
        Path(directory, f"{module}.tla").write_text(text)
        try:
            run = subprocess.run(
                tlc(spec.stem, Path(directory)),
                cwd=directory,
                capture_output=True,
                text=True,
                timeout=TIMEOUT_S,
            )
        except subprocess.TimeoutExpired:
            return Result(False, "OPEN", (f"TLC did not finish in {TIMEOUT_S} seconds",))
    return read_output(run.returncode, run.stdout)


def read_output(code: int, output: str) -> Result:
    """Accept only a complete run without errors. Anything else is a failure."""
    states = re.findall(r"([\d,]+) distinct states found, 0 states left on queue", output)
    finished = "Model checking completed. No error has been found." in output
    if states and states[-1] == "0":
        return Result(False, "FAILED", ("no state was found, so nothing was checked",))
    if code == 0 and finished and states:
        return Result(True, f"CHECKED (all {states[-1]} states)")
    lines = output[output.find("Error:") :].splitlines() if "Error:" in output else ["no result"]
    errors = [line for line in lines if line.startswith("Error:") and "behavior" not in line]
    return Result(False, "FAILED", (*(errors or lines[:20]), *steps("\n".join(lines))))


def steps(output: str) -> list[str]:
    """Return the steps that lead to an error. Show only the variables that change."""
    shown: list[str] = []
    before: dict[str, str] = {}
    for block in re.split(r"^(?=State \d+: |Back to state)", output, flags=re.MULTILINE)[1:]:
        title, _, body = block.partition("\n\n")[0].partition("\n")
        shown.append(re.sub(r"^(State \d+): <(Initial|\w+).*", r"\1: \2", title))
        now = {
            name: re.sub(r"\s+", " ", value).strip()
            for name, value in re.findall(r"^/\\ (\w+) = (.*?)(?=^/\\ |\Z)", body, re.S | re.M)
        }
        shown += [f"  {k} = {v}" for k, v in now.items() if before.get(k) != v]
        before = now or before
    return shown
