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
import zipfile
from collections import Counter, deque
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field, replace
from functools import cache
from itertools import takewhile
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

import z3

from pyfv.annotations import field_types, function_types, is_record
from pyfv.config import System
from pyfv.isolation import Untranslatable, count_steps, find_generated, one_proof
from pyfv.solve import Problem, Status, problem_of, solve
from pyfv.translate import (
    Record,
    Term,
    Translator,
    Value,
    fresh,
    rules_of,
    shown_name,
    sort_of,
    text_of,
)

TOOLS_VERSION = "1.7.4"
TOOLS_URL = f"https://github.com/tlaplus/tlaplus/releases/download/v{TOOLS_VERSION}/tla2tools.jar"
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


# The sections of a .cfg file, from the class ModelConfig of TLC.
INVARIANTS = ("INVARIANT", "INVARIANTS")
PROPERTIES = ("PROPERTY", "PROPERTIES")
SYSTEM = ("SPECIFICATION", "INIT", "NEXT")
NAMED = (*INVARIANTS, *PROPERTIES, *SYSTEM)  # they contain only names
# With one of these, TLC does not look at some states. So an error there stays hidden.
LIMITS = {"CONSTRAINT", "CONSTRAINTS", "ACTION_CONSTRAINT", "ACTION_CONSTRAINTS"}
LIMITS |= {"SYMMETRY", "VIEW"}
KEYWORDS = LIMITS.union(NAMED, ("CONSTANT", "CONSTANTS", "CHECK_DEADLOCK"))
KEYWORDS |= {"TYPE", "TYPE_CONSTRAINT"}
KEYWORDS |= {"ALIAS", "POSTCONDITION", "_PERIODIC", "_RL_REWARD"}  # only in newer versions of TLC

# The modules and operators of TLC that always have the same meaning. Others can stop the search,
# make it random, or give another value in each state, for example `TLCGet` and `RandomElement`.
PURE_MODULES = {"Bags", "FiniteSets", "Integers", "Naturals", "RealTime", "Reals", "Sequences"}
PURE_OPERATORS = {":>", "@@", "Assert", "Permutations", "Print", "PrintT", "SortSeq"}
PURE_OPERATORS |= {"TLCEval", "ToString"}

# The first words of messages from SANY and TLC, and the first words after a message.
WARNINGS = ("Warning:", "!! WARNING:", "*** Warnings:")
MISTAKES = ("***Parse Error***", "*** Errors:")
ENDS = ("(Use ", "Computing ", "Finished ", "Parsing ", "Residual ", "Semantic ", "Starting...")

# The levels of a formula in SANY, and the kind of a declared constant.
FIXED, STATE, TEMPORAL = "0", "1", "3"
CONSTANT = "2"


class ToolsError(Exception):
    """TLC cannot run."""


@dataclass(frozen=True, slots=True)
class Operators:
    """The generated module of a system. It has no object of the project."""

    text: str = ""
    problems: tuple[Problem, ...] = ()  # the goals that must hold for each operator
    untranslatable: str | None = None


@dataclass(frozen=True, slots=True)
class Result:
    ok: bool
    summary: str
    details: tuple[str, ...] = ()
    states: int | None = None  # only for a complete search without errors
    checks_deadlock: bool | None = None


# --- Python model to TLA+ --------------------------------------------------------------------


def quote(text: str | None) -> str:
    """Write a text as TLA+. Reject a character if it is not sure that TLC reads the same one."""
    if text is None or any(c == "`" or not (c in ESCAPES or c.isprintable()) for c in text):
        raise Untranslatable(f"the text {text!r} has no TLA+ form")
    return '"' + "".join(ESCAPES.get(c, c) for c in text) + '"'


def expression(value: Value, free: str) -> str:
    """Write a symbolic value as TLA+. The names of the inputs are TLA+ names already.

    A part that occurs several times gets a name that starts with `free`. Without this, the text
    can be two times longer after each `if`.
    """
    uses, new = Counter[int](), list(terms_in(value))
    while new:
        term = new.pop()
        uses[term.get_id()] += 1
        if uses[term.get_id()] == 1:
            count_steps()
            new += term.children()
    names, definitions = dict[int, str](), list[str]()

    def written(term: Value) -> str:
        if isinstance(term, Record):
            return f"[{', '.join(f'{k} |-> {written(v)}' for k, v in term.fields.items())}]"
        if name := names.get(key := term.get_id()):
            return name
        text = form(term, [written(part) for part in term.children()])
        if uses[key] == 1 or not term.children():
            return text
        names[key] = f"{free}{len(names) + 1}"
        definitions.append(f"{names[key]} == {text}")
        return names[key]

    result = written(value)
    return f"(LET {' '.join(definitions)} IN {result})" if definitions else result


def terms_in(value: Value) -> Iterator[Term]:
    """Return each number, bool and text of a value."""
    count_steps()
    if isinstance(value, Record):
        for part in value.fields.values():
            yield from terms_in(part)
    else:
        yield value


def form(value: Term, parts: list[str]) -> str:
    """Write one term with the texts of its parts."""
    if z3.is_int_value(value):
        return str(value) if value.as_long() >= 0 else f"({value})"
    if z3.is_bv_value(value):
        return quote(text_of(value))
    match value.decl().kind():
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
        case kind if kind in INFIX and len(parts) > 1:
            return "(" + f" {INFIX[kind]}".join(parts) + ")"
    raise Untranslatable(f"`{value.decl().name()}` has no TLA+ form")


def operator(name: str, target: Any, others: Iterable[str]) -> tuple[str, list[Problem]]:
    """Write a model function, or the rules of a dataclass, as a TLA+ operator.

    TLA+ cannot show a wrong type or an error in Python. So also return the goals which say that
    there is none.
    """
    is_class = is_record(target)
    types = {"value": target} if is_class else function_types(target)
    inputs = {k: fresh(tp, k) for k, tp in types.items() if k != "return"}
    translator = Translator()
    with translator.given(name, *[(k, types[k], value) for k, value in inputs.items()]):
        result = None if is_class else translator.call(target, inputs)
    problems = [
        replace(problem_of(goal), name=f"{target.__name__}: not proved: {goal.name}")
        for goal in translator.goals
    ]
    head = f"{name}({', '.join(inputs)}) ==\n    " if inputs else f"{name} ==\n    "
    # TLA+ does not accept two meanings for a name. So this name is longer than all others.
    free = f"part_{max([*inputs, *others], key=len)}"
    valid = " /\\ ".join(is_valid(k, types[k], value, free) for k, value in inputs.items())
    if result is None:
        return head + valid, problems
    if not inputs:
        return head + expression(result, free), problems
    # The proof is only about valid inputs, so TLC must stop for all others.
    # TLC stops at a function without values, and it shows the argument.
    error = f'[{free} \\in {{}} |-> {free}]["{name}: an input is not valid for its type"]'
    return f"{head}IF {valid}\n    THEN {expression(result, free)}\n    ELSE {error}", problems


def is_valid(name: str, tp: Any, value: Value, free: str) -> str:
    """Write the condition that a value belongs to a type.

    First compare the whole value with a set. So a record must have exactly the fields of its
    class. Only what is true for every existing value follows, because a specification can assume
    it.
    """
    rules = [expression(rule.claim, free) for rule in rules_of(tp, value) if rule.assumable]
    return " /\\ ".join([rf"{name} \in {set_of(tp)}", *rules])


def set_of(tp: Any) -> str:
    """Return the TLA+ set for a type. The limits and the texts have rules of their own."""
    count_steps()
    if is_record(tp):
        fields = [f"{name}: {set_of(kind)}" for name, kind in field_types(tp).items()]
        if not fields:
            raise Untranslatable(f"{tp.__name__} has no fields, so it has no TLA+ form")
        return "[" + ", ".join(fields) + "]"
    names = {z3.Z3_INT_SORT: "Int", z3.Z3_BOOL_SORT: "BOOLEAN", z3.Z3_BV_SORT: "STRING"}
    return names[sort_of(tp).kind()]


def generate(module: str, targets: dict[str, Any]) -> Operators:
    """Write the module with an operator for each function or class."""
    with one_proof():
        parts = [operator(name, target, targets) for name, target in targets.items()]
    body = "\n\n".join(text for text, _ in parts)
    if not body.isascii():
        raise Untranslatable("TLA+ supports only ASCII characters in names and texts")
    text = f"---- MODULE {module} ----\nEXTENDS Integers\n\n{body}\n====\n"
    return Operators(text, tuple(problem for _, problems in parts for problem in problems))


def operators_of(system: System, load: Callable[[str], Any]) -> Operators:
    """Translate the operators that a system registers."""
    try:
        targets = {name: load(reference) for name, reference in system.operators.items()}
        return generate(module_of(system), targets)
    except Untranslatable as error:
        return Operators(untranslatable=str(error))


def module_of(system: System) -> str:
    return f"{Path(system.spec).stem}Python"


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
    found = sorted([*folder.glob("*.tla"), *folder.glob("*.cfg")])
    if other := [file.name for file in found if not file.is_file()]:  # a named pipe has no end
        raise OSError(f"{other[0]} is not a file")
    return found


def tlc(module: str, folder: Path) -> list[str]:
    """Return the command that checks one module.

    TLC writes its standard modules to the temporary folder of Java. With a shared folder, two
    TLC processes can disturb each other.
    """
    return [*java(folder), "tlc2.TLC", module]


def java(folder: Path) -> list[str]:
    options = ["-XX:+UseParallelGC", "-Xss8m", f"-Djava.io.tmpdir={folder}"]
    return ["java", *options, "-cp", str(tools())]


@dataclass(frozen=True, slots=True)
class Settings:
    """The content of a .cfg file."""

    words: tuple[str, ...]  # without the comments
    sections: dict[str, list[str]]  # keyword -> the names after it
    constants: dict[str, str | None]  # name -> the operator that replaces it, None for a value
    checks_deadlock: bool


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
    if any(word.startswith('"') and "\\" in word for word in words):
        raise SettingsError(r"a text with \ has another meaning in a .cfg file than in TLA+")
    sections: dict[str, list[str]] = {}
    constants: dict[str, str | None] = {}
    checks_deadlock = True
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
        elif keyword in LIMITS:
            raise SettingsError(
                f"with {keyword}, TLC does not check all states. Write the limit in the "
                "specification, for example in its next-state action"
            )
        elif keyword == "CHECK_DEADLOCK" and rest and rest[0] in ("TRUE", "FALSE"):
            checks_deadlock = rest.popleft() == "TRUE"
        else:
            raise SettingsError(f"the .cfg file contains `{keyword}`, which py-fv does not read")
    return Settings(tuple(words), sections, constants, checks_deadlock)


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
    if not any(settings.sections.get(keyword) for keyword in (*INVARIANTS, *PROPERTIES)):
        return "the .cfg file has no INVARIANT and no PROPERTY"
    for keyword in SYSTEM:
        if len(settings.sections.get(keyword, [""])) != 1:
            return f"the .cfg file must have exactly one name after {keyword}"
    if replaced := sorted(settings.constants.keys() & set(operators)):
        return f"the .cfg file replaces {replaced[0]}, which comes from the Python model"
    return None


PLUSCAL = re.compile(rb"--(fair\s+)?algorithm|BEGIN TRANSLATION")
CHECKSUM = re.compile(rb"(BEGIN TRANSLATION)[^\n]*")

# What the names of a module mean in one of its instances: a formula, and the scope around it.
type Scope = dict[str, tuple[ElementTree.Element, "Scope"]]


@dataclass(slots=True)
class Specification:
    """The definitions of a specification, as TLC reads them.

    SANY, the parser of TLC, exports the parsed specification. In the export, each definition has
    a number, and the entry of a module lists the definitions that its names mean. A name inside a
    definition has another number.
    """

    entries: dict[str, ElementTree.Element]  # number -> definition
    modules: dict[str, dict[str, str]] = field(default_factory=dict)  # module -> name -> number
    parameters: dict[str, set[str]] = field(default_factory=dict)  # definition -> used parameters

    def text(self, number: str, key: str) -> str:
        return self.entries[number].findtext(key, "")

    def replaced(self, constants: dict[str, str | None], spec: str) -> dict[str, set[str]]:
        """Return the definitions that the .cfg file gives to the constants."""
        names = self.modules[spec]
        return {
            names[name]: {names[other]} if other in names else set[str]()
            for name, other in constants.items()
            if name in names
        }

    def mentioned(self, start: Iterable[str], replaced: dict[str, set[str]]) -> set[str]:
        """Return all definitions that TLC could evaluate for these ones.

        Other than `used`, this also contains a part without an effect, such as an argument that
        the definition ignores. Do not look into the modules of TLC.
        """
        found, new = set[str](), set(start)
        while new:
            found |= new
            more = set[str]()
            for number in new:
                if number in replaced:
                    more |= replaced[number]
                elif self.origin(number) not in standard():
                    more |= numbers_in(self.entries[number])
            new = more - found
        return found

    def used(self, start: Iterable[str], replaced: dict[str, set[str]]) -> set[str]:
        """Return the definitions that these ones really use. Do not look into TLC."""
        everywhere: Scope = {}
        scopes: dict[tuple[int, int], Scope] = {}
        work, seen = [(number, everywhere) for number in start], set[tuple[str, int]]()
        while work:
            number, scope = work.pop()
            if (number, id(scope)) in seen:
                continue
            seen.add((number, id(scope)))
            if number in scope:
                work += self.references(*scope[number], scopes)
            elif number in replaced:
                work += [(other, everywhere) for other in replaced[number]]
            elif self.origin(number) not in standard():
                work += self.references(self.entries[number], scope, scopes)
        return {number for number, _ in seen}

    def references(
        self, element: ElementTree.Element, scope: Scope, scopes: dict[tuple[int, int], Scope]
    ) -> Iterator[tuple[str, Scope]]:
        """Return the numbers in a definition, each with the scope that gives its meaning.

        A part counts only where it is used: a local definition, an argument, and a formula that
        an instance gives to a name of its module. Another instance of the same module can give
        other formulas. `scopes` contains each scope one time.
        """
        parts = list(element)
        if element.tag in ("opDefs", "params"):
            return
        if element.tag.endswith("Ref"):
            yield element.findtext("UID", ""), scope
            return
        if element.tag in ("SubstInNode", "APSubstInNode"):
            pairs = element.iterfind("substs/Subst")
            inner = {name.findtext("UID", ""): (formula, scope) for name, formula in pairs}
            scope = scopes.setdefault((id(element), id(scope)), {**scope, **inner})
            parts = element.findall("body")
        elif (called := element.find("operator/UserDefinedOpKindRef")) is not None:
            needed = self.needed(called.findtext("UID", ""))
            operands = zip(element.iterfind("operands/*"), needed, strict=True)
            parts = [called, *(operand for operand, is_needed in operands if is_needed)]
        for part in parts:
            yield from self.references(part, scope, scopes)

    def needed(self, number: str) -> list[bool]:
        """Return for each parameter of a definition if the definition uses it."""
        found = self.entries[number].iterfind("params/leibnizparam/FormalParamNodeRef")
        names = [name.findtext("UID", "") for name in found]
        if not names:
            return []
        if number not in self.parameters:
            self.parameters[number] = set(names)  # for a definition that uses itself
            if self.origin(number) not in standard():
                self.parameters[number] &= self.used([number], {})
        return [name in self.parameters[number] for name in names]

    def origin(self, number: str) -> str:
        """Return the file that contains the definition, without `.tla`.

        The definition `T!Op` of an instance is a copy, but its body has the original place.
        """
        found = self.entries[number]
        while (body := found.find("body/*")) is not None:
            found = body
            if found.tag != "SubstInNode":  # it wraps the original body
                break
        return found.findtext("location/filename", "")


def read_specification(folder: Path, spec: str) -> Specification:
    command = [*java(folder), "tla2sany.xml.XMLExporter", "-o", f"{spec}.tla"]
    run = subprocess.run(command, cwd=folder, capture_output=True, text=True, timeout=TIMEOUT_S)
    try:
        exported = ElementTree.fromstring(run.stdout)
    except ElementTree.ParseError as error:
        raise ToolsError(f"SANY cannot export {spec}.tla: {error}") from error
    found = Specification({e.findtext("UID", ""): e[1] for e in exported.iterfind("context/entry")})
    for number, entry in found.entries.items():
        if entry.tag == "ModuleNode":
            # The entry of an INSTANCE also contains names of the other module, so do not look
            # into the parts of this entry.
            numbers = [part.findtext("UID", "") for part in entry if part.tag.endswith("Ref")]
            names = {found.text(number, "uniquename"): number for number in numbers}
            found.modules[found.text(number, "uniquename")] = names
    return found


def reason_against(found: Specification, system: System, settings: Settings) -> str | None:
    """Return the reason why a run without errors does not show that the system is correct."""
    spec, module = Path(system.spec).stem, module_of(system)
    names, sections = found.modules[spec], settings.sections
    for name, other in settings.constants.items():
        # TLC can also replace a definition. This could remove an invariant or some states.
        if name not in names or found.text(names[name], "kind") != CONSTANT:
            return f"the .cfg file replaces {name}, which is not a CONSTANT of {spec}"
        if other is None:
            continue
        if other not in names:
            return f"{spec} does not contain {other}, which the .cfg file uses"
        if found.text(names[other], "level") != FIXED:
            return f"the .cfg file uses {other} as a constant, but its value can change"
        # TLC also finds the operators of its own modules, although `spec` cannot use this name.
        same = {n for n, entry in found.entries.items() if entry.tag == "UserDefinedOpKind"}
        same = {n for n in same if found.text(n, "uniquename") == other} - {names[other]}
        if hidden := sorted({found.origin(number) for number in same} & standard()):
            return f"{other} is also an operator of {hidden[0]}, so TLC could use the wrong one"
    for keyword, expected, problem in [
        *((k, STATE, "says nothing about a state") for k in INVARIANTS),
        *((k, TEMPORAL, "is only about the first state or step") for k in PROPERTIES),
    ]:
        for name in sections.get(keyword, []):
            if name not in names or found.text(names[name], "level") != expected:
                return f"{keyword} {name} {problem}"
    active = [names[name] for keyword in NAMED for name in sections.get(keyword, [])]
    replaced = found.replaced(settings.constants, spec)
    # An assumption can also call an operator that changes the search.
    assumptions = [n for n, entry in found.entries.items() if entry.tag == "AssumeNode"]
    for number in sorted(found.mentioned([*active, *assumptions], replaced)):
        name = found.text(number, "uniquename").rpartition("!")[2]
        origin = found.origin(number)
        is_pure = origin == "TLC" and name in PURE_OPERATORS
        if origin in standard() - PURE_MODULES and not is_pure:
            return f"with {name} from {origin}, TLC perhaps does not check all states"
    generated, used = found.modules.get(module, {}), found.used(active, replaced)
    if unused := [name for name in system.operators if generated.get(name) not in used]:
        names_of_unused = ", ".join(sorted(unused))
        return f"the checked formulas do not use {names_of_unused} from EXTENDS {module}"
    return None


def numbers_in(element: ElementTree.Element) -> set[str]:
    """Return all numbers in a definition. A local definition counts only where it is used."""
    if element.tag in ("opDefs", "params", "instFrom", "instTo"):
        return set()
    own = {element.findtext("UID", "")} if element.tag.endswith("Ref") else set()
    return own.union(*(numbers_in(child) for child in element))


def is_translated(file: Path) -> bool:
    """Return True if a new translation of a PlusCal algorithm does not change the file.

    TLC compares a checksum, but not for each module and not for each change. The options must be
    in the file, for example `PlusCal options (-termination)`.
    """
    content = file.read_bytes()
    if file.suffix != ".tla" or not PLUSCAL.search(content):
        return True
    with tempfile.TemporaryDirectory(prefix="pyfv-") as directory:
        copy = Path(directory, file.name)
        copy.write_bytes(content)
        command = [*java(copy.parent), "pcal.trans", "-nocfg", file.name]
        run = subprocess.run(command, cwd=directory, capture_output=True, timeout=TIMEOUT_S)
        return run.returncode == 0 and lines_of(copy.read_bytes()) == lines_of(content)


def lines_of(text: bytes) -> list[bytes]:
    """Return the lines without the checksum. The space at the start of a line has a meaning."""
    lines = (line.expandtabs().rstrip() for line in CHECKSUM.sub(rb"\1", text).split(b"\n"))
    return list(filter(None, lines))


def check_system(project: Path, system: System, operators: Operators) -> Result:
    """Prove the goals of the operators, and explore every state of the specification."""
    spec = project / system.spec
    module = module_of(system)
    if not spec.with_suffix(".cfg").exists() or not spec.exists():
        return failed(f"{system.spec} or its .cfg file does not exist")
    files = spec_files(project, system)  # before py-fv reads one of them
    content = spec.with_suffix(".cfg").read_bytes().decode(errors="replace")
    try:
        settings = read_settings(content.replace("\r\n", "\n"))
    except SettingsError as reason:
        return failed(str(reason))
    if error := settings_error(settings, system.operators):
        return failed(error)
    if (spec.parent / f"{module}.tla").exists():
        return failed(f"{module}.tla must not exist: py-fv generates it")
    if operators.untranslatable:
        return Result(False, "NOT TRANSLATABLE", (operators.untranslatable,))
    for problem in operators.problems:
        if solve(problem, (), GOAL_TIMEOUT_MS).status is not Status.PROVED:
            return Result(False, "NOT TRANSLATABLE", (problem.name,))
    if shutil.which("java") is None:
        raise ToolsError("Java is not installed")
    special = {name.lower() for name in standard()}  # some file systems ignore the letter case
    for file in files:
        if file.suffix == ".tla" and file.stem.lower() in special:
            return failed(f"{file.name} has the name of a module of TLC")
        if not is_translated(file):
            expected = f"the translation from PlusCal of TLA+ {TOOLS_VERSION}"
            return failed(f"{file.name}: this is not {expected}")

    with tempfile.TemporaryDirectory(prefix="pyfv-") as directory:
        folder = Path(directory)
        for file in files:
            shutil.copy(file, folder)
        (folder / f"{module}.tla").write_text(operators.text)
        (folder / f"{spec.stem}.cfg").write_text("\n".join(settings.words))
        try:
            run = subprocess.run(
                tlc(spec.stem, folder),
                cwd=folder,
                capture_output=True,
                text=True,
                timeout=TIMEOUT_S,
            )
        except subprocess.TimeoutExpired:
            return Result(False, "OPEN", (f"TLC did not finish in {TIMEOUT_S} seconds",))
        result = read_output(run.returncode, run.stdout, checks_deadlock=settings.checks_deadlock)
        if result.ok:
            specification = read_specification(folder, spec.stem)
            try:
                mistake = reason_against(specification, system, settings)
            except RecursionError:
                mistake = "the specification contains an expression that is too long"
            if mistake:
                return failed(mistake)
    return result


def failed(reason: str) -> Result:
    return Result(False, "FAILED", (reason,))


@cache
def standard() -> frozenset[str]:
    """Return the names of the modules that belong to TLC."""
    with zipfile.ZipFile(tools()) as archive:
        paths = [Path(name) for name in archive.namelist()]
    return frozenset(p.stem for p in paths if p.parent.name in ("StandardModules", "module"))


def read_output(code: int, output: str, *, checks_deadlock: bool = True) -> Result:
    """Accept only a complete run without errors. Anything else is a failure."""
    states = re.findall(r"([\d,]+) distinct states found, 0 states left on queue", output)
    finished = "Model checking completed. No error has been found." in output
    if warnings := messages(output, WARNINGS):
        # For example, TLC does not look at all steps of the specification.
        return Result(False, "FAILED", ("TLC gives a warning:", *warnings))
    if code == 0 and finished and states:
        if states[-1] == "0":
            return failed("no state was found, so nothing was checked")
        note = "" if checks_deadlock else ", without a deadlock check"
        number = int(states[-1].replace(",", ""))
        summary = f"CHECKED (all {states[-1]} states{note})"
        return Result(True, summary, states=number, checks_deadlock=checks_deadlock)
    if mistakes := messages(output, MISTAKES):
        return Result(False, "FAILED", ("Error: TLC cannot read the specification:", *mistakes))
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


def messages(output: str, starts: tuple[str, ...]) -> list[str]:
    """Return the first lines of each message that starts with one of these words."""
    lines, found = [line for line in output.splitlines() if line.strip()], list[str]()
    for number, line in enumerate(lines):
        if line.startswith(starts):
            rest = takewhile(lambda text: not text.startswith(ENDS), lines[number : number + 6])
            found += (f"  {text}" for text in rest)
    return found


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


find_generated()  # the guard must know `Operators`
