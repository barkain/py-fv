"""After the import, a proof runs no code of the project.

`isolation.py` protects this rule with two layers, and each layer has its own tests here:

- py-fv never calls such code. An independent monitor watches the proof, without the guard.
- The guard stops such code. These tests break the first layer on purpose.
"""

import ast
import gc
import subprocess
import sys
from contextlib import nullcontext
from functools import partial
from pathlib import Path
from types import FunctionType
from typing import Any

import pytest
from conftest import EXAMPLES, MakeModule

from pyfv import Status, Untranslatable, annotations, isolation, prove
from pyfv.isolation import one_proof

# Each part prints a text if something calls it. The program itself is correct.
PROGRAM = """
from __future__ import annotations
from dataclasses import dataclass
from typing import Annotated
from annotated_types import Ge

def ran(*_, **__):
    print("PROJECT CODE RAN")
    return int

class Loud(type):
    __eq__ = __hash__ = __call__ = __instancecheck__ = __getattribute__ = ran

type Nat = Annotated[int, Ge(0)]
type Unused = ran()

@dataclass(frozen=True)
class Bill:
    price: Nat

    def __post_init__(self) -> None:
        assert self.price >= 0

def code(bill: Bill, n: Nat) -> int:
    return bill.price + n

def model(bill: Bill, n: Nat) -> int:
    return n + bill.price

def __getattr__(name):
    if not name.startswith("__"):  # Python and pytest ask for these
        ran()

class Key:
    __hash__ = object.__hash__
    __eq__ = __call__ = __getattr__ = ran

key = Key()

def numbers():
    try:
        ran()
        yield 1
    finally:
        ran()
    yield 2

started = numbers()
"""

CHANGES = {
    "no change": "",
    "another alias": "p.Nat = p.Unused",
    "another alias, computed": "p.Nat = p.Unused; p.Unused.__value__",
    "a type": "p.Nat = p.Loud('Nat', (), {})",
    "a metaclass": "p.Bill = p.Loud('Bill', (), {})",
    "a function for the annotations": "p.code.__annotate__ = p.ran",
    "no annotations": "p.code.__annotations__ = {}",
    "another annotation": "p.code.__annotations__['n'] = p.Unused",
    "a default value": "p.code.__defaults__ = (p.key,)",
    "a dictionary of default values": "p.code.__kwdefaults__ = {'n': p.key}",
    "a field": "p.Bill.price = property(p.ran)",
    "an operator": "p.Bill.__eq__ = p.ran",
    "a constructor": "p.Bill.__post_init__ = p.ran",
    "an object": "p.code = p.Key()",
    "the options": "p.Bill.__dataclass_params__ = p.key",
    "the fields": "p.Bill.__dataclass_fields__ = {'price': p.key}",
    "a missing name": "del p.Nat",
}


@pytest.mark.parametrize("has_guard", [True, False], ids=["with guard", "without guard"])
@pytest.mark.parametrize("change", CHANGES.values(), ids=CHANGES)
def test_code_of_the_project_does_not_run(
    make_module: MakeModule,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    change: str,
    has_guard: bool,
) -> None:
    program = make_module(PROGRAM)
    exec(change, {"p": program})
    code, model = program.code, program.model
    capsys.readouterr()  # the change itself can run code
    if not has_guard:
        monkeypatch.setattr(isolation, "guard", nullcontext)
    report = prove(code, model)
    assert report.ok == (not change), report
    assert capsys.readouterr().out == ""


# This monitor does not use `isolation.py`. It reports each function that starts in the project.
MONITOR = """
import sys
from contextlib import nullcontext
from pathlib import Path
from typing import Any
from pyfv import config, isolation, source, tla, worker
from pyfv.proving import decide
from pyfv.snapshot import Tree

isolation.guard = nullcontext
project = Path(sys.argv[1])
sys.path.insert(0, str(project))
cases, systems = config.read_cases(project), config.read_systems(project)
config.import_program(project, cases, systems)
tree = Tree(project, project, frozenset(), tuple(sys.path), project)
worker.reject_copies(tree, [], [])  # after a proof, it reads the installed packages
modules, events = set(sys.modules), sys.monitoring.events

def start(code, *_):
    if project in Path(code.co_filename).parents:
        print("PROJECT CODE RAN", code)
    return sys.monitoring.DISABLE  # one report for each function is enough

sys.monitoring.use_tool_id(4, "monitor")
sys.monitoring.register_callback(4, events.PY_START, start)
sys.monitoring.set_events(4, events.PY_START)
for case in cases.values():
    if "prove" not in case.require:
        continue
    translation, read = worker.translate_case(tree, case)
    identity = worker.identity_of(case, translation, read)
    print(decide(translation).ok, identity.program is not None)
for system in systems.values():
    operators = {name: source.load(text) for name, text in system.operators.items()}
    print(len(tla.generate("M", operators).text) > 0)
sys.monitoring.set_events(4, 0)
print(set(sys.modules) - modules)
"""


def test_the_examples_run_no_code_and_import_nothing() -> None:
    """An import during a proof would run the import hooks of other packages."""
    command = [sys.executable, "-B", "-c", MONITOR, str(EXAMPLES)]
    run = subprocess.run(command, capture_output=True, text=True)
    expected = "True True\n" * 3 + "True\nset()\n"  # three cases with a proof, and one system
    assert run.stdout == expected, run.stdout + run.stderr


IMPORTS = """
import sys
from pyfv import prove
import program

modules = set(sys.modules)
print(prove(program.code, program.model).untranslatable)
print(set(sys.modules) - modules)
"""


@pytest.mark.parametrize("line", ['print(f"{n}\\n")', "print('\\N{SNOWMAN}')", "n @= 1"])
def test_an_error_message_imports_nothing(tmp_path: Path, line: str) -> None:
    """The message contains a line of the program. Python loads a codec for a text in it."""
    text = "def {}(n: int) -> int:\n    {}\n    return n\n"
    (tmp_path / "program.py").write_text(text.format("code", line) + text.format("model", "pass"))
    command = [sys.executable, "-B", "-c", IMPORTS]
    run = subprocess.run(command, capture_output=True, text=True, cwd=tmp_path)
    assert run.stdout.startswith("program.py:2: `"), run.stdout + run.stderr
    assert run.stdout.endswith("\nset()\n"), run.stdout


WAYS = {
    "a function": "p.ran()",
    "a lazy type": "p.Unused.__value__",
    "an attribute of a module": "p.missing",
    "an operator": "p.Bill(1) == p.Bill(1)",
    "a generated method": "p.Bill.__init__(object.__new__(p.Bill), 1)",
    "a new generator": "next(p.numbers())",
    "an old generator": "next(p.started)",
    "an error in a generator": "p.started.throw(ValueError)",
    "a text": "exec('p.ran()')",
    "a comparison in C": "[p.key].index(1)",
    "a function in C": "list(map(p.ran, [1]))",
}


@pytest.mark.parametrize("is_hidden", [False, True], ids=["visible", "hidden"])
@pytest.mark.parametrize("way", WAYS.values(), ids=WAYS)
def test_the_guard_stops_each_way_to_run_code(
    make_module: MakeModule, capsys: pytest.CaptureFixture[str], way: str, is_hidden: bool
) -> None:
    """A library can catch the error and continue. The proof must fail also then."""
    program = make_module(PROGRAM)
    next(program.started)
    text = f"try:\n    {way}\nexcept Exception:\n    pass" if is_hidden else way
    action, started = compile(f"start()\n{text}", isolation.OWN, "exec"), list[bool]()
    capsys.readouterr()
    with pytest.raises(Untranslatable, match="the proof would run") as error, one_proof() as proof:
        proof.compiled.append(action)  # so the guard stops only the code of the program
        exec(action, {"p": program, "start": partial(started.append, True)})
    assert started == [True]
    assert f"from {program.__file__}" in str(error.value) or "from <string>" in str(error.value)
    assert capsys.readouterr().out == ""


def test_the_guard_is_necessary_for_a_mistake_in_py_fv(
    make_module: MakeModule, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An older version evaluated an alias. The guard must stop the same mistake."""
    program = make_module(PROGRAM)
    program.Nat = program.Unused  # type: ignore[attr-defined]
    mistake = "def computed(found): return [found.value.__value__]"
    names: dict[str, Any] = {}
    exec(mistake, names)
    code = names["computed"].__code__
    monkeypatch.setitem(isolation.GENERATED, id(code), code)  # so the guard trusts the mistake
    monkeypatch.setattr(annotations, "computed", names["computed"])
    report = prove(program.code, program.model)
    assert report.untranslatable is not None
    assert "the proof would run Unused" in report.untranslatable
    assert "PROJECT CODE RAN" not in capsys.readouterr().out

    monkeypatch.setattr(isolation, "guard", nullcontext)
    prove(program.code, program.model)
    assert "PROJECT CODE RAN" in capsys.readouterr().out


def test_the_guard_leaves_no_trace() -> None:
    def trace(*_: object) -> None:
        return None

    tools = [sys.monitoring.get_tool(number) for number in range(6)]
    before = sys.gettrace()
    sys.settrace(trace)
    try:
        with pytest.raises(ZeroDivisionError), one_proof():
            assert sys.gettrace() is None
            _ = 1 / 0
        assert sys.gettrace() is trace
    finally:
        sys.settrace(before)
    assert [sys.monitoring.get_tool(number) for number in range(6)] == tools
    assert isolation.PROOF.get() is None


COUNT = """
import sys
from pyfv import prove
import program

reports = []
sys.addaudithook(lambda event, _: reports.append(event) if event == "builtins.id" else None)
print(*(check.status for check in prove(program.code, program.model).checks), len(reports))
"""


def test_a_proof_makes_few_audit_events(tmp_path: Path) -> None:
    """Each worker has an audit hook. One event for each function would double the time."""
    function = "def {}(x: int) -> int:\n    return min(x, {})\n\n\n"
    (tmp_path / "program.py").write_text(function.format("code", 1) + function.format("model", 1))
    command = [sys.executable, "-B", "-c", COUNT]
    result = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True, check=True)
    status, number = result.stdout.split()
    assert status == Status.PROVED
    assert int(number) < 500


def test_a_proof_needs_a_place_for_its_monitor() -> None:
    free = [number for number in range(6) if not sys.monitoring.get_tool(number)]
    for number in free:
        sys.monitoring.use_tool_id(number, "test")
    try:
        with pytest.raises(Untranslatable, match="other tools use all places"), one_proof():
            pass
    finally:
        for number in free:
            sys.monitoring.free_tool_id(number)


@pytest.mark.parametrize(
    ("file", "trusted"),
    [
        (isolation.__file__, True),
        (ast.__file__, True),
        ("<frozen importlib._bootstrap>", True),
        ("<frozen os>", True),
        ("<frozen program>", False),
        (isolation.OWN, False),
        ("<string>", False),
        ("program.py", False),
        (pytest.__file__, False),
        (str(EXAMPLES / "shop" / "domain.py"), False),
    ],
)
def test_only_python_and_py_fv_are_trusted(file: str, trusted: bool) -> None:
    assert bool(isolation.code_of(file)) is trusted


class Evil(str):
    """A text with methods of the project."""

    def __eq__(self, other: object) -> bool:
        print("PROJECT CODE RAN")
        return True

    __hash__ = str.__hash__


NAMES = [ast.__file__, isolation.__file__, "<frozen os>", isolation.OWN, "<string>"]


@pytest.mark.parametrize("file", NAMES)
@pytest.mark.parametrize("name", ["namedtuple_Pair", "dataclasses", "pyfv.isolation"])
def test_a_name_does_not_make_code_trusted(
    capsys: pytest.CaptureFixture[str], file: str, name: str
) -> None:
    """The project can choose the names of its files, functions and modules."""
    source = "def __create_fn__() -> None:\n    print('PROJECT CODE RAN')\n"
    names: dict[str, Any] = {"__name__": name, "__file__": isolation.__file__}
    exec(compile(source, file, "exec"), names)
    with pytest.raises(Untranslatable, match="the proof would run __create_fn__"), one_proof():
        names["__create_fn__"]()
    assert "PROJECT CODE RAN" not in capsys.readouterr().out


@pytest.mark.parametrize("part", ["co_filename", "co_name", "co_qualname", "co_consts"])
def test_the_guard_does_not_compare_an_unknown_type(
    capsys: pytest.CaptureFixture[str], part: str
) -> None:
    """A comparison of two code objects also compares their parts."""

    def program() -> str:
        return "text"

    code = program.__code__
    value = Evil(getattr(code, part)) if part != "co_consts" else (Evil("text"),)
    changes: dict[str, Any] = {part: value}
    changed = FunctionType(code.replace(**changes), globals())
    with pytest.raises(Untranslatable, match="the proof would run"), one_proof():
        changed()
    assert "PROJECT CODE RAN" not in capsys.readouterr().out


def test_the_guard_does_not_confuse_code_objects() -> None:
    """The guard remembers trusted code by its number, so it must keep each object alive."""
    with one_proof() as proof:
        for number in range(200):
            proof.compiled = [compile(f"x = {number}", isolation.OWN, "exec")]
            exec(proof.compiled[0], {})
            proof.compiled.clear()
        others = [compile(f"x = {number}", "program.py", "exec") for number in range(200)]
    for other in others:
        with pytest.raises(Untranslatable), one_proof():
            exec(other, {})


def test_the_garbage_collector_does_not_call_the_project() -> None:
    with one_proof():
        assert not gc.isenabled()
    assert gc.isenabled()


@pytest.mark.parametrize("scope", ["all functions", "one function"])
@pytest.mark.parametrize("event", ["PY_START", "BRANCH"])
def test_the_guard_stops_other_monitors(event: str, scope: str) -> None:
    """Python does not report the functions that another monitor calls."""
    seen, wanted = list[str](), getattr(sys.monitoring.events, event)
    number = next(n for n in range(6) if not sys.monitoring.get_tool(n))
    sys.monitoring.use_tool_id(number, "project")
    sys.monitoring.register_callback(number, wanted, lambda *_: seen.append("ran"))
    try:
        if scope == "one function":
            sys.monitoring.set_local_events(number, ast.parse.__code__, wanted)
        else:
            sys.monitoring.set_events(number, wanted)
        with one_proof():
            seen.clear()
            ast.unparse(ast.parse("1 + 1"))
            assert not seen
        ast.unparse(ast.parse("1 + 1"))
        assert seen
    finally:
        sys.monitoring.set_local_events(number, ast.parse.__code__, 0)
        sys.monitoring.set_events(number, 0)
        sys.monitoring.register_callback(number, wanted, None)
        sys.monitoring.free_tool_id(number)


def test_the_guard_does_not_touch_a_compiled_profiler(monkeypatch: pytest.MonkeyPatch) -> None:
    """`sys.getprofile` returns the data of such a profiler, and Python cannot set it again."""
    monkeypatch.setattr(sys, "getprofile", lambda: object())
    monkeypatch.setattr(sys, "setprofile", lambda _: pytest.fail("the profiler would stop"))
    with one_proof():
        pass
