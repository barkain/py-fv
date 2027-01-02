"""Check the generated TLA+ operators, and that TLC finds errors in the system."""

import dataclasses
import importlib
import os
import random
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from conftest import EXAMPLES, MakeModule
from jobs.domain import Event, Job
from models.job import step

from pyfv.config import System, read_systems
from pyfv.isolation import Untranslatable
from pyfv.tla import (
    Result,
    check_system,
    generate,
    is_translated,
    java,
    operators_of,
    read_output,
    spec_files,
    tlc,
)


def load(reference: str) -> Any:
    module, _, name = reference.partition(":")
    return getattr(importlib.import_module(module), name)


def check_model(folder: Path, system: System, load: Callable[[str], Any]) -> Result:
    return check_system(folder, system, operators_of(system, load))


def literal(value: Any) -> str:
    """Write a Python value as TLA+. This is separate from the code under test."""
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        fields = dataclasses.fields(value)
        return (
            "[" + ", ".join(f"{f.name} |-> {literal(getattr(value, f.name))}" for f in fields) + "]"
        )
    if isinstance(value, bool):
        return str(value).upper()
    if isinstance(value, str):
        special = {"\n": "\\n", "\t": "\\t", "\r": "\\r", "\f": "\\f"}
        text = value.replace("\\", "\\\\").replace('"', '\\"')
        return '"' + text.translate(str.maketrans(special)) + '"'
    return f"({value})"


def assumptions(folder: Path, name: str, function: Callable[..., Any], cases: list[Any]) -> str:
    """Ask TLC if the operator gives the same results as the Python function."""
    lines = [
        f"ASSUME {name}({', '.join(map(literal, case))}) = {literal(function(*case))}"
        for case in cases
    ]
    (folder / "Generated.tla").write_text(generate("Generated", {name: function}).text)
    (folder / "Test.tla").write_text(
        "---- MODULE Test ----\nEXTENDS Integers, Generated\n" + "\n".join(lines) + "\n====\n"
    )
    (folder / "Test.cfg").write_text("")
    command = tlc("Test", folder)
    return subprocess.run(command, cwd=folder, capture_output=True, text=True, check=False).stdout


def random_jobs(count: int) -> list[tuple[Job, Event]]:
    source = random.Random(1)
    found: list[tuple[Job, Event]] = []
    while len(found) < count:
        event = Event(
            source.choice(["claim", "complete", "fail"]), source.randrange(3), source.randrange(4)
        )
        state: Any = source.choice(["queued", "running", "done", "failed"])
        try:
            job = Job(state, source.randrange(3), source.randrange(4), source.randrange(4))
        except AssertionError:
            continue
        found.append((job, event))
    return found


ARITHMETIC = """
def f(a: int, b: int, c: bool) -> int:
    x = -a // 7 + b % 5 - (a * b) % 9
    if a < b <= 10 or not c and a != 3:
        x += min(a, b)
    elif c == (a > 2):
        pass
    else:
        return max(a, -b) if c else 1
    return x
"""


def test_operator_matches_python(tmp_path: Path) -> None:
    output = assumptions(tmp_path, "Step", step, random_jobs(400))
    assert "No error has been found" in output, output[-2000:]


def test_arithmetic_matches_python(tmp_path: Path, make_module: MakeModule) -> None:
    numbers = range(-13, 14, 3)
    cases = [(a, b, c) for a in numbers for b in numbers for c in (False, True)]
    output = assumptions(tmp_path, "F", make_module(ARITHMETIC).f, cases)
    assert "No error has been found" in output, output[-2000:]


SHARED = """
from dataclasses import dataclass

@dataclass(frozen=True)
class Pair:
    low: int
    high: int

    def __post_init__(self) -> None:
        assert self.low <= self.high

def f(pair: Pair, k: int) -> Pair:
    y = pair.low
    z = 0
IFS
    return Pair(min(y, z), max(y, z))
"""


STEP = """    if y > z + {0} or k == {0}:
        old = y
        y = z
        z = old - {0}
    elif k > {0}:
        y += 1"""


def shared(count: int) -> str:
    """Each `if` uses the earlier values of `y` and `z` several times."""
    return SHARED.replace("IFS", "\n".join(map(STEP.format, range(count))))


def test_shared_parts_match_python(tmp_path: Path, make_module: MakeModule) -> None:
    """The text of TLA+ has no variables for them. So each one gets a name."""
    program = make_module(shared(12))
    numbers = range(-7, 15, 3)
    cases = [(program.Pair(a, b), k) for a in numbers for b in numbers if a <= b for k in numbers]
    output = assumptions(tmp_path, "F", program.f, cases)
    assert "No error has been found" in output, output[-2000:]


def test_the_text_grows_slowly(make_module: MakeModule) -> None:
    """Without names for the shared parts, each `if` makes this text four times longer."""
    small, large = (len(generate("M", {"F": make_module(shared(n)).f}).text) for n in (1, 4))
    assert large < 4 * small


@pytest.mark.parametrize("operator", ["Add", "WF"])
@pytest.mark.parametrize("name", ["k", "part_x", "part_Add1", "part_part_WF1"])
def test_a_shared_part_has_its_own_name(
    tmp_path: Path, make_module: MakeModule, name: str, operator: str
) -> None:
    """TLA+ does not accept two meanings for a name, and a name cannot start with `WF_`."""
    body = "    y = x + 1\n    z = y * y\n    return z * z\n"
    add = make_module(f"def add(x: int, {name}: int) -> int:\n{body}").add
    output = assumptions(tmp_path, operator, add, [(2, 0), (-5, 1)])
    assert "No error has been found" in output, output[-2000:]


TEXTS = ["", "a b", "a\\nb", "a\nb", "a\\b", "\\", 'q"q', "\t\r\f", "(* c *)", '" \\/ TRUE \\/ "']
TEXTS.append("".join(c for c in map(chr, range(32, 127)) if c != "`"))


def test_texts_match_python(tmp_path: Path, make_module: MakeModule) -> None:
    lines = [f"    if s == {text!r}:\n        return {i}\n" for i, text in enumerate(TEXTS)]
    source = f"from typing import Literal\n\ndef f(s: Literal[{str(TEXTS)[1:-1]}]) -> int:\n"
    f = make_module(source + "".join(lines) + "    return -1\n").f
    assert [f(text) for text in TEXTS] == list(range(len(TEXTS)))
    output = assumptions(tmp_path, "F", f, [(text,) for text in TEXTS])
    assert "No error has been found" in output, output[-2000:]


@pytest.mark.parametrize(
    "source",
    [
        "def f(s: Literal['a\\x00b']) -> int:\n    return 1 if s == 'a\\x00b' else 0",
        "def f(s: Literal['`']) -> int:\n    return 1 if s == '`' else 0",
        "def f(s: Literal['caf\\xe9']) -> int:\n    return 1 if s == 'caf\\xe9' else 0",
        "def f(\xe9: int) -> int:\n    return \xe9",
    ],
)
def test_unclear_characters_are_rejected(make_module: MakeModule, source: str) -> None:
    f = make_module("from typing import Literal\n\n" + source).f
    with pytest.raises(Untranslatable):
        generate("M", {"F": f})


def test_a_different_result_is_noticed(tmp_path: Path) -> None:
    def wrong(job: Job, event: Event) -> Job:
        return dataclasses.replace(step(job, event), attempts=0)

    (job, event), *_ = [c for c in random_jobs(50) if step(*c).attempts]
    text = f"ASSUME Step({literal(job)}, {literal(event)}) = {literal(wrong(job, event))}"
    assumptions(tmp_path, "Step", step, [])
    module = tmp_path / "Test.tla"
    module.write_text(module.read_text().replace("\n====", f"{text}\n===="))
    command = tlc("Test", tmp_path)
    run = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True, check=False)
    assert run.returncode != 0
    assert "is false" in run.stdout


def run_example(tmp_path: Path, make_module: MakeModule, file: str, old: str, new: str) -> Result:
    """Check the job queue after one edit in the model or in the specification."""
    shutil.copytree(EXAMPLES / "specs", tmp_path / "specs")
    path, source = tmp_path / file, (EXAMPLES / file).read_text()
    assert source.count(old) == 1 or not old
    changed = source.replace(old, new) if old else source
    model = make_module(changed) if file.endswith(".py") else importlib.import_module("models.job")
    if not file.endswith(".py"):
        path.write_text(changed)
    operators = {"models.job:step": model.step, "jobs.domain:Job": Job}
    return check_model(tmp_path, read_systems(EXAMPLES)["job_queue"], operators.__getitem__)


CFG, SPEC, MODEL = "specs/JobQueue.cfg", "specs/JobQueue.tla", "models/job.py"


def test_job_queue_is_correct(tmp_path: Path, make_module: MakeModule) -> None:
    result = run_example(tmp_path, make_module, CFG, "", "")
    assert result.ok, result
    assert result.summary == "CHECKED (all 4324 states)"


@pytest.mark.parametrize(
    ("file", "old", "new", "message"),
    [
        pytest.param(CFG, "UseLock = TRUE", "UseLock = FALSE", "OneOwner", id="no database lock"),
        pytest.param(
            MODEL, 'return Job("failed", job.token, 0, 3)', "return job", "Temporal", id="stuck job"
        ),
        pytest.param(
            MODEL, " and event.token == job.token\n", "\n", "OwnerCompletes", id="old worker"
        ),
        pytest.param(SPEC, "/\\ row' = new", "/\\ row' = 1", "Error", id="wrong specification"),
        pytest.param(SPEC, "Init ==", "Init = =", "", id="syntax error"),
    ],
)
def test_error_is_found(
    tmp_path: Path, make_module: MakeModule, file: str, old: str, new: str, message: str
) -> None:
    result = run_example(tmp_path, make_module, file, old, new)
    assert not result.ok
    assert message in "\n".join(result.details)


ROW = """
from dataclasses import dataclass

@dataclass(frozen=True)
class Row:
    n: int

    def __post_init__(self) -> None:
        assert self.n >= 1
"""

ROWS = """---- MODULE Rows ----
EXTENDS Integers, RowsPython
CONSTANT Text
VARIABLE row
Init == row \\in {r \\in [n: 0..3] : Valid(r)}
Next == UNCHANGED row
NotTwo == row.n # 2
Known == row.n < 9
Any(value) == TRUE
====
"""

START = 'INIT Init\nNEXT Next\nCONSTANT Text = "a"\n'


def check_rows(folder: Path, make_module: MakeModule, settings: str, rows: str = ROWS) -> Result:
    (folder / "Rows.tla").write_text(rows)
    (folder / "Rows.cfg").write_bytes(settings.encode())
    row = make_module(ROW).Row
    return check_model(folder, System("Rows.tla", {"Valid": "target"}), lambda _: row)


@pytest.mark.parametrize(
    ("settings", "reason"),
    [
        (START + "\\* INVARIANT NotTwo\n", "no INVARIANT"),
        (START + "(* INVARIANT NotTwo *)\n", "does not read"),
        (START + "(* (* a *) INVARIANT NotTwo *)\n", "does not read"),
        (START + "\\* a\x0cINVARIANT NotTwo\n", "special character"),
        (START + "\\* a\rINVARIANT NotTwo\n", "special character"),
        ("INVARIANT\n" + START, "no INVARIANT"),
        ("PROPERTIES INVARIANTS\n" + START, "no INVARIANT"),
        (START.replace('"a"', '"INVARIANT NotTwo"'), "no INVARIANT"),
        (START.replace('"a"', '"a\\" INVARIANT NotTwo"'), "a text with"),
        (START.replace('"a"', '"INVARIANT NotTwo \\\\*"'), "a text with"),
        (START.replace('"a"', '"\\\\"') + "\\* INVARIANT NotTwo\n", "a text with"),
        (START.replace('"a"', '"a') + "INVARIANT NotTwo\n", "py-fv reads only"),
        (START.replace('"a"', '"a\\\\*" Valid <- Any') + "INVARIANT Known\n", "a text with"),
        (START + "INVARIANT Known\nCONSTANT NotTwo <-[Rows] Any\n", "py-fv reads only"),
        (START + "INVARIANT Known\nCONSTANT Valid <- Any\n", "replaces Valid"),
        (START + "INVARIANT Known\nCONSTANT Valid(1) = TRUE\n", "py-fv reads only"),
        (START + "INVARIANT Known\nCONSTANT Any = {1, {2}\n", "py-fv reads only"),
        (START + "INVARIANT Known\nCONSTANT Any = 1 Any = 2\n", "two times"),
        (START + "INVARIANT Known\nTYPE Any\n", "does not read"),
        (START + "INVARIANT Known\nCONSTANTS Valid<-Any\n", "replaces Valid"),
    ],
)
def test_a_run_that_checks_nothing_fails(
    tmp_path: Path, make_module: MakeModule, settings: str, reason: str
) -> None:
    result = check_rows(tmp_path, make_module, settings)
    assert not result.ok
    assert reason in "\n".join(result.details)


def test_a_specification_must_use_the_python_model(tmp_path: Path, make_module: MakeModule) -> None:
    alone = ROWS.replace(", RowsPython", "").replace("Valid(r)", "r.n = 1")
    result = check_rows(tmp_path, make_module, START + "INVARIANT Known\n", alone)
    assert not result.ok
    assert result.details == ("the checked formulas do not use Valid from EXTENDS RowsPython",)


@pytest.mark.parametrize(
    ("changes", "settings", "is_used"),
    [
        ({"Known == row.n < 9": "Known == LET ok == Valid(row) IN ok"}, "", True),
        ({"Known == row.n < 9": "Known == LET ok == Valid(row) IN row.n < 9"}, "", False),
        ({"Any(": "ASSUME Valid([n |-> 1])\nAny("}, "", False),
        ({"Any(": "Unused == Valid(row)\nAny("}, "", False),
        ({"Init ==": "Unused == LET Known == Valid(row) IN Known\nInit =="}, "", False),
        ({"Any(": "Always == [](Valid(row))\nAny("}, "PROPERTY Always\n", True),
        ({"Any(": "IsValid(r) == Valid(r)\nStart == {r \\in {row} : IsValid(r)}\nAny("}, "", False),
        ({"Known ==": "IsValid(r) == Valid(r)\nKnown == IsValid(row) /\\"}, "", True),
        (
            {"Known ==": "IsValid(r) == Valid(r)\nKnown == IsValid(row) /\\"},
            "CONSTANT IsValid <- Any\n",
            False,
        ),
        (
            {"CONSTANT Text": "CONSTANTS Text, Rule(_)", "Known ==": "Known == Rule(row) /\\"},
            "CONSTANT Rule <- Valid\n",
            True,
        ),
        (
            {"CONSTANT Text": "CONSTANTS Text, Rule(_)", "Known ==": "Known == Rule(row) /\\"},
            "CONSTANT Rule <- Any\n",
            False,
        ),
    ],
)
def test_the_checked_formulas_must_use_the_python_model(
    tmp_path: Path,
    make_module: MakeModule,
    changes: dict[str, str],
    settings: str,
    is_used: bool,
) -> None:
    rows = ROWS.replace("[n: 0..3] : Valid(r)", "[n: 1..3] : TRUE")
    for old, new in changes.items():
        assert rows.count(old) == 1
        rows = rows.replace(old, new)
    result = check_rows(tmp_path, make_module, START + "INVARIANT Known\n" + settings, rows)
    assert result.ok == is_used, result
    if not is_used:
        expected = "replaces IsValid" if "IsValid <-" in settings else "do not use Valid"
        assert expected in result.details[0]


def test_comments_in_the_settings(tmp_path: Path, make_module: MakeModule) -> None:
    settings = START + "INVARIANT \\* first\r\n  Known \\* second\r\n"
    result = check_rows(tmp_path, make_module, settings)
    assert result == Result(True, "CHECKED (all 3 states)", states=3, checks_deadlock=True)


COUNTER = r"""---- MODULE Counter ----
EXTENDS Integers, TLC, CounterPython
CONSTANT Max
VARIABLE x
Init == x = 0
Next == (x < 5 /\ x' = Step(x)) \/ (x = 5 /\ x' = 0)
Spec == Init /\ [][Next]_x
Ok == x < 4  \* a run reaches 5, so this is wrong
Always == TRUE
AlwaysOk == []Ok
Small == x < 3
SmallStep == x' < 3
Rest == x % 2
Few == 0..2
SomeNumber == x \in Nat /\ x < 6 /\ Step(x) > 0
Stay == x < 0 /\ x' = x
Early == TLCGet("level") < 3 /\ x' = Step(x)
Lucky == x' = RandomElement({Step(0), Step(0)})
Tools == INSTANCE TLC
Renamed == LET Level == Tools!TLCGet("level") IN Level < 3 /\ x' = Step(x)
Depth == RandomElement({3})
Limited == x < Max /\ x' = Step(x)
Sets == INSTANCE Randomization
Sample == x' \in Sets!RandomSubset(1, {Step(0)})
Final == (IF x = 2 THEN TLCSet("exit", TRUE) ELSE TRUE) /\ x < 5 /\ x' = Step(x)
====
"""
SPEC = "SPECIFICATION Spec\nCONSTANT Max = 1\n"
WRONG_RUNS = {
    "a constraint": (f"{SPEC}INVARIANT Ok\nCONSTRAINT Small", "with CONSTRAINT, TLC does not"),
    "constraints": (f"{SPEC}INVARIANT Ok\nCONSTRAINTS Small", "with CONSTRAINTS, TLC does not"),
    "a constraint for steps": (
        f"{SPEC}INVARIANT Ok\nACTION_CONSTRAINT SmallStep",
        "with ACTION_CONSTRAINT, TLC does not",
    ),
    "a view": (f"{SPEC}INVARIANT Ok\nVIEW Rest", "with VIEW, TLC does not"),
    "a symmetry": (f"{SPEC}INVARIANT Ok\nSYMMETRY Few", "with SYMMETRY, TLC does not"),
    "another invariant": (f"{SPEC}INVARIANT Ok\nCONSTANT Ok <- Always", "replaces Ok"),
    "a value for an invariant": (f"{SPEC}INVARIANT Ok\nCONSTANT Ok = TRUE", "replaces Ok"),
    "another formula in a property": (
        f"{SPEC}PROPERTY AlwaysOk\nCONSTANT Ok <- Always",
        "replaces Ok",
    ),
    "fewer numbers": (
        "INIT SomeNumber\nNEXT Stay\nCONSTANT Max = 1\nINVARIANT Ok\nCONSTANT Nat <- Few\n"
        "CHECK_DEADLOCK FALSE",
        "replaces Nat",
    ),
    "a property without []": (f"{SPEC}PROPERTY Ok", "PROPERTY Ok is only about the first state"),
    "an invariant without a state": (f"{SPEC}INVARIANT Always", "Always says nothing about a"),
    "the depth of the search": (
        "INIT Init\nNEXT Early\nCONSTANT Max = 1\nINVARIANT Ok\nCHECK_DEADLOCK FALSE",
        "with TLCGet from TLC, TLC perhaps does not check all states",
    ),
    "a random step": (
        "INIT Init\nNEXT Lucky\nCONSTANT Max = 1\nINVARIANT Ok",
        "with RandomElement from TLC, TLC perhaps does not",
    ),
    "a renamed operator": (
        "INIT Init\nNEXT Renamed\nCONSTANT Max = 1\nINVARIANT Ok\nCHECK_DEADLOCK FALSE",
        "with TLCGet from TLC",
    ),
    "an operator behind a constant": (
        "INIT Init\nNEXT Limited\nCONSTANT Max <- Depth\nINVARIANT Ok\nCHECK_DEADLOCK FALSE",
        "with RandomElement from TLC",
    ),
    "a random set": (
        "INIT Init\nNEXT Sample\nCONSTANT Max = 1\nINVARIANT Ok",
        "with RandomSubset from Randomization",
    ),
    "two systems": (f"{SPEC}SPECIFICATION Early\nINVARIANT Ok", "exactly one name"),
}


def check_counter(folder: Path, make_module: MakeModule, settings: str) -> Result:
    (folder / "Counter.tla").write_text(COUNTER)
    (folder / "Counter.cfg").write_text(settings)
    step = make_module("def step(n: int) -> int:\n    return n + 1\n").step
    return check_model(folder, System("Counter.tla", {"Step": "target"}), lambda _: step)


def test_an_instance_does_not_use_everything(tmp_path: Path, make_module: MakeModule) -> None:
    """The export of an instance refers to the complete modules."""
    limit = "---- MODULE Limit ----\nEXTENDS Integers\nCONSTANT N\nSmall(n) == n < N\n===="
    (tmp_path / "Limit.tla").write_text(limit)
    rows = ROWS.replace(": Valid(r)", ": TRUE").replace(
        "NotTwo ==", "L(k) == INSTANCE Limit WITH N <- k\nNotTwo =="
    )
    unused = rows.replace("row.n < 9", "L(9)!Small(row.n)")
    result = check_rows(tmp_path, make_module, START + "INVARIANT Known\n", unused)
    assert result.details == ("the checked formulas do not use Valid from EXTENDS RowsPython",)
    used = rows.replace("row.n < 9", "L(IF Valid(row) THEN 9 ELSE 9)!Small(row.n)")
    result = check_rows(tmp_path, make_module, START + "INVARIANT Known\n", used)
    assert result.ok, result


def test_the_counter_is_wrong(tmp_path: Path, make_module: MakeModule) -> None:
    for name in ("INVARIANT Ok", "PROPERTY AlwaysOk"):
        result = check_counter(tmp_path, make_module, f"{SPEC}{name}")
        assert result.details[0].startswith("Error: "), result


@pytest.mark.parametrize(("settings", "reason"), WRONG_RUNS.values(), ids=WRONG_RUNS)
def test_the_settings_do_not_hide_an_error(
    tmp_path: Path, make_module: MakeModule, settings: str, reason: str
) -> None:
    """TLC finds no error in these runs, because it does not check the complete system."""
    result = check_counter(tmp_path, make_module, settings)
    assert not result.ok, result
    assert reason in result.details[0], result


def test_other_operators_of_tlc_are_allowed(tmp_path: Path, make_module: MakeModule) -> None:
    rows = ROWS.replace("EXTENDS ", "EXTENDS TLC, FiniteSets, Sequences, Bags, ")
    rows = rows.replace("Any(value) == TRUE\n", "")
    more = """Known ==
        /\\ Assert(row.n < 9, "wrong") /\\ PrintT(ToString(row))
        /\\ Cardinality(Permutations({1, 2})) = 2 /\\ (1 :> 2 @@ 3 :> 4)[3] = 4
        /\\ SortSeq(<<2, 1>>, LAMBDA a, b : a < b) = <<1, 2>> /\\ BagIn(1, SetToBag({1})) /\\"""
    rows = rows.replace("Known ==", more)
    result = check_rows(tmp_path, make_module, START + "INVARIANT Known\n", rows)
    assert result == Result(True, "CHECKED (all 3 states)", states=3, checks_deadlock=True)


INNER = """---- MODULE Inner ----
EXTENDS Integers
VARIABLES a, b, c
Start == a = 0 /\\ b = 0 /\\ c = [n |-> 1]
Go == a < 5 /\\ a' = a + 1 /\\ UNCHANGED <<b, c>>
All == Start /\\ [][Go]_<<a, b, c>>
Forgotten == Start /\\ [][Go]_a
====
"""
OUTER = """---- MODULE Rows ----
EXTENDS Integers, RowsPython
CONSTANT Text
VARIABLES row, x, y
vars == <<row, x, y>>
I == INSTANCE Inner WITH a <- x, b <- y, c <- row
Init == row = [n |-> 1] /\\ x = 0 /\\ y = 0
Next == x < 5 /\\ x' = x + 1 /\\ UNCHANGED <<y, row>>
Known == Valid(row) /\\ y = 0
Spec == {spec}
====
"""


@pytest.mark.parametrize(
    ("spec", "free"),
    [
        ("Init /\\ [][Next]_vars /\\ WF_vars(Next)", ""),
        ("Init /\\ [][Next]_<<x, row, y>>", ""),
        ("I!All", ""),
        ("Init /\\ [][Next]_x", "row"),
        ("Init /\\ [][Next]_(<<x, row.n, y>>)", "row"),
        ("Init /\\ [][Next]_(<<x - y, row>>)", "x"),
        ("Init /\\ [][Next]_<<row, x>>", "y"),
        ("I!Forgotten", "row"),
    ],
)
def test_a_step_can_change_only_the_variables_of_the_system(
    tmp_path: Path, make_module: MakeModule, spec: str, free: str
) -> None:
    """The formula permits a step that changes only `y`. TLC does not look at this step."""
    (tmp_path / "Inner.tla").write_text(INNER)
    rows = OUTER.format(spec=spec)
    settings = 'SPECIFICATION Spec\nCONSTANT Text = "a"\nINVARIANT Known\nCHECK_DEADLOCK FALSE\n'
    result = check_rows(tmp_path, make_module, settings, rows)
    assert result.ok == (free == ""), result
    if free:
        assert result.details[0] == "TLC gives a warning:", result
        assert result.details[2].endswith(f"seem to contain the state variable {free}"), result


HELPER = """---- MODULE Helper ----
LOCAL INSTANCE TLC
LOCAL INSTANCE FiniteSets
Show(value) == <<ToString(value), Cardinality({value})>>
====
"""


@pytest.mark.parametrize(
    ("definitions", "value", "reason"),
    [
        ("", "TLCGet", "Rows does not contain TLCGet, which the .cfg file uses"),
        ("T == INSTANCE TLC", "TLCGet", "Rows does not contain TLCGet, which the .cfg file uses"),
        ("TLCGet(n) == 0", "TLCGet", "TLCGet is also an operator of TLC"),
        ("Cardinality(n) == 5", "Cardinality", "Cardinality is also an operator of FiniteSets"),
        ("Now(n) == row.n + n", "Now", "the .cfg file uses Now as a constant, but its value can"),
        ("Later(n) == row'.n + n", "Later", "the .cfg file uses Later as a constant, but its"),
        ("More(n) == n + 1", "More", ""),
    ],
)
def test_the_value_of_a_constant_operator(
    tmp_path: Path, make_module: MakeModule, definitions: str, value: str, reason: str
) -> None:
    """TLC looks for the name in the specification, and also in all of its own modules."""
    (tmp_path / "Helper.tla").write_text(HELPER)
    rows = ROWS.replace("EXTENDS Integers", "EXTENDS Integers, Helper")
    rows = rows.replace("CONSTANT Text", "CONSTANTS Text, Get(_)")
    rows = rows.replace("NotTwo ==", f"{definitions}\nNotTwo ==")
    rows = rows.replace("row.n < 9", "(row.n < 9 \\/ Get(row.n) < 9)")
    settings = f"{START}CONSTANT Get <- {value}\nINVARIANT Known\n"
    result = check_rows(tmp_path, make_module, settings, rows)
    assert result.ok == (not reason), result
    assert not reason or result.details[0].startswith(reason), result


def test_a_generated_operator_behind_a_constant(tmp_path: Path, make_module: MakeModule) -> None:
    """TLC would use its own `ToString`, and not the one from Python."""
    (tmp_path / "Helper.tla").write_text(HELPER)
    rows = COUNTER.replace("Integers, TLC, Counter", "Integers, Helper, Counter")
    rows = rows[: rows.index("Always ==")] + "====\n"
    rows = rows.replace("Step(x)", "x + 1").replace("CONSTANT Max", "CONSTANTS Max, Label(_)")
    rows = rows.replace("Ok == x < 4", 'Ok == Label(x) # "bad"')
    (tmp_path / "Counter.tla").write_text(rows)
    (tmp_path / "Counter.cfg").write_text(f"{SPEC}CONSTANT Label <- ToString\nINVARIANT Ok\n")
    text = "from typing import Literal\n\ndef label(n: int) -> Literal['ok', 'bad']:\n"
    label = make_module(f"{text}    return 'bad' if n == 4 else 'ok'\n").label
    system = System("Counter.tla", {"ToString": "target"})
    result = check_model(tmp_path, system, lambda _: label)
    assert result.details[0].startswith("ToString is also an operator of TLC"), result


def test_an_unused_part_of_an_instance_does_not_count(
    tmp_path: Path, make_module: MakeModule
) -> None:
    limit = "---- MODULE Limit ----\nEXTENDS Integers\nCONSTANT N\n{}====\n"
    (tmp_path / "Limit.tla").write_text(limit.format("Small(n) == n < N\nFree(n) == n < 9\n"))
    instance = "L == INSTANCE Limit WITH N <- IF Valid(row) THEN 9 ELSE 9\n"
    rows = ROWS.replace(": Valid(r)", ": TRUE").replace("NotTwo ==", f"{instance}NotTwo ==")
    free, small = (rows.replace("row.n < 9", f"L!{name}(row.n)") for name in ("Free", "Small"))
    result = check_rows(tmp_path, make_module, START + "INVARIANT Known\n", free)
    assert result.details == ("the checked formulas do not use Valid from EXTENDS RowsPython",)
    result = check_rows(tmp_path, make_module, START + "INVARIANT Known\n", small)
    assert result.ok, result


TWO = """
A == INSTANCE Limit WITH N <- 9
B == INSTANCE Limit WITH N <- IF Valid(row) THEN 9 ELSE 9
C == INSTANCE Outer WITH M <- IF Valid(row) THEN 9 ELSE 9
NotTwo =="""


@pytest.mark.parametrize(
    ("formula", "is_used"),
    [
        ("A!Small(row.n) /\\ B!Free(row.n)", False),
        ("B!Free(row.n) /\\ A!Small(row.n)", False),
        ("A!Small(row.n) /\\ B!Small(row.n)", True),
        ("A!Both(row.n) /\\ B!Free(row.n)", False),
        ("A!Free(row.n) /\\ B!Both(row.n)", True),
        ("C!Fixed!Small(row.n) /\\ C!Own!Free(row.n)", False),
        ("C!Fixed!Small(row.n) /\\ C!Own!Small(row.n)", True),
        ("C!Sum(row.n)", True),
        ("LET D == INSTANCE Limit WITH N <- 9 IN D!Small(row.n) /\\ B!Free(row.n)", False),
    ],
)
def test_each_instance_has_its_own_formulas(
    tmp_path: Path, make_module: MakeModule, formula: str, is_used: bool
) -> None:
    """One instance needs `N`, and only the other one calls the operator from Python for it."""
    head = "---- MODULE {} ----\nEXTENDS Integers\nCONSTANT {}\n{}\n====\n"
    limit = "Small(n) == n < N\nFree(n) == n < 9\nBoth(n) == Free(n) /\\ Small(n)"
    (tmp_path / "Limit.tla").write_text(head.format("Limit", "N", limit))
    outer = "Fixed == INSTANCE Limit WITH N <- 9\nOwn == INSTANCE Limit WITH N <- M\n"
    outer += "Sum(n) == Own!Both(n)"
    (tmp_path / "Outer.tla").write_text(head.format("Outer", "M", outer))
    rows = ROWS.replace(": Valid(r)", ": TRUE").replace("\nNotTwo ==", TWO)
    rows = rows.replace("row.n < 9", formula)
    result = check_rows(tmp_path, make_module, START + "INVARIANT Known\n", rows)
    assert result.ok == is_used, result
    unused = ("the checked formulas do not use Valid from EXTENDS RowsPython",)
    assert is_used or result.details == unused


def test_a_warning_of_tlc_is_an_error(tmp_path: Path, make_module: MakeModule) -> None:
    rows = ROWS.replace("row.n < 9", "[row EXCEPT !.m = 1].n < 9")  # the field is `n`
    result = check_rows(tmp_path, make_module, START + "INVARIANT Known\n", rows)
    assert result.details[0] == "TLC gives a warning:"
    assert "The EXCEPT was applied to non-existing fields" in result.details[1]


PLUS_CAL = """
(*
{} rows {{
  variable x = 0;
  {{ A: while (x < {}) {{ x := x + 1 }} }}
}}
*)
"""


@pytest.mark.parametrize(
    ("before", "after", "is_current"),
    [
        (("--algorithm", 2), ("--algorithm", 2), True),
        (("--algorithm", 2), ("--algorithm", 5), False),
        (("--fair algorithm", 2), ("--algorithm", 2), False),  # TLC gives no warning
        (None, ("--algorithm", 2), False),
    ],
)
def test_an_old_translation_of_plus_cal(
    tmp_path: Path, before: Any, after: Any, is_current: bool
) -> None:
    """TLC reads only the translation, but a person reads the algorithm."""
    file, text = tmp_path / "Worker.tla", PLUS_CAL.format(*before or after)
    file.write_text(f"---- MODULE Worker ----\nEXTENDS Integers\n{text}====\n")
    if before:
        command = [*java(tmp_path), "pcal.trans", "-nocfg", file.name]
        subprocess.run(command, cwd=tmp_path, check=True, capture_output=True)
        assert "BEGIN TRANSLATION" in file.read_text()
        file.write_text(file.read_text().replace(text, PLUS_CAL.format(*after)))
    assert is_translated(file) == is_current
    if before and is_current:  # the space at the start of a line has a meaning in TLA+
        file.write_text(file.read_text().replace("\n     /\\", "\n      /\\", 1))
        assert not is_translated(file)


def test_a_system_with_an_old_translation(tmp_path: Path, make_module: MakeModule) -> None:
    text = f"---- MODULE Worker ----\n{PLUS_CAL.format('--algorithm', 2)}====\n"
    (tmp_path / "Worker.tla").write_text(text)
    result = check_rows(tmp_path, make_module, START + "INVARIANT Known\n")
    reason = "Worker.tla: this is not the translation from PlusCal of TLA+ 1.7.4"
    assert result.details == (reason,)


@pytest.mark.parametrize(
    ("definition", "formula", "is_used"),
    [
        ("Ignore(a, b) == a", "Ignore(row.n < 9, Valid(row))", False),
        ("Ignore(a, b) == a", "Ignore(Valid(row) \\in BOOLEAN, row.n < 9)", True),
        ("Ignore(a, b) == a\nBoth(a, b) == Ignore(b, a)", "Both(Valid(row), row.n < 9)", False),
        (
            "Ignore(a, b) == a\nBoth(a, b) == Ignore(b, a)",
            "Both(row.n < 9, Valid(row) \\in BOOLEAN)",
            True,
        ),
        ("Ignore(F(_), r) == r.n < 9", "Ignore(Valid, row)", False),
        ("Call(F(_), r) == F(r)", "Call(Valid, row) \\in BOOLEAN", True),
        ("Call(F(_), r) == F(r)", "Call(LAMBDA r: Valid(r), row) \\in BOOLEAN", True),
        ("L(k) == INSTANCE Limit WITH N <- k", "L(IF Valid(row) THEN 9 ELSE 9)!Free(row.n)", False),
        ("L(k) == INSTANCE Limit WITH N <- k", "L(IF Valid(row) THEN 9 ELSE 9)!Small(row.n)", True),
        ("Same(a) == a \\in BOOLEAN", "[r \\in {row} |-> Same(Valid(r))][row]", True),
        (
            "RECURSIVE Loop(_, _)\nLoop(k, a) == IF k = 0 THEN a ELSE Loop(k - 1, a)",
            "Loop(2, Valid(row)) \\in BOOLEAN",
            True,
        ),
    ],
)
def test_an_argument_counts_only_if_it_has_an_effect(
    tmp_path: Path, make_module: MakeModule, definition: str, formula: str, is_used: bool
) -> None:
    limit = "---- MODULE Limit ----\nEXTENDS Integers\nCONSTANT N\n{}====\n"
    (tmp_path / "Limit.tla").write_text(limit.format("Small(n) == n < N\nFree(n) == n < 9\n"))
    rows = ROWS.replace(": Valid(r)", ": TRUE").replace("NotTwo ==", f"{definition}\nNotTwo ==")
    rows = rows.replace("Known == row.n < 9", f"Known == {formula}")
    result = check_rows(tmp_path, make_module, START + "INVARIANT Known\n", rows)
    assert result.ok == is_used, result
    unused = ("the checked formulas do not use Valid from EXTENDS RowsPython",)
    assert is_used or result.details == unused


def test_an_operator_of_tlc_in_an_ignored_argument(tmp_path: Path, make_module: MakeModule) -> None:
    """TLC could evaluate the argument, also if it has no effect on the value."""
    rows = ROWS.replace("EXTENDS Integers", "EXTENDS Integers, TLC")
    rows = rows.replace("Any(value) == TRUE\n", "")  # TLC has this name too
    rows = rows.replace("NotTwo ==", "Ignore(a, b) == a\nNotTwo ==")
    rows = rows.replace("row.n < 9", 'Ignore(row.n < 9, TLCSet("exit", TRUE))')
    result = check_rows(tmp_path, make_module, START + "INVARIANT Known\n", rows)
    assert result.details == ("with TLCSet from TLC, TLC perhaps does not check all states",)


def test_the_message_of_the_parser(tmp_path: Path, make_module: MakeModule) -> None:
    for old, new, message in [
        ("row.n < 9", "Missing(row)", "Unknown operator: `Missing'."),
        ("row.n < 9", "row.n <", 'Encountered "Beginning of definition"'),
    ]:
        rows = ROWS.replace(old, new)
        result = check_rows(tmp_path, make_module, START + "INVARIANT Known\n", rows)
        assert result.details[0] == "Error: TLC cannot read the specification:"
        assert message in "\n".join(result.details), result


def test_the_search_must_be_complete(tmp_path: Path, make_module: MakeModule) -> None:
    settings = "INIT Init\nNEXT Final\nCONSTANT Max = 1\nINVARIANT Ok\nCHECK_DEADLOCK FALSE"
    assert not check_counter(tmp_path, make_module, settings).ok


@pytest.mark.parametrize("name", ["Integers", "TLC", "sequences"])
def test_a_file_does_not_replace_a_module_of_tlc(
    tmp_path: Path, make_module: MakeModule, name: str
) -> None:
    (tmp_path / f"{name}.tla").write_text(f"---- MODULE {name} ----\n====\n")
    result = check_counter(tmp_path, make_module, f"{SPEC}INVARIANT Ok")
    assert result.details == (f"{name}.tla has the name of a module of TLC",)


def test_an_assumption_can_also_stop_the_search(tmp_path: Path, make_module: MakeModule) -> None:
    rows = ROWS.replace("EXTENDS ", "EXTENDS TLC, ")
    rows = rows.replace("Any(value) == TRUE", "ASSUME TLCSet(1, 2)")
    result = check_rows(tmp_path, make_module, START + "INVARIANT Known\n", rows)
    assert result.details[0].startswith("with TLCSet from TLC"), result


def test_the_values_of_constants(tmp_path: Path, make_module: MakeModule) -> None:
    constants = "CONSTANTS A = 3 B = {{}, {one, two}} C = TRUE\nCHECK_DEADLOCK FALSE\n"
    rows = ROWS.replace("CONSTANT Text", "CONSTANTS Text, A, B, C")
    rows = rows.replace("Known ==", "Known == A = 3 /\\ {} \\in B /\\ C /\\")
    settings = START + constants + "INVARIANT Known\n"
    result = check_rows(tmp_path, make_module, settings, rows)
    assert result.summary == "CHECKED (all 3 states, without a deadlock check)"
    assert (result.ok, result.states, result.checks_deadlock) == (True, 3, False)


def test_the_error_of_tlc_is_shown(tmp_path: Path, make_module: MakeModule) -> None:
    wrong = ROWS.replace("[n: 0..3]", '[n: {"a"}]')
    result = check_rows(tmp_path, make_module, START + "INVARIANT Known\n", wrong)
    assert not result.ok
    assert '  "a"\n  is an element of Int.' in "\n".join(result.details)


def test_specification_without_properties_fails(tmp_path: Path, make_module: MakeModule) -> None:
    text = (EXAMPLES / CFG).read_text()
    nothing_to_check = text[text.index("INVARIANTS") :]
    result = run_example(tmp_path, make_module, CFG, nothing_to_check, "\\* INVARIANT X\n")
    assert result.details == ("the .cfg file has no INVARIANT and no PROPERTY",)


INVOICE = """
from dataclasses import dataclass
from typing import Annotated
from annotated_types import Ge

type Cents = Annotated[int, Ge(0)]

def balance(price: int, paid: int) -> TYPE:
    return price - paid

@dataclass(frozen=True)
class Invoice:
    price: Cents
    paid: Cents

    def __post_init__(self) -> None:
        assert balance(self.price, self.paid) <= self.price

@dataclass(frozen=True)
class Limit:
    n: int

    def __post_init__(self) -> None:
        assert self.n > 0

@dataclass(frozen=True)
class Payment:
    amount: Cents
    cap: Cents

    def __post_init__(self) -> None:
        assert self.amount == 0 or Limit(self.cap).n <= 10
"""


def check_states(folder: Path, target: type, states: str, invariant: str) -> Result:
    """Use the operator of a dataclass to select the first states, as a specification can do."""
    (folder / "Rows.tla").write_text(
        "---- MODULE Rows ----\nEXTENDS Integers, RowsPython\nVARIABLE row\n"
        f"Init == row \\in {{r \\in {states} : Valid(r)}}\n"
        f"Next == UNCHANGED row\nAlways == {invariant}\n====\n"
    )
    (folder / "Rows.cfg").write_text("INIT Init\nNEXT Next\nINVARIANT Always\n")
    return check_model(folder, System("Rows.tla", {"Valid": "target"}), lambda _: target)


def test_a_wrong_annotation_does_not_hide_a_state(tmp_path: Path, make_module: MakeModule) -> None:
    states, invariant = "[price: {1}, paid: {1, 2}]", "row.paid <= row.price"

    wrong = make_module(INVOICE.replace("TYPE", "Cents")).Invoice
    result = check_states(tmp_path, wrong, states, invariant)
    assert result.details == ("Invoice: not proved: value: balance return type",)

    right = make_module(INVOICE.replace("TYPE", "int")).Invoice
    result = check_states(tmp_path, right, states, invariant)
    assert "Always is violated" in "\n".join(result.details)


def test_a_constructor_that_does_not_run_has_no_rule(
    tmp_path: Path, make_module: MakeModule
) -> None:
    module = make_module(INVOICE.replace("TYPE", "int"))
    module.Payment(0, 0)
    with pytest.raises(AssertionError):
        module.Payment(1, 0)

    states = "[amount: {0, 1}, cap: {0}]"
    result = check_states(tmp_path, module.Payment, states, "row.amount = 0")
    assert result.summary == "CHECKED (all 1 states)", result


FINISHED = "Model checking completed. No error has been found.\n"


@pytest.mark.parametrize(
    ("code", "output"),
    [
        (0, ""),
        (1, FINISHED + "5 distinct states found, 0 states left on queue."),
        (0, FINISHED + "5 distinct states found, 2 states left on queue."),
        (0, "5 distinct states found, 0 states left on queue."),
        (0, FINISHED + "0 distinct states found, 0 states left on queue."),
    ],
)
def test_unclear_output_is_never_a_pass(code: int, output: str) -> None:
    assert not read_output(code, output).ok


LOOP = """
def f(xs: tuple[int, ...]) -> int:
    n = 0
    for x in xs:
        n += x
    return n
"""


def test_loop_in_an_operator_is_rejected(make_module: MakeModule) -> None:
    with pytest.raises(Untranslatable):
        generate("M", {"F": make_module(LOOP).f})


ACCOUNT = """
from dataclasses import dataclass
from typing import Annotated
from annotated_types import Ge

@dataclass(frozen=True)
class Row:
    n: int

    def __post_init__(self) -> None:
        assert 0 <= self.n <= 3

def add(row: Row, k: Annotated[int, Ge(0)]) -> Row:
    return Row(row.n + k) if row.n + k <= 3 else row
"""

ACCOUNTS = """---- MODULE Rows ----
EXTENDS Integers, RowsPython
VARIABLE row
Init == row = [n |-> 0]
Next == \\E k \\in {VALUES} : row' = IF row.n > -2 THEN Add(row, k) ELSE row
Limit == row.n <= 3
====
"""


@pytest.mark.parametrize(
    ("values", "is_valid"), [("0, 1, 2", True), ("-1, 1", False), ('"a"', False)]
)
def test_an_operator_accepts_only_valid_inputs(
    tmp_path: Path, make_module: MakeModule, values: str, is_valid: bool
) -> None:
    """In Python, `add(Row(0), -1)` raises an error. So the result of the operator is unknown."""
    (tmp_path / "Rows.tla").write_text(ACCOUNTS.replace("VALUES", values))
    (tmp_path / "Rows.cfg").write_text("INIT Init\nNEXT Next\nINVARIANT Limit\n")
    add = make_module(ACCOUNT).add
    result = check_model(tmp_path, System("Rows.tla", {"Add": "target"}), lambda _: add)
    assert result.ok == is_valid, result
    if values == "-1, 1":
        assert "Add: an input is not valid for its type" in "\n".join(result.details)


ORDER = """
from dataclasses import dataclass
from typing import Annotated, Literal
from annotated_types import Ge

@dataclass(frozen=True)
class Line:
    count: Annotated[int, Ge(1)]

@dataclass(frozen=True)
class Order:
    line: Line
    kind: Literal["new", "paid"]

def count(order: Order) -> int:
    return order.line.count

@dataclass(frozen=True)
class Empty:
    "Nothing"
"""


@pytest.mark.parametrize("target", ["Order", "count"])
@pytest.mark.parametrize(
    ("order", "is_valid"),
    [
        ('[line |-> [count |-> 1], kind |-> "new"]', True),
        ('[line |-> [count |-> 0], kind |-> "new"]', False),
        ('[line |-> [count |-> 1], kind |-> "old"]', False),
        ("[line |-> [count |-> 1], kind |-> 1]", False),
        ('[line |-> [count |-> 1, more |-> 1], kind |-> "new"]', False),
        ('[line |-> [count |-> 1], kind |-> "new", more |-> 1]', False),
        ('[line |-> <<>>, kind |-> "new"]', False),
        ("<<1>>", False),
    ],
)
def test_a_record_must_have_the_fields_of_its_class(
    tmp_path: Path, make_module: MakeModule, target: str, order: str, is_valid: bool
) -> None:
    check = "Python(order)" if target == "Order" else "Python(order) >= 0"
    (tmp_path / "Rows.tla").write_text(f"""---- MODULE Rows ----
EXTENDS Integers, RowsPython
VARIABLE order
Init == order = {order}
Next == UNCHANGED order
Good == {check}
====
""")
    (tmp_path / "Rows.cfg").write_text("INIT Init\nNEXT Next\nINVARIANT Good\n")
    program = make_module(ORDER)
    system = System("Rows.tla", {"Python": "program:target"})
    result = check_model(tmp_path, system, lambda _: getattr(program, target))
    assert result.ok is is_valid, result


def test_a_class_without_fields_has_no_operator(make_module: MakeModule) -> None:
    with pytest.raises(Untranslatable, match="Empty has no fields"):
        generate("M", {"Valid": make_module(ORDER).Empty})


def test_an_operator_without_parameters(tmp_path: Path, make_module: MakeModule) -> None:
    rows = ROWS.replace("Known == row.n < 9", "Known == row.n < Valid").replace("Valid(r)", "TRUE")
    (tmp_path / "Rows.tla").write_text(rows)
    (tmp_path / "Rows.cfg").write_text(START + "INVARIANT Known\n")
    limit = make_module("def limit() -> int:\n    return 4\n").limit
    result = check_model(tmp_path, System("Rows.tla", {"Valid": "target"}), lambda _: limit)
    assert result == Result(True, "CHECKED (all 4 states)", states=4, checks_deadlock=True)


COUNTER = """---- MODULE Rows ----
EXTENDS Integers, RowsPython
VARIABLES x, y
Init == x = 0 /\\ y = Step(0)
Next == x' = (x + 1LONG) % 9 /\\ y' = Step(x')
Same == y = Step(x) /\\ y <= x
Spec == Init /\\ [][Next]_<<x, y>>
Later == [][y' = Step(x)']_<<x, y>>
====
"""


@pytest.mark.parametrize(("long", "expected"), [(0, "CHECKED (all 9 states)"), (900, "FAILED")])
def test_a_model_with_many_branches(
    tmp_path: Path, make_module: MakeModule, long: int, expected: str
) -> None:
    """Each branch uses the one before it. So the text is not long, but it is deep."""
    ifs = "".join(f"    if x > {i}:\n        y += 1\n" for i in range(200))
    step = make_module(f"def step(x: int) -> int:\n    y = 0\n{ifs}    return y\n").step
    (tmp_path / "Rows.tla").write_text(COUNTER.replace("LONG", " + 1 - 1" * long))
    (tmp_path / "Rows.cfg").write_text("SPECIFICATION Spec\nINVARIANT Same\nPROPERTY Later\n")
    result = check_model(tmp_path, System("Rows.tla", {"Step": "target"}), lambda _: step)
    assert result.summary == expected, result
    if long:
        assert result.details == ("the specification contains an expression that is too long",)


@pytest.mark.parametrize("keyword", ["ALIAS", "POSTCONDITION"])
def test_a_keyword_of_a_newer_tlc(tmp_path: Path, make_module: MakeModule, keyword: str) -> None:
    """Without its keyword, an empty list of invariants could contain the next section."""
    result = check_rows(tmp_path, make_module, START + f"INVARIANTS\n{keyword} Known\n")
    assert not result.ok
    assert result.details == (f"the .cfg file contains `{keyword}`, which py-fv does not read",)


@pytest.mark.parametrize("name", ["Queue.tla", "Queue.cfg", "Other.tla"])
def test_a_pipe_is_not_a_specification(tmp_path: Path, name: str) -> None:
    """A read of a pipe can wait without an end."""
    for file in {"Queue.tla", "Queue.cfg"} - {name}:
        (tmp_path / file).touch()
    os.mkfifo(tmp_path / name)
    with pytest.raises(OSError, match=f"{name} is not a file"):
        spec_files(tmp_path, System("Queue.tla", {}))
