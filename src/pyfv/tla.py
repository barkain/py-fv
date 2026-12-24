"""Check a TLA+ specification that uses Python models as its operators.

A person writes the system: processes, locks, crashes and time. The operators for the business
logic come from the Python models, through the same translation as the proofs. They are generated
for each run, so they cannot become outdated.
"""

import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import urllib.request
from collections import deque
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

import z3

from pyfv.annotations import field_types, function_types, is_record
from pyfv.config import System
from pyfv.isolation import Untranslatable, one_proof
from pyfv.solve import Status, solve
from pyfv.translate import (
    Record,
    Translator,
    Value,
    fresh,
    rules_of,
    shown_name,
    sort_of,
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


CHECKS = ("INVARIANT", "INVARIANTS", "PROPERTY", "PROPERTIES")

# The sections whose formulas TLC evaluates for the states of a system.
ACTIVE = (
    *CHECKS,
    "SPECIFICATION",
    "INIT",
    "NEXT",
    "CONSTRAINT",
    "CONSTRAINTS",
    "ACTION_CONSTRAINT",
    "ACTION_CONSTRAINTS",
)

# The sections of a .cfg file that contain only names, from the class ModelConfig of TLC.
NAMED = (*ACTIVE, "SYMMETRY", "VIEW")
KEYWORDS = frozenset([*NAMED, "CONSTANT", "CONSTANTS", "CHECK_DEADLOCK", "TYPE", "TYPE_CONSTRAINT"])
KEYWORDS |= {"ALIAS", "POSTCONDITION", "_PERIODIC", "_RL_REWARD"}  # only in newer versions of TLC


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
    if text is None or any(c == "`" or not (c in ESCAPES or c.isprintable()) for c in text):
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
            return shown_name(value)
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
    is_class = is_record(target)
    types = {"value": target} if is_class else function_types(target)
    inputs = {k: fresh(tp, k) for k, tp in types.items() if k != "return"}
    translator = Translator()
    with translator.given(name, *[(k, types[k], value) for k, value in inputs.items()]):
        result = None if is_class else translator.call(target, inputs)
    # TLA+ cannot show a wrong type or an error in Python, so prove that there is none.
    for goal in translator.goals:
        if solve(goal, GOAL_TIMEOUT_MS).status is not Status.PROVED:
            raise Untranslatable(f"{target.__name__}: not proved: {goal.name}")
    head = f"{name}({', '.join(inputs)}) ==\n    " if inputs else f"{name} ==\n    "
    valid = " /\\ ".join(is_valid(k, types[k], value) for k, value in inputs.items())
    if result is None:
        return head + valid
    if not inputs:
        return head + expression(result)
    # The proof is only about valid inputs, so TLC must stop for all others.
    # TLC stops at a function without values, and it shows the argument.
    none = max(inputs, key=len) + "_"  # TLA+ does not accept a second meaning for a name
    error = f'[{none} \\in {{}} |-> {none}]["{name}: an input is not valid for its type"]'
    return f"{head}IF {valid}\n    THEN {expression(result)}\n    ELSE {error}"


def is_valid(name: str, tp: Any, value: Value) -> str:
    """Write the condition that a value belongs to a type.

    First compare the whole value with a set. So a record must have exactly the fields of its
    class. Only what is true for every existing value follows, because a specification can assume
    it.
    """
    rules = [expression(rule.claim) for rule in rules_of(tp, value) if rule.assumable]
    return " /\\ ".join([rf"{name} \in {set_of(tp)}", *rules])


def set_of(tp: Any) -> str:
    """Return the TLA+ set for a type. The limits and the texts have rules of their own."""
    if is_record(tp):
        fields = [f"{name}: {set_of(kind)}" for name, kind in field_types(tp).items()]
        if not fields:
            raise Untranslatable(f"{tp.__name__} has no fields, so it has no TLA+ form")
        return "[" + ", ".join(fields) + "]"
    names = {z3.Z3_INT_SORT: "Int", z3.Z3_BOOL_SORT: "BOOLEAN", z3.Z3_BV_SORT: "STRING"}
    return names[sort_of(tp).kind()]


def generate(module: str, operators: dict[str, Any]) -> str:
    with one_proof():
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
    return [*java(folder), "tlc2.TLC", module]


def java(folder: Path) -> list[str]:
    options = ["-XX:+UseParallelGC", f"-Djava.io.tmpdir={folder}"]
    return ["java", *options, "-cp", str(tools())]


@dataclass(frozen=True, slots=True)
class Settings:
    """The content of a .cfg file."""

    words: tuple[str, ...]  # without the comments
    sections: dict[str, list[str]]  # keyword -> the names after it
    constants: dict[str, str | None]  # name -> the operator that replaces it, None for a value


class SettingsError(Exception):
    """The .cfg file contains something that py-fv does not read."""


def read_settings(text: str) -> Settings:
    """Read a .cfg file. Reject everything outside a small grammar.

    TLC gets only the words that this function returns. So both read the same settings.
    """
    if not all(c in "\n\t" or c.isprintable() for c in text):
        raise SettingsError("the .cfg file contains a special character")
    found = re.findall(r'\\\*[^\n]*|"(?:\\.|[^"\\\n])*"|<-|\w+(?:!\w+)*|\S', text)
    words = [word for word in found if not word.startswith("\\*")]
    sections: dict[str, list[str]] = {}
    constants: dict[str, str | None] = {}
    rest = deque(words)
    while rest:
        keyword = rest.popleft()
        if keyword in NAMED:
            section = sections.setdefault(keyword, [])
            while rest and is_name(rest[0]):
                section.append(rest.popleft())
        elif keyword in ("CONSTANT", "CONSTANTS"):
            while rest and is_name(rest[0]):
                name, value = read_constant(rest)
                if name in constants:
                    raise SettingsError(f"the .cfg file sets {name} two times")
                constants[name] = value
        elif keyword != "CHECK_DEADLOCK" or not rest or rest.popleft() not in ("TRUE", "FALSE"):
            raise SettingsError(f"the .cfg file contains `{keyword}`, which py-fv does not read")
    return Settings(tuple(words), sections, constants)


def is_name(word: str) -> bool:
    return re.fullmatch(r"\w+(!\w+)*", word) is not None and word not in KEYWORDS


def read_constant(rest: deque[str]) -> tuple[str, str | None]:
    """Read `Name = value` or `Name <- Operator`. TLC has more forms, such as `Name(0) = 1`."""
    name, sign = rest.popleft(), rest.popleft() if rest else ""
    if sign == "<-" and rest and is_name(rest[0]):
        return name, rest.popleft()
    if sign == "=" and is_value(rest):
        return name, None
    raise SettingsError(f"py-fv reads only `{name} = value` and `{name} <- Operator`")


def is_value(rest: deque[str]) -> bool:
    """Remove a number, a text, a name or a set from the words."""
    first = rest.popleft() if rest else ""
    if first != "{":
        return is_name(first) or first[:1] == '"' and len(first) > 1
    while rest and rest[0] != "}":
        if not is_value(rest) or not rest or rest[0] not in (",", "}"):
            return False
        if rest[0] == ",":
            rest.popleft()
    return bool(rest) and rest.popleft() == "}"


def settings_error(settings: Settings, operators: Iterable[str]) -> str | None:
    """Return the reason why a run with this .cfg file would not check the Python model."""
    if not any(settings.sections.get(keyword) for keyword in CHECKS):
        return "the .cfg file has no INVARIANT and no PROPERTY"
    if replaced := sorted(settings.constants.keys() & set(operators)):
        return f"the .cfg file replaces {replaced[0]}, which comes from the Python model"
    return None


def used_names(folder: Path, spec: str, settings: Settings, module: str) -> set[str]:
    """Return the operators of a module that the checked formulas use.

    Follow the definitions from the names in the .cfg file. SANY, the parser of TLC, exports the
    parsed specification. In the export, each definition has a number, and the entry of a module
    lists the definitions that its names mean. A name inside a definition has another number.
    """
    command = [*java(folder), "tla2sany.xml.XMLExporter", "-o", f"{spec}.tla"]
    run = subprocess.run(command, cwd=folder, capture_output=True, text=True, timeout=TIMEOUT_S)
    entries = {
        entry.findtext("UID", ""): entry[1]
        for entry in ElementTree.fromstring(run.stdout).iterfind("context/entry")
    }
    visible: dict[str, dict[str, str]] = {}  # module -> name -> number
    for entry in entries.values():
        if entry.tag == "ModuleNode":
            visible[entry.findtext("uniquename", "")] = {
                entries[number].findtext("uniquename", ""): number for number in references(entry)
            }
    names, generated = visible[spec], visible.get(module, {})
    uses = {number: references(entry) for number, entry in entries.items()}
    for name, other in settings.constants.items():
        if name in names:
            uses[names[name]] = {names[other]} if other in names else set()
    found: set[str] = set()
    active = [name for keyword in ACTIVE for name in settings.sections.get(keyword, [])]
    new = {names[name] for name in active if name in names}
    while new:
        found |= new
        new = {other for number in new for other in uses.get(number, ())} - found
    return {name for name, number in generated.items() if number in found}


def references(element: ElementTree.Element) -> set[str]:
    """Return the numbers in a definition. A local definition counts only where it is used."""
    if element.tag == "opDefs":
        return set()
    own = {element.findtext("UID", "")} if element.tag.endswith("Ref") else set()
    return own.union(*(references(child) for child in element))


def check_system(project: Path, system: System, load: Callable[[str], Any]) -> Result:
    """Generate the operators and explore every state of the specification."""
    spec = project / system.spec
    module = f"{spec.stem}Python"
    if not spec.with_suffix(".cfg").exists() or not spec.exists():
        return Result(False, "FAILED", (f"{system.spec} or its .cfg file does not exist",))
    content = spec.with_suffix(".cfg").read_bytes().decode(errors="replace")
    try:
        settings = read_settings(content.replace("\r\n", "\n"))
    except SettingsError as problem:
        return Result(False, "FAILED", (str(problem),))
    if error := settings_error(settings, system.operators):
        return Result(False, "FAILED", (error,))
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
        Path(directory, f"{spec.stem}.cfg").write_text("\n".join(settings.words))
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
        limits = [k for k in settings.sections if "CONSTRAINT" in k or k in ("SYMMETRY", "VIEW")]
        result = read_output(run.returncode, run.stdout, limits)
        if result.ok:
            used = used_names(Path(directory), spec.stem, settings, module)
            if unused := ", ".join(sorted(system.operators.keys() - used)):
                reason = f"the checked formulas do not use {unused} from EXTENDS {module}"
                return Result(False, "FAILED", (reason,))
    return result


def read_output(code: int, output: str, limits: Sequence[str] = ()) -> Result:
    """Accept only a complete run without errors. Anything else is a failure."""
    states = re.findall(r"([\d,]+) distinct states found, 0 states left on queue", output)
    finished = "Model checking completed. No error has been found." in output
    if code == 0 and finished and states:
        if states[-1] == "0":
            return Result(False, "FAILED", ("no state was found, so nothing was checked",))
        size = f"{states[-1]} states, limited by {', '.join(limits)}" if limits else ""
        return Result(True, f"CHECKED ({size or f'all {states[-1]} states'})")
    text = output[output.find("Error:") :] if "Error:" in output else "no result"
    parts = [
        part.splitlines() for part in re.split(r"^(?=Error:|State \d+:)|\n\n", text, flags=re.M)
    ]
    errors = [
        line if line.startswith("Error:") else f"  {line}"
        for part in parts
        if part and part[0].startswith("Error:") and "behavior" not in part[0]
        for line in part
    ]
    return Result(False, "FAILED", (*(errors or text.splitlines()[:20]), *steps(text)))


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
