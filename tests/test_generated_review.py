"""Examples from the review of the generated tests. Each one gave a wrong result."""

import json
import os
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Any
from zipfile import PyZipFile

import pytest
from projects import CASE, failed_report, pyfv, write_case
from test_generated import COUNTER, NUMBER, TYPES, decision, row_with, run_case, tree_of

from pyfv import replay, testing
from pyfv.gate import Action
from pyfv.generator import LONGEST, Plan, Row, smaller, weight
from pyfv.inputs import Input
from pyfv.plain import CHANGED
from pyfv.replay import TrialError
from pyfv.reporting import generated_as_json
from pyfv.source import read
from pyfv.testing import run_tests
from pyfv.trial import identities_of
from pyfv.witness import Argument, Parameter

ONE = Plan(samples=1)
# Some ways to load the function `twice` of `tools/shared.py`, but not with a normal import. Without
# columns, optimization or a folder, the function looks different.
TEXT = "text = open('tools/shared.py').read()\n"
WAYS = {
    "text": TEXT + "exec(text)",
    "text in a text": TEXT + "exec('exec(text)')",
    "other name": TEXT + "exec(compile(text, __file__, 'exec'))",
    "optimized": """import os
name = os.path.abspath("tools/shared.py")
exec(compile(open(name).read(), name, "exec", optimize=1))""",
    "other folder": """import contextlib, runpy
with contextlib.chdir("tools"):
    twice = runpy.run_path("shared.py")["twice"]""",
    "part of the code": TEXT
    + """import types
code = compile(text, "<made>", "exec").co_consts[0]
twice = types.FunctionType(code, globals())""",
    "loader": TEXT
    + """import importlib.abc, importlib.util
class Loader(importlib.abc.InspectLoader):
    def get_source(self, name): return text
module = importlib.util.module_from_spec(importlib.util.spec_from_loader("made", Loader()))
module.__loader__.exec_module(module)
twice = module.twice""",
    "a library runs it": TEXT
    + """import code, types
made = compile(text, "<made>", "exec")
twice = types.FunctionType(made.co_consts[0], globals())
code.InteractiveInterpreter().runcode(made)""",
    "a library makes it": TEXT
    + """import code
code.InteractiveInterpreter(globals()).runsource(text, "<made>", "exec")""",
    "new folder": TEXT
    + """import pathlib, sys, tempfile
folder = tempfile.TemporaryDirectory()
pathlib.Path(folder.name, "made.py").write_text(text)
sys.path.insert(0, folder.name)
from made import twice""",
}
NEW_FILE = f"""{TEXT}import pathlib
pathlib.Path(__file__).with_name("new.py").write_text(text)
pathlib.Path(__file__).with_name("new.py").replace("tools/shared.py")
from tools.shared import twice"""
SHARED = "def twice(x):\n    return 2 * x\n\n\ncalc = None\n"


# --- Both functions must be independent ------------------------------------------------------


@pytest.mark.parametrize("name", ["twice", "__post_init__", "__annotate__"])
def test_a_shared_function_with_two_names(tmp_path: Path, name: str) -> None:
    (tmp_path / "shared.py").write_text(SHARED.replace("twice", name))
    (tmp_path / "alias.py").symlink_to("shared.py")
    (tmp_path / "other.py").hardlink_to(tmp_path / "shared.py")
    model = f"import shared\n{NUMBER}return shared.{name}(x)"
    for code in (model, model.replace("shared", "alias"), model.replace("shared", "other")):
        found = run_case(tmp_path, code, model, ONE)
        assert found.outcomes == ("ERROR",)
        assert found.findings[0].reason.startswith(f"both functions use {name} in shared.py")


@pytest.mark.parametrize("without_columns", ["", "variable", "option"])
def test_two_functions_in_one_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, without_columns: str
) -> None:
    """Only their columns are different. If the user omits the columns, nobody can say more."""
    if without_columns == "variable":
        monkeypatch.setenv("PYTHONNODEBUGRANGES", "1")
    options = ("-Xno_debug_ranges",) if without_columns == "option" else ()
    tools = "left, right = (lambda n, d=1: n + d), (lambda n, d=2: n + d)\n"
    (tmp_path / "tools.py").write_text(tools)
    function = "import tools\n" + NUMBER + "return tools.{}"
    project = write_case(tmp_path, function.format("left(x) + 1"), function.format("right(x)"))
    found = run_tests(replace(tree_of(project), options=options), CASE, ONE)
    assert found.outcomes == (("ERROR",) if without_columns else ("TESTED",))


def test_a_run_uses_the_settings_of_the_user(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The code can read each setting. So another setting can hide a difference."""
    monkeypatch.setenv("PYTHONNODEBUGRANGES", "1")
    model = NUMBER + "return x"
    project = write_case(tmp_path, NUMBER + "return x + 1", model)
    failed_report(project, "--only", "f")
    replay_of = ("--only", "f", "--replay")
    assert pyfv(project, *replay_of, "report.json", "--save", "saved").returncode == 1
    columns = "next(sys._getframe().f_code.co_positions())[2]"
    code = "import sys\n" + NUMBER + f"return x + ({columns} is None)"
    assert run_case(project, code, model, ONE).outcomes == ("MISMATCH",)
    assert pyfv(project, *replay_of, "saved").returncode == 1


@pytest.mark.parametrize("way", WAYS)
@pytest.mark.parametrize("is_equal", [False, True])
def test_a_shared_function_without_a_normal_import(
    tmp_path: Path, way: str, is_equal: bool
) -> None:
    """Both sides use the same function, but only one side imports it."""
    (tmp_path / "tools").mkdir()
    shared = "def twice(x):\n    assert isinstance(x, int)\n    return 2 * x\n"
    for folder in (tmp_path / "tools", tmp_path):  # a relative name can lead to the wrong file
        (folder / "shared.py").write_text(shared)
    code = "from tools.shared import twice\n" + NUMBER + "return twice(x)"
    model = f"{WAYS[way]}\n\n\n" + NUMBER + "return twice(x)" + (" + 1" if not is_equal else "")
    found = run_case(tmp_path, code, model, ONE)
    assert found.outcomes == (("ERROR",) if is_equal else ("ERROR", "MISMATCH"))
    assert found.findings[0].reason.startswith("the model uses twice in ")
    assert decision(found).action is Action.HOLD


def test_a_shared_function_in_a_new_file(tmp_path: Path) -> None:
    """The import of the model replaces the file. Then no function runs."""
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools/shared.py").write_text(SHARED)
    code = "from tools.shared import twice\n" + NUMBER + "return twice(x)"
    found = run_case(tmp_path, code, f"{NEW_FILE}\n\n\n" + NUMBER + "return twice(x) + 1", ONE)
    assert found.outcomes == ("ERROR",)
    assert found.findings[0].reason.startswith(f"{CHANGED}: new.py, tools/shared.py. ")
    assert decision(found).action is Action.HOLD


@pytest.mark.parametrize("is_bytecode", [False, True])
def test_a_shared_function_in_a_zip_file(tmp_path: Path, is_bytecode: bool) -> None:
    """It has no file of its own. Bytecode has the name of a file that does not exist any more."""
    source = tmp_path / "shared.py"
    source.write_text(SHARED)
    with PyZipFile(str(tmp_path / "library.zip"), "w") as archive:
        archive.writepy(str(source)) if is_bytecode else archive.write(source, source.name)
    source.unlink()
    function = "import sys\nsys.path.insert(0, 'library.zip')\nfrom shared import twice\n"
    function += NUMBER + "return twice(x)"
    found = run_case(tmp_path, function, function, ONE)
    assert found.outcomes == ("ERROR",)
    assert "nobody knows" in found.findings[0].reason
    assert decision(found).action is Action.HOLD


def test_each_side_runs_its_own_file(tmp_path: Path) -> None:
    """Both sides share only functions of Python."""
    for name in ("code", "model"):
        (tmp_path / f"{name}.txt").write_text("def twice(x): return 2 * x")
    function = "import os, runpy\nfile = os.path.abspath('{}.txt')\n" + NUMBER
    function += "return runpy.run_path(file)['twice'](x)"
    found = run_case(tmp_path, function.format("code"), function.format("model"), ONE)
    assert found.outcomes == ("TESTED",)


# The files of a project, and how a function uses their shared code.
PROJECTS = {
    "expression": (
        {"shared.py": "RATE = compile('x * 2', '<price>', 'eval')\n"},
        "from shared import RATE\n" + NUMBER + "return eval(RATE, {'x': x})",
    ),
    "function from an expression": (
        {
            "shared.py": "from types import FunctionType\n"
            "rate = FunctionType(compile('base * 2', '<price>', 'eval'), {'base': 5})\n"
        },
        "from shared import rate\n" + NUMBER + "return rate() * x",
    ),
    "script": (
        {"rules.py": "result = x * 2\n"},
        "import os, runpy\nfile = os.path.abspath('rules.py')\n"
        + NUMBER
        + "return runpy.run_path(file, {'x': x})['result']",
    ),
    "name of a library": (
        {
            "plugins/collections.py": "exec('def twice(x): return 2 * x')\n",
            "shared.py": "from importlib.util import module_from_spec, spec_from_file_location\n"
            "spec = spec_from_file_location('collections', 'plugins/collections.py')\n"
            "plugin = module_from_spec(spec)\n"
            "spec.loader.exec_module(plugin)\n",
        },
        "from shared import plugin\n" + NUMBER + "return plugin.twice(x)",
    ),
    "start of Python": (
        {"start/sitecustomize.py": "import app.shared\n", "app/shared.py": SHARED},
        "from app.shared import twice\n" + NUMBER + "return twice(x)",
    ),
}


@pytest.mark.parametrize("name", PROJECTS)
def test_other_shared_code(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    files, function = PROJECTS[name]
    for file, content in files.items():
        (tmp_path / file).parent.mkdir(exist_ok=True)
        (tmp_path / file).write_text(content)
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(tmp_path / "start"), str(tmp_path)]))
    found = run_case(tmp_path, function, function + " + 1", ONE)
    assert found.outcomes == ("ERROR", "MISMATCH")
    assert decision(found).action is Action.HOLD


def test_the_methods_of_a_shared_data_class(tmp_path: Path) -> None:
    """A library makes these methods with `exec`.

    py-fv already uses `urlsplit` itself, before the import of the project.
    """
    shared = "import attr\nfrom dataclasses import dataclass\nfrom typing import NamedTuple\n"
    shared += "@dataclass(frozen=True)\nclass Money:\n    amount: int\n"
    shared += "@attr.frozen\nclass Price:\n    amount: int\n"
    shared += "class Pair(NamedTuple):\n    amount: int\n"
    (tmp_path / "shared.py").write_text(shared)
    function = "from urllib.parse import urlsplit\nfrom shared import Money, Pair, Price\n" + NUMBER
    function += (
        "return Money(x).amount + Pair(1).amount + Price(1).amount + len(urlsplit('a').path)"
    )
    assert run_case(tmp_path, function, function, ONE).outcomes == ("TESTED",)


def test_a_file_system_with_other_numbers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Some network file systems give a new number to the same file."""
    file = tmp_path / "shared.py"
    file.write_text(SHARED)
    code = next(iter(read(file.read_bytes()).code)).replace(co_filename=str(file))
    begin = time.time_ns() + 10**9
    before = {*identities_of(code, begin)}
    real = file.stat()
    changed = os.stat_result((real.st_mode, real.st_ino + 1, *real[2:]), {"st_ctime_ns": 0})
    monkeypatch.setattr(Path, "stat", lambda *_, **__: changed)
    assert len(before & {*identities_of(code, begin)}) == 1


def test_a_copy_of_a_shared_function(tmp_path: Path) -> None:
    """The model uses both files, and the code only one of them. Their functions are equal."""
    for name in ("one", "two"):
        (tmp_path / f"{name}.py").write_text(SHARED)
    model = "import one, two\n" + NUMBER + "return one.twice(x) + two.twice(x)"
    code = "import two\n" + NUMBER + "return two.twice(x) + two.twice(x)"
    found = run_case(tmp_path, code, model, ONE)
    assert found.outcomes == ("ERROR",)
    assert found.findings[0].reason.startswith("both functions use twice in two.py")


def test_a_shared_function_from_a_template(tmp_path: Path) -> None:
    """The file of this function exists, but it is not Python."""
    (tmp_path / "page.html").write_text("<p>{{ twice }}</p>")
    source = "import pathlib\nfile = str(pathlib.Path(__file__).with_name('page.html'))\n"
    source += "exec(compile('def twice(x): return 2 * x', file, 'exec'))\n"
    (tmp_path / "shared.py").write_text(source)
    function = "import shared\n" + NUMBER + "return shared.twice(x)"
    found = run_case(tmp_path, function, function, ONE)
    assert found.outcomes == ("ERROR",)
    assert found.findings[0].reason.startswith("the model uses twice in page.html")


@pytest.mark.parametrize("condition", ["shared.calc", "not shared.calc"])
def test_a_shared_function_only_in_one_run(tmp_path: Path, condition: str) -> None:
    """In the second one, the import of the code changes which function the model calls."""
    (tmp_path / "shared.py").write_text(SHARED)
    code = "import shared\nshared.calc = shared.twice\n" + NUMBER + "return shared.twice(x)"
    model = "import shared\n" + NUMBER + f"return shared.twice(x) if {condition} else x + x"
    found = run_case(tmp_path, code, model, ONE)
    assert (found.outcomes, found.sample) == (("ERROR",), None)


def test_each_side_uses_the_function_in_another_run(tmp_path: Path) -> None:
    """The model alone uses it, and the code only after the import of the model."""
    (tmp_path / "shared.py").write_text(SHARED)
    function = "import shared, sys\n" + NUMBER + "return shared.twice(x) if {} else x + x"
    code = function.format("'reference' in sys.modules")
    model = function.format("'implementation' not in sys.modules")
    assert run_case(tmp_path, code, model, ONE).outcomes == ("ERROR",)


@pytest.mark.parametrize("loop", ["\n        ", " "])
@pytest.mark.parametrize("is_thread", [False, True])
def test_a_shared_function_that_started_during_the_import(
    tmp_path: Path, is_thread: bool, loop: str
) -> None:
    """It never starts again, but it calculates each result."""
    generator = f"def calc():\n    x = yield\n    while True:{loop}x = yield 2 * x\n"
    generator += "\nworker = calc()\nnext(worker)\nask = worker.send\n"
    thread = "import queue, threading\nq, r = queue.Queue(), queue.Queue()\ndef calc():\n"
    thread += f"    while True:{loop}r.put(2 * q.get())\n"
    thread += "threading.Thread(target=calc, daemon=True).start()\nask = lambda x: 0\n"
    (tmp_path / "shared.py").write_text(thread if is_thread else generator)
    answer = "shared.q.put(x)\n    return shared.r.get()" if is_thread else "return shared.ask(x)"
    function = "import shared\n" + NUMBER + answer
    found = run_case(tmp_path, function, function, ONE)
    assert found.outcomes == ("ERROR",)
    assert found.findings[0].reason.startswith("both functions use calc in shared.py")


@pytest.mark.parametrize("is_saved", [False, True])
def test_a_shared_function_only_for_a_smaller_input(tmp_path: Path, is_saved: bool) -> None:
    (tmp_path / "shared.py").write_text(SHARED)
    head = "from shared import twice\n" + NUMBER
    code = head + "return twice(x) + 1 if x == 3 else x + (x >= 3)"
    model = head + "return twice(x) if x == 3 else x"
    saved = [Input("a", "f", None, None, CASE, row_with(x=3))] if is_saved else []
    found = run_case(tmp_path, code, model, Plan(samples=4), saved=saved)
    assert {*found.outcomes} == {"ERROR", "MISMATCH"}
    assert (found.sample is None) == is_saved  # then the run itself was not complete
    assert found.replay == ("unavailable" if is_saved else "confirmed")
    assert decision(found).action is Action.HOLD


def test_a_shared_function_that_also_runs_during_the_import(tmp_path: Path) -> None:
    """For the smaller input 2, the results are equal. So only the search sees the function."""
    (tmp_path / "shared.py").write_text(SHARED)
    head = "from shared import twice\nTWO = twice(1)\n" + NUMBER
    code = head + "return twice(x) if x == 2 else x + (x >= 3)"
    model = head + "return twice(x) if x == 2 else x"
    found = run_case(tmp_path, code, model, Plan(samples=4))
    assert {*found.outcomes} == {"ERROR", "MISMATCH"}


# --- Each run is evidence --------------------------------------------------------------------


@pytest.mark.parametrize("is_saved", [False, True])
def test_a_model_error_only_for_a_smaller_input(tmp_path: Path, is_saved: bool) -> None:
    model = NUMBER + "return x if x != 2 else 1 // 0"
    saved = [Input("a", "f", None, None, CASE, row_with(x=2))] if is_saved else []
    plan = Plan(samples=4)
    found = run_case(tmp_path, NUMBER + "return x + (x >= 3)", model, plan, saved=saved)
    results = {finding.outcome: finding for finding in found.findings}
    assert results.keys() == {"MISMATCH", "MODEL_ERROR"}
    assert results["MISMATCH"].arguments == row_with(x=3)
    assert results["MODEL_ERROR"].arguments == row_with(x=2)
    assert decision(found).action is Action.INVESTIGATE


def test_a_process_that_stops_just_before_the_end_of_the_search(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The failure of the process is known, and then the time is over."""
    now, passed, run = time.monotonic, [0], replay.run_both

    def run_until_the_end(*arguments: Any) -> Any:
        try:
            return run(*arguments)
        except TrialError:
            passed[0] = testing.SEARCH_SECONDS
            raise

    monkeypatch.setattr(time, "monotonic", lambda: now() + passed[0])
    monkeypatch.setattr(testing, "run_both", run_until_the_end)
    code = "import os\n" + NUMBER + "return x + (x >= 3) if x != 2 else os._exit(1)"
    found = run_case(tmp_path, code, NUMBER + "return x", Plan(samples=4))
    assert passed != [0]
    assert found.outcomes == ("MISMATCH", "ERROR")
    assert decision(found).action is Action.HOLD


def test_a_model_error_before_the_code_needs_too_much_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The answer of the model arrives, and then the search ends."""
    monkeypatch.setattr(testing, "SEARCH_SECONDS", 2)
    code = NUMBER + "while x == 2: pass\n    return x + (x >= 3)"
    model = NUMBER + "return x if x != 2 else 1 // 0"
    found = run_case(tmp_path, code, model, Plan(samples=4))
    assert (found.outcomes, found.replay) == (("MISMATCH", "MODEL_ERROR"), "confirmed")
    assert decision(found).action is Action.INVESTIGATE


def test_a_model_error_in_a_run_that_is_not_complete(tmp_path: Path) -> None:
    code = "import os\n" + NUMBER + "return x if x != 1 else os._exit(1)"
    model = NUMBER + "return x if x != 1 else 1 // 0"
    found = run_case(tmp_path, code, model, Plan(samples=4))
    assert (found.outcomes, found.sample) == (("ERROR", "MODEL_ERROR"), None)


def test_a_model_error_only_alone(tmp_path: Path) -> None:
    model = "known = []\n\n\n" + NUMBER + "known.append(x)\n"
    model += "    return x if known != [3] else 1 // 0"
    found = run_case(tmp_path, NUMBER + "return x + (x >= 3)", model, Plan(samples=4))
    unstable, difference, error = found.findings
    assert (found.outcomes, found.replay) == (("MISMATCH", "MODEL_ERROR"), "unstable")
    assert unstable.reason == "the model returns 3, and then it raises ZeroDivisionError"
    assert difference.arguments == row_with(x=408)
    assert (error.arguments, error.model) == (
        row_with(x=3),
        {"raised": "builtins.ZeroDivisionError"},
    )


def test_an_input_that_was_equal_before_the_search(tmp_path: Path) -> None:
    """For -1, the model first agrees with the code. In the search, it does not."""
    model = COUNTER + NUMBER + "n = next_one()\n    return x + (x < -1 or (x == -1 and n < 2))"
    found = run_case(tmp_path, NUMBER + "return x", model, Plan(samples=5))
    assert (found.outcomes, found.replay) == (("MISMATCH",), "unstable")
    assert found.findings[0].arguments == row_with(x=-1)
    assert decision(found).action is Action.INVESTIGATE


def test_a_smaller_input_that_stops_the_process(tmp_path: Path) -> None:
    code = "import os\n" + NUMBER + "return x + (x >= 3) if x != 2 else os._exit(1)"
    found = run_case(tmp_path, code, NUMBER + "return x", Plan(samples=4))
    assert {*found.outcomes} == {"ERROR", "MISMATCH"}
    assert decision(found).action is Action.HOLD


def test_an_input_that_stops_the_process_only_alone(tmp_path: Path) -> None:
    code = "import os\n\nknown = []\n\n\n" + NUMBER + "known.append(x)\n"
    code += "    return x + (x >= 3) if known != [3] else os._exit(1)"
    found = run_case(tmp_path, code, NUMBER + "return x", Plan(samples=4))
    assert {*found.outcomes} == {"ERROR", "MISMATCH"}
    assert found.replay == "unavailable"
    results = {finding.outcome: finding for finding in found.findings}
    assert results["ERROR"].arguments == row_with(x=3)
    assert results["MISMATCH"].arguments != row_with(x=3)


def test_an_answer_after_the_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A process gets complete seconds, so the last one can end too late."""
    now, late, run = time.monotonic, [0], replay.run_twice

    def run_too_long(*arguments: object) -> object:
        found = run(*arguments)  # type: ignore[arg-type]
        late[0] = 30
        return found

    monkeypatch.setattr("time.monotonic", lambda: now() + late[0])
    monkeypatch.setattr(testing, "run_twice", run_too_long)
    found = run_case(tmp_path, NUMBER + "return x", NUMBER + "return x", ONE)
    assert found.outcomes == ("ERROR",)
    assert found.findings[0].reason == "the time of 30 seconds is over"


# --- Values ----------------------------------------------------------------------------------


@pytest.mark.parametrize("types", ["(x: Literal[()]) -> int", "(x: bool) -> Literal[()]"])
def test_a_literal_without_a_value(tmp_path: Path, types: str) -> None:
    function = f"from typing import Literal\ndef f{types}:\n    return 1\n"
    found = run_case(tmp_path, function, function, ONE)
    assert found.outcomes == ("ERROR",)
    assert "`Literal[()]`: this type is not supported" in found.findings[0].reason


def test_a_literal_with_a_part_of_a_character(tmp_path: Path) -> None:
    """JSON would make another text from the two parts."""
    head = "from typing import Literal\ndef f(x: Literal['\\ud83d\\ude00']) -> int:\n    "
    found = run_case(tmp_path, head + "return len(x)", head + "return 1", ONE)
    assert found.outcomes == ("ERROR",)
    assert found.findings[0].reason == "the type of x contains a part of a character"


@pytest.mark.parametrize(
    ("result", "value", "outcome"),
    [
        ("int", "10**650", "TESTED"),
        ("int", "-(10**650)", "TESTED"),
        ("Points", "10**650", "MODEL_ERROR"),
        ("Annotated[int, Le(0)]", "-(10**650)", "TESTED"),
        ("Annotated[int, Ge(0)]", "-(10**650)", "MODEL_ERROR"),
    ],
)
def test_a_very_long_result(tmp_path: Path, result: str, value: str, outcome: str) -> None:
    """The checker cannot read it with this setting of Python."""
    function = f"{TYPES}def f(x: bool) -> {result}:\n    return {value}\n"
    before = sys.get_int_max_str_digits()
    sys.set_int_max_str_digits(640)
    try:
        found = run_case(tmp_path, function, function, ONE)
    finally:
        sys.set_int_max_str_digits(before)
    assert found.outcomes == (outcome,)


def test_a_very_long_text_becomes_simpler() -> None:
    """A copy of a `Literal` can have each length. The simpler texts must not fill the memory."""
    parameters, length, rounds = [Parameter("x", "", "positional_or_keyword", "str")], 50_000, 0
    [parameter] = parameters
    row: Row = (Argument(parameter.name, parameter.kind, "b" * length),)
    while found := [r for r in smaller(row, parameters) if len(str(r[0].value)) > LONGEST]:
        assert len(found) < 1_000
        row, rounds = min(found, key=lambda r: weight(r, parameters)), rounds + 1
    assert row[0].value == "a" * (LONGEST + 1)
    assert rounds < 25


def test_a_very_large_domain(tmp_path: Path) -> None:
    """Python cannot write the number of its values."""
    names = ", ".join(f"x{n}: N" for n in range(8))
    function = f"{TYPES}type N = Annotated[int, Ge(0), Le(10**550)]\ndef f({names}) -> int:\n"
    found = run_case(tmp_path, function + "    return 0", function + "    return 0", ONE)
    assert found.outcomes == ("TESTED",)
    assert json.loads(json.dumps(generated_as_json(found)))["sample"]["domain_size"] is None


def test_the_function_itself_has_limits(tmp_path: Path) -> None:
    """`docs/TESTS.md` has the complete list. A function that it calls has no such limits."""
    code = "from math import isqrt\n    return isqrt(abs(x))\n"
    model = "import math\n" + NUMBER + "return math.isqrt(abs(x))"
    found = run_case(tmp_path, NUMBER + code, model, ONE)
    assert found.findings[0].reason.endswith("this calls a local name")
    code = f"def helper(x):\n    {code}\n\n{NUMBER}return helper(x)"
    assert run_case(tmp_path, code, model, ONE).outcomes == ("TESTED",)
