"""Replay: run both functions with one input. It confirms a difference, but never proves."""

import json
import re
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import asdict, replace
from functools import reduce
from pathlib import Path
from typing import Any

import pytest
from projects import (
    BILLING,
    CASE,
    DEFECT,
    DOCS,
    NOT_READ,
    ORIGIN,
    RUN,
    SAVED,
    VALIDATOR,
    Json,
    edit,
    failed_report,
    outcomes,
    pyfv,
    read,
    replayed,
    report_of,
    write_case,
)

from pyfv import gate, inputs, plain
from pyfv import replay as module
from pyfv.config import Case
from pyfv.inputs import Input, InputError, Source, key_of, save
from pyfv.outcome import check_outcome, is_comparable, is_different, shown
from pyfv.plain import OutcomeError, raised, returned
from pyfv.proving import Report
from pyfv.replay import (
    Answer,
    Item,
    Outcome,
    Replay,
    Runs,
    TrialError,
    facts_in,
    judge,
    read_answer,
    read_trial,
    replay,
)
from pyfv.reports import Proof
from pyfv.snapshot import Tree, fingerprint
from pyfv.witness import Argument, Parameter
from pyfv.worker import Identity, run

# --- From a failed proof to a regression -------------------------------------------------------


def test_the_billing_defect(failed: Path) -> None:
    """Confirm the difference, save its input, repair the code, use the input again, and prove."""
    report = report_of(failed, *BILLING, "--replay", "report.json", "--save", "saved")
    found = replayed(report)
    [item] = found["inputs"]
    price, paid = (int(argument["value"]) for argument in item["arguments"])
    assert (found["summary"], found["confirmation"]) == ("DIFFERENT RESULTS", "confirmed")
    assert (item["outcome"], item["confirms_goal"]) == ("different", True)
    assert item["model"] == {"returned": {"type": "int", "value": str(price - paid)}}
    assert item["code"] == {"returned": {"type": "int", "value": str(price)}}
    assert (report["exit_code"], report["next_action"]) == (1, "investigate")

    [file] = (failed.parent / "saved").iterdir()
    saved = json.loads(file.read_text())
    SAVED.validate(saved)
    assert item["saved_as"] == f"saved/{file.name}"
    assert saved["specification"] == report["subjects"][0]["fingerprints"]["specification"]
    [origin] = saved["origin"]["reports"]
    assert origin["goals"] == ["result equals the model"]
    again = report_of(failed, *BILLING, "--replay", "saved", "--save", "saved")
    assert outcomes(again) == ["different"]
    assert replayed(again)["confirmation"] == "unavailable", "this names no goal of a report"
    assert [each.name for each in (failed.parent / "saved").iterdir()] == [file.name]

    edit(failed / "shop/billing.py", "price if", "price - paid if")
    for source in ("saved", f"saved/{file.name}", "report.json"):
        report = report_of(failed, *BILLING, "--replay", source)
        assert (outcomes(report), replayed(report)["confirmation"]) == (["equal"], "none")
        assert (report["exit_code"], report["next_action"]) == (0, "run_full")
    text = pyfv(failed, *BILLING, "--replay", "saved").stdout
    assert "This is not a proof" in text
    assert "PROVED" not in text
    assert "billing: PROVED" in pyfv(failed, *BILLING).stdout


def test_the_text_form(failed: Path) -> None:
    text = pyfv(failed, *BILLING, "--replay", "report.json", "--save", "saved").stdout
    [file] = (failed.parent / "saved").iterdir()
    [(price, paid)] = re.findall(r"price=(\d+), paid=(\d+)", text)
    assert text == (
        "billing: DIFFERENT RESULTS (0/1 inputs are equal)\n"
        f"  different: price={price}, paid={paid} (result equals the model)\n"
        f"    the model returns {int(price) - int(paid)}, and the code returns {price}\n"
        f"    saved in saved/{file.name}\n"
        "  This is not a proof. Run the check again without --replay.\n"
    )


def test_a_name_that_imitates_a_result(tmp_path: Path) -> None:
    """A project can give any name to a class, and a file can contain any name of a goal."""
    name = "E\\nf: PROVED (1/1 goals)\\n\\x1b[2J\\u2028é"
    code = f"def f(x: int) -> int:\n    raise type('{name}', (Exception,), {{}})\n"
    project = write_case(tmp_path / "project", code, MODEL)
    specification = report_of(project)["subjects"][0]["fingerprints"]["specification"]
    save(tmp_path / "saved", {}, "f", specification, [NUMBER], ONE, ORIGIN)
    text = pyfv(project, "--only", "f", "--replay", "saved").stdout
    lines = text.splitlines()
    assert lines[0] == "f: DIFFERENT RESULTS (0/1 inputs are equal)"
    assert all(line.startswith("  ") for line in lines[1:])
    assert lines[2].endswith(f"the code raises implementation.{name}")


def test_a_repair_for_only_one_input(failed: Path) -> None:
    """The saved input passes, so only the proof can find the other inputs."""
    pyfv(failed, *BILLING, "--replay", "report.json", "--save", "saved")
    [file] = (failed.parent / "saved").iterdir()
    price, paid = (int(item["value"]) for item in json.loads(file.read_text())["arguments"])
    special = f"{price - paid} if price == {price} and paid == {paid} else price if"
    edit(failed / "shop/billing.py", "price if", special)
    assert report_of(failed, *BILLING, "--replay", "saved")["exit_code"] == 0
    assert "billing: FAILED" in pyfv(failed, *BILLING).stdout


def test_a_changed_model(failed: Path) -> None:
    pyfv(failed, *BILLING, "--replay", "report.json", "--save", "saved")
    model = failed / "models/billing.py"
    model.write_text(f"# Only a comment\n{model.read_text()}")
    assert outcomes(report_of(failed, *BILLING, "--replay", "saved")) == ["different"]
    edit(model, "max(price - paid, 0)", "max(0, price - paid)")
    for source in ("saved", "report.json"):
        report = report_of(failed, *BILLING, "--replay", source)
        [item] = replayed(report)["inputs"]
        assert (item["outcome"], item["model"], item["code"]) == ("stale", None, None)
        assert [issue["code"] for issue in report["issues"]] == ["incomplete_replay"]
        assert (report["exit_code"], report["next_action"]) == (2, "hold")


def test_a_check_runs_no_function(tmp_path: Path) -> None:
    """Only the option runs the function. Its file shows this."""
    code = "def f(x: int) -> int:\n    open('it_ran', 'w')\n    return x + 1\n"
    project = write_case(tmp_path / "project", code, MODEL)
    for options in ([], ["--format", "json"], ["--only", "f"]):
        assert pyfv(project, *options).returncode == 1
    assert not (tmp_path / "it_ran").exists()
    hashes = report_of(project)["subjects"][0]["fingerprints"]
    save(tmp_path / "saved", {}, "f", hashes["specification"], [NUMBER], ONE, ORIGIN)
    assert outcomes(report_of(project, "--only", "f", "--replay", "saved")) == ["different"]
    assert (tmp_path / "it_ran").exists()


@pytest.mark.parametrize(
    ("options", "message"),
    [
        (["--replay", "report.json"], "needs --only NAME"),
        ([*BILLING, "--replay", "report.json", "--tla"], "without --tla and --base"),
        ([*BILLING, "--replay", "report.json", "--base", ""], "without --tla and --base"),
        ([*BILLING, "--replay", "report.json", "--accept-model-changes"], "is not a check"),
        ([*BILLING, "--save", "saved"], "--save needs --replay"),
        ([*BILLING, "--replay", ""], "need a path"),
    ],
)
def test_wrong_options(project: Path, options: list[str], message: str) -> None:
    run = pyfv(project, *options)
    assert (run.returncode, run.stdout) == (2, "")
    assert message in run.stderr


@pytest.mark.parametrize(
    ("options", "code"),
    [
        (["--only", "job_queue", "--replay", "report.json"], "no_match"),
        (["--only", "nope", "--replay", "report.json"], "no_match"),
        (["--only", "job", "--replay", "report.json"], "nothing_checked"),
        ([*BILLING, "--replay", "missing.json"], "invalid_input"),
        ([*BILLING, "--replay", "examples/pyproject.toml"], "invalid_input"),
        ([*BILLING, "--replay", "report.json", "--save", "report.json"], "not_saved"),
    ],
)
def test_a_problem_is_an_issue(failed: Path, options: list[str], code: str) -> None:
    report = report_of(failed, *options)
    assert [issue["code"] for issue in report["issues"]] == [code]
    assert (report["exit_code"], report["next_action"], report["scope"]) == (2, "hold", "replay")


def test_a_model_that_uses_the_code(project: Path) -> None:
    edit(project / "pyproject.toml", '"models.billing:', '"shop.again:')
    (project / "shop/again.py").write_text("from shop.billing import additional_charge\n")
    save(project.parent / "saved", {}, "billing", "0" * 64, [], ONE, ORIGIN)
    report = report_of(project, *BILLING, "--replay", "saved")
    assert [issue["code"] for issue in report["issues"]] == ["not_independent"]


def test_the_guide(project: Path) -> None:
    """The guide and the example files show the real output for `failed.json`."""
    DEFECT(project)
    examples = {
        name: json.loads((DOCS / f"reports/{name}.json").read_text())
        for name in ("replay", "input")
    }
    shutil.copy(DOCS / "reports/failed.json", project.parent / "failed.json")
    shutil.copy(DOCS / "reports/failed.json", project.parent / "report.json")
    blocks = re.findall(r"```text\n(.*?)```", (DOCS / "REPLAY.md").read_text(), re.DOTALL)
    first = pyfv(project, *BILLING, "--replay", "report.json", "--save", "regressions").stdout
    [file] = (project.parent / "regressions").iterdir()
    saved = json.loads(file.read_text())
    report = report_of(project, *BILLING, "--replay", "failed.json", "--save", "regressions")
    edit(project / "shop/billing.py", "price if", "price - paid if")
    second = pyfv(project, *BILLING, "--replay", "regressions").stdout
    assert [first, second] == blocks

    SAVED.validate(examples["input"])
    VALIDATOR.validate(examples["replay"])
    report["run"]["versions"] = examples["replay"]["run"]["versions"]
    saved["origin"]["python"] = examples["input"]["origin"]["python"]
    assert (report, saved) == (examples["replay"], examples["input"])


# --- What the functions do ---------------------------------------------------------------------


MODEL = "def f(x: int) -> int:\n    return x\n"
CODE = "def f(x: int) -> int:\n    return {}\n"
NUMBER = {"name": "x", "kind": "positional_or_keyword", "type": "int", "value": "1"}
X_IS_1 = Argument("x", "positional_or_keyword", 1)
ONE = {"returned": {"type": "int", "value": "1"}}


X = Parameter("x", "x", "positional_or_keyword", "int")
HASH = "0" * 64


def run_code(
    folder: Path, code: str, model: str = MODEL, *, seconds: int = 20, **others: str
) -> Item:
    """Run both functions with `x = 1`, also if py-fv cannot translate them."""
    project = write_case(folder.resolve(), code, model)
    files = {}
    for name, text in others.items():
        (project / f"{name}.py").write_text(text)
    for name in ("implementation", "reference", *others):
        file = project / f"{name}.py"
        files[name] = str(file), fingerprint(file.read_bytes(), is_python=True)
    tree = Tree(project, project, frozenset(), (str(project), *sys.path), project)
    given = Input("file", "f", HASH, None, CASE, (X_IS_1,), goal="a goal")
    case = Case("implementation:f", "reference:f")
    functions = {f"{name}:f": (file, "f") for name, (file, _) in files.items()}
    identity = Identity(HASH, None, (X,), files, functions)
    [item] = replay(tree, case, identity, [given], seconds=seconds)
    return item


@pytest.mark.parametrize(
    ("body", "expected", "text"),
    [
        ("    return x\n", "equal", "returns 1"),
        ("    return x + 1\n", "different", "returns 2"),
        ("    return x == 1\n", "different", "returns True"),
        ("    return x / 1\n", "different", "returns a value of the type float"),
        ("    pass\n", "different", "returns a value of the type NoneType"),
        ("    raise KeyError(x)\n", "different", "raises KeyError"),
        ("    raise SystemExit(0)\n", "different", "raises SystemExit"),
        ("    return f(x)\n", "different", "raises RecursionError"),
        ("    return hash('a')\n", "unstable", ""),
        ("    return __import__('os').getpid()\n", "unstable", ""),
        ("    __import__('os')._exit(0)\n", "failed", "the exit code 0"),
        ("    __import__('os').abort()\n", "failed", "the exit code -6"),
        ("    return bytearray(10**12)[0]\n", "failed", "more memory or output"),
        ("    while True:\n        print('x' * 10**6)\n", "failed", "more memory or output"),
        ("    return 10**5000\n", "failed", "4300 digits"),
        ("    return 'a' * 10**7\n", "failed", "too long"),
        ("    yield x\n", "failed", "generator"),
        ("    __import__('os').fork()\n    return x\n", "equal", "returns 1"),
        (  # the second process must not write an answer, so it stops with the exit code 1
            "    child = __import__('os').fork()\n"
            "    return __import__('os').waitpid(child, 0)[1] >> 8 if child else x\n",
            "equal",
            "returns 1",
        ),
        ("    from math import gcd\n    return gcd(x, x)\n", "failed", "a local name"),
    ],
)
def test_what_the_code_does(tmp_path: Path, body: str, expected: str, text: str) -> None:
    item = run_code(tmp_path / "project", f"def f(x: int) -> int:\n{body}")
    assert item.outcome == expected
    assert text in (shown(item.code) if item.code else item.reason or "")
    assert not item.confirms_goal, "the report named no program"


def test_the_limits_of_a_process(tmp_path: Path) -> None:
    names = ["RLIMIT_CPU", "RLIMIT_FSIZE", *(["RLIMIT_AS"] if sys.platform == "linux" else [])]
    code = (
        "import resource\n\n\ndef f(x: int) -> int:\n"
        f"    limits = [resource.getrlimit(getattr(resource, name)) for name in {names}]\n"
        "    return x if all(0 < most < 2**33 for limit in limits for most in limit) else 0\n"
    )
    assert run_code(tmp_path / "project", code).outcome is Outcome.EQUAL


def test_the_output_of_a_function(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A person sees the output and the error of the first run. The second one is the same."""
    body = "    print('to stdout')\n    raise KeyError('a reason')\n"
    item = run_code(tmp_path / "project", f"def f(x: int) -> int:\n{body}")
    assert (item.outcome, item.code) == (Outcome.DIFFERENT, ERROR)
    output = capsys.readouterr()
    assert output.out == ""
    assert [output.err.count(text) for text in ("to stdout\n", "KeyError: 'a reason'")] == [1, 1]


@pytest.mark.parametrize(
    ("body", "expected", "reason"),
    [
        ("    assert x > 1\n    return x\n", "model error", "the model raises AssertionError"),
        ("    return None\n", "model error", "the type NoneType"),
        ("    return hash('a')\n", "unstable", "the model returns"),
        ("    __import__('os')._exit(3)\n", "failed", "the model: its process stops"),
    ],
)
def test_what_the_model_does(tmp_path: Path, body: str, expected: str, reason: str) -> None:
    """Nobody can blame the code if the model has a problem. The code here does the same."""
    text = f"def f(x: int) -> int:\n{body}"
    item = run_code(tmp_path / "project", text, text)
    assert item.outcome == expected
    assert reason in (item.reason or "")


def test_a_function_that_does_not_stop(tmp_path: Path) -> None:
    """The time limit also stops the programs that the function started."""
    start = "    import subprocess, sys\n    subprocess.Popen([sys.executable, '-c', PROGRAM])\n"
    program = "PROGRAM = '''{}'''\n"
    write = "import time\nwhile True:\n    open('alive', 'a').write('x')\n    time.sleep(0.05)\n"
    code = program.format(write) + "def f(x: int) -> int:\n" + start
    ends = (("    while True: pass\n", 5, "failed"), ("    return x\n", 30, "equal"))
    for end, seconds, expected in ends:
        folder = tmp_path / expected
        item = run_code(folder, code + "    __import__('time').sleep(1)\n" + end, seconds=seconds)
        assert item.outcome == expected
        assert expected == "equal" or item.reason == "the code: no answer after 5 seconds"
        size = (folder / "alive").stat().st_size
        time.sleep(0.5)
        assert (folder / "alive").stat().st_size == size > 0, "the program continues to run"


def test_a_stopped_checker_stops_the_function(tmp_path: Path) -> None:
    code = "def f(x: int) -> int:\n    while True: open('alive', 'a').write('x')\n"
    project = write_case(tmp_path / "project", code, MODEL)
    hashes = report_of(project)["subjects"][0]["fingerprints"]
    save(tmp_path / "saved", {}, "f", hashes["specification"], [NUMBER], ONE, ORIGIN)
    command = [sys.executable, "-m", "pyfv.cli", "project", "--only", "f", "--replay", "saved"]
    checker = subprocess.Popen(command, cwd=tmp_path, stderr=subprocess.DEVNULL)
    file = tmp_path / "alive"
    end = time.monotonic() + 20
    while not file.exists() and time.monotonic() < end:
        time.sleep(0.05)
    checker.send_signal(signal.SIGTERM)
    assert checker.wait(20) == 128 + signal.SIGTERM
    size = file.stat().st_size
    time.sleep(0.5)
    assert file.stat().st_size == size > 0


def test_each_run_has_a_new_process(tmp_path: Path) -> None:
    """The first run cannot change the second one."""
    code = (
        "CALLS = []\n\ndef f(x: int) -> int:\n    CALLS.append(x)\n"
        "    return x if len(CALLS) == 1 else 0\n"
    )
    assert run_code(tmp_path / "project", code).outcome is Outcome.EQUAL


@pytest.mark.parametrize("word", ["", "not "])
def test_code_that_looks_for_the_module_of_the_model(tmp_path: Path, word: str) -> None:
    """Only one of the two runs imports this module."""
    test = f"{word}'reference' in sys.modules"
    code = "import sys\n\n" + CODE.format(f"x if {test} else 0")
    item = run_code(tmp_path / "project", code)
    assert item.outcome is Outcome.UNSTABLE


def test_code_that_py_fv_cannot_translate(tmp_path: Path) -> None:
    """A repair can use a part of Python that has no file and no translation. It can run."""
    code = "from math import gcd\n\n\ndef f(x: int) -> int:\n    return gcd(x, x)\n"
    project = write_case(tmp_path / "project", code, MODEL)
    before = report_of(project)["subjects"][0]
    assert before["methods"]["prove"]["summary"] == "NOT TRANSLATABLE"
    specification = before["fingerprints"]["specification"]
    save(tmp_path / "saved", {}, "f", specification, [NUMBER], ONE, ORIGIN)
    assert outcomes(report_of(project, "--only", "f", "--replay", "saved")) == ["equal"]


def test_code_with_a_missing_import(tmp_path: Path) -> None:
    """py-fv itself loads `urllib.parse`. In production, the code must do this itself."""
    code = "import urllib\n\n\ndef f(x: int) -> int:\n    return x if urllib.parse else 0\n"
    item = run_code(tmp_path / "project", code)
    reason = "the code raises AttributeError, and then it returns 1"
    assert (item.outcome, item.reason) == ("unstable", reason)
    item = run_code(tmp_path / "next", code.replace("import urllib", "import urllib.parse"))
    assert item.outcome == "equal"


WITHOUT_PARSE = "import importlib, records, urllib\n\n\ndef f(x: int) -> records.Result:\n"
RESULT = (
    "from dataclasses import dataclass\n\n\n@dataclass(frozen=True)\nclass Result:\n    x: int\n"
)


@pytest.mark.parametrize("condition", ["not hasattr(urllib, 'parse')", "hasattr(urllib, 'parse')"])
def test_a_class_that_is_not_always_the_same(tmp_path: Path, condition: str) -> None:
    """In only one process, the code makes the class again. Then nothing is equal to its records."""
    code = f"    if {condition}:\n        importlib.reload(records)\n    return records.Result(x)\n"
    model = "from records import Result\n\n\ndef f(x: int) -> Result:\n    return Result(x)\n"
    item = run_code(tmp_path / "project", WITHOUT_PARSE + code, model, records=RESULT)
    assert item.outcome == "failed"
    assert "it is not certain that both functions use the same records.Result" in str(item.reason)


@pytest.mark.parametrize("fallback", ["reference.f(x)", "0"])
def test_code_that_calls_the_model_only_in_production(tmp_path: Path, fallback: str) -> None:
    code = "import urllib\n\n\ndef f(x: int) -> int:\n    import reference\n    try:\n"
    code += "        return x if urllib.parse else 0\n    except AttributeError:\n"
    code += f"        return {fallback}\n"
    item = run_code(tmp_path / "project", code)
    is_independent = fallback == "0"
    assert item.outcome == ("unstable" if is_independent else "failed")
    assert ("it uses the other function" in str(item.reason)) is not is_independent


@pytest.mark.parametrize(
    ("frames", "model", "expected"),
    [
        (sys.getrecursionlimit() - 5, "0", "unstable"),  # in a small program, this is a difference
        (sys.getrecursionlimit() - 5, "1", "unstable"),
        (sys.getrecursionlimit() - 60, "1", "unstable"),  # other functions can call this one
        (sys.getrecursionlimit() - 200, "1", "equal"),
        (sys.getrecursionlimit() * 2, "0", "equal"),
    ],
)
def test_the_recursion_limit(tmp_path: Path, frames: int, model: str, expected: str) -> None:
    code = "def g(n):\n    return g(n - 1) if n else 1\n\n\ndef f(x: int) -> int:\n    try:\n"
    code += f"        return g({frames})\n    except RecursionError:\n        return 0\n"
    assert run_code(tmp_path / "project", code, CODE.format(model)).outcome == expected


def test_a_thread_without_an_end(tmp_path: Path) -> None:
    start = "import threading, time\nthreading.Thread(target=time.sleep, args=(60,)).start()\n"
    assert run_code(tmp_path / "project", start + CODE.format("x"), seconds=10).outcome == "equal"


def test_a_module_that_needs_pyfv(tmp_path: Path) -> None:
    code = "import sys\n\nif 'pyfv' not in sys.modules:\n    raise ImportError('alone')\n\n\n"
    item = run_code(tmp_path / "project", code + CODE.format("x"))
    reason = "the code: Cannot import implementation: ImportError: alone"
    assert (item.outcome, item.reason) == ("failed", reason)


@pytest.mark.parametrize(
    "start",
    [
        "import warnings\nwarnings.simplefilter('error')",
        "import sys\nsys.setrecursionlimit(60)",
        "import sys\nsys.path.append('/no/folder')",
        "import sys\nsys.pycache_prefix = '/no/folder'",
        "import os\nos.chdir('/')",
        # A hook that does not permit other modules. Some tools change each module in this way.
        "import sys\nclass Hook:\n    @staticmethod\n    def find_spec(name, *_):"
        "\n        assert name in ('implementation', 'reference')\nsys.meta_path.insert(0, Hook)",
        "import sys\nsys.stdout = sys.stderr = None",
    ],
)
def test_a_program_that_changes_python(tmp_path: Path, start: str) -> None:
    """py-fv starts after the last call. It must still work."""
    assert run_code(tmp_path / "project", f"{start}\n\n\n{CODE.format('x')}").outcome == "equal"


def test_an_import_hook(tmp_path: Path) -> None:
    """Each environment of `uv` and `virtualenv` has one. py-fv must not stop because of it."""
    code = (
        "import sys\n\n\nclass Finder:\n    @staticmethod\n"
        "    def find_spec(name, path=None, target=None):\n        return None\n\n\n"
        "sys.meta_path.insert(0, Finder)\n\n\n"
    )
    item = run_code(tmp_path / "project", code + CODE.format("x"))
    assert (item.outcome, item.reason) == ("equal", None)


def test_another_file_than_the_checked_one(tmp_path: Path) -> None:
    """The file can change between the check of the input and the run."""
    project = write_case(tmp_path.resolve(), CODE.format("x"), MODEL)
    tree = Tree(project, project, frozenset(), (str(project), *sys.path), project)
    case = Case("implementation:f", "reference:f")
    identity = run(tree, {"f": case}, {}, compare=False).identities["f"]
    assert identity.specification
    given = Input("file", "f", identity.specification, None, CASE, (X_IS_1,))
    write_case(project, CODE.format("x + 1"), MODEL)
    [item] = replay(tree, case, identity, [given])
    assert item.outcome is Outcome.FAILED
    assert item.reason == "the code: implementation is not the file that py-fv checked"


def test_a_helper_that_is_not_the_checked_one(tmp_path: Path) -> None:
    """The input is valid, but a file of the code changes before the run."""
    code = "from helper import more\n\n\ndef f(x: int) -> int:\n    return more(x)\n"
    helper = "def more(x: int) -> int:\n    return x\n"
    project = write_case(tmp_path.resolve(), code, MODEL)
    (project / "helper.py").write_text(helper)
    tree = Tree(project, project, frozenset(), (str(project), *sys.path), project)
    case = Case("implementation:f", "reference:f")
    identity = run(tree, {"f": case}, {}, compare=False).identities["f"]
    given = Input("file", "f", identity.specification, None, CASE, (X_IS_1,))
    assert [item.outcome for item in replay(tree, case, identity, [given])] == ["equal"]
    (project / "helper.py").write_text(helper.replace("return x", "return x + 1"))
    [item] = replay(tree, case, identity, [given])
    assert item.reason == "the code: helper is not the file that py-fv checked"


def test_an_installed_copy(tmp_path: Path) -> None:
    """The installed version of the code can be old. The command must not run it."""
    project = write_case(tmp_path.resolve() / "project", CODE.format("x"), MODEL)
    site = tmp_path.resolve() / "site-packages"
    (site / "impl-1.dist-info").mkdir(parents=True)
    (site / "impl-1.dist-info/METADATA").write_text("Name: impl\nVersion: 1\n")
    (site / "impl-1.dist-info/RECORD").write_text("implementation.py,,\n")
    (project / "implementation.py").rename(site / "implementation.py")
    tree = Tree(project, project, frozenset(), (str(project), str(site), *sys.path), project)
    case = Case("implementation:f", "reference:f")
    identity = run(tree, {"f": case}, {}, compare=False).identities["f"]
    [item] = replay(
        tree, case, identity, [Input("file", "f", identity.specification, None, CASE, (X_IS_1,))]
    )
    assert item.outcome is Outcome.FAILED
    assert "comes from an installed package" in (item.reason or "")


@pytest.mark.parametrize("way", NOT_READ)
def test_a_refused_function_does_not_run(tmp_path: Path, way: str) -> None:
    """py-fv cannot read it, so its result has no meaning. Then it must not have an effect."""
    project = write_case(tmp_path.resolve(), NOT_READ[way], MODEL)
    tree = Tree(project, project, frozenset(), (str(project), *sys.path), project)
    case = Case("implementation:f", "reference:f")
    identity = run(tree, {"f": case}, {}, compare=False).identities["f"]
    given = Input("file", "f", identity.specification, None, CASE, (X_IS_1,), goal="a goal")
    [item] = replay(tree, case, identity, [given])
    assert item.outcome is Outcome.FAILED
    assert (item.reason or "").startswith("the code: ")
    assert not (project / "runs").exists()


@pytest.mark.parametrize(("status", "expected"), [(0, "equal"), (3, "failed")])
def test_a_process_that_stops_after_its_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: int, expected: str
) -> None:
    program = (
        "import json, marshal, pickle, sys\n"
        "trial = pickle.loads(marshal.load(open(sys.argv[1], 'rb'))['content'])\n"
        f"answer = {{'trial': trial.number, 'outcomes': [{ONE}], 'used': {{}}}}\n"
        "json.dump(answer, open(sys.argv[2], 'w'))\n"
        f"sys.exit({status})\n"
    )
    (tmp_path / "program.py").write_text(program)
    monkeypatch.setattr(plain, "__file__", str(tmp_path / "program.py"))
    monkeypatch.setenv("PYTHONPATH", str(Path(module.__file__).parents[1]))
    tree = Tree(Path(), Path(), frozenset(), (), Path())
    given = Input("file", "f", HASH, None, CASE, (X_IS_1,))
    [item] = replay(tree, Case("a:f", "b:f"), Identity(HASH, None, (X,)), [given])
    assert item.outcome == expected


def test_equal_arguments_run_only_once(tmp_path: Path) -> None:
    """Two goals can have the same input. More runs only cause more side effects."""
    code = "def f(x: int) -> int:\n    open('runs', 'a').write('x')\n    return x + 1\n"
    project = write_case(tmp_path.resolve(), code, MODEL)
    files = {
        name: (
            str(project / f"{name}.py"),
            fingerprint((project / f"{name}.py").read_bytes(), is_python=True),
        )
        for name in ("implementation", "reference")
    }
    tree = Tree(project, project, frozenset(), (str(project), *sys.path), project)
    given = [
        Input("file", "f", HASH, HASH, CASE, (X_IS_1,), goal=goal) for goal in ("first", "second")
    ]
    identity = Identity(HASH, HASH, (X,), files)
    items = replay(tree, Case("implementation:f", "reference:f"), identity, given)
    assert [(item.outcome, item.confirms_goal) for item in items] == [("different", True)] * 2
    assert (project / "runs").read_text() == "xx", "the code runs two times"
    sources = [source("file", OLD), source("another file", OLD)]
    items = module.save_differences(tmp_path / "saved", {}, CASE, identity, items, sources)
    [file] = (tmp_path / "saved").iterdir()
    assert [item.saved_as for item in items] == [str(file)] * 2
    origin = json.loads(file.read_text())["origin"]
    assert origin["reports"] == [{"sha256": HASH, "program": OLD, "goals": ["first", "second"]}]
    assert origin["program"] == HASH


# --- Each goal alone ---------------------------------------------------------------------------


RECORD = """from dataclasses import dataclass


@dataclass(frozen=True)
class Bill:
    price: int
    tax: int
"""
BILL = "from bills import Bill\n\n\ndef f(x: int, y: int) -> Bill:\n    return Bill({}, {})\n"


def test_a_goal_about_one_field(tmp_path: Path) -> None:
    """A confirmed difference in one field says nothing about the other field."""
    project = write_case(tmp_path / "project", BILL.format("x + 1", "y"), BILL.format("x", "y"))
    (project / "bills.py").write_text(RECORD)
    [subject] = failed_report(project)["subjects"]
    paths = {g["name"]: g["result_path"] for g in subject["methods"]["prove"]["goals"]}
    assert paths == {"result.price equals the model": ["price"]} | {
        "result.tax equals the model": ["tax"]
    }
    report = report_of(project, "--only", "f", "--replay", "report.json", "--save", "saved")
    [item] = replayed(report)["inputs"]
    assert (item["goal"], item["confirms_goal"]) == ("result.price equals the model", True)
    assert item["model"]["returned"]["class"] == "bills.Bill"
    # Somebody changes the report: the solver says that the other field is different.
    wrong = json.loads((tmp_path / "report.json").read_text())
    for goal in wrong["subjects"][0]["methods"]["prove"]["goals"]:
        goal |= {"name": "result.tax equals the model", "result_path": ["tax"]}
    (tmp_path / "wrong.json").write_text(json.dumps(wrong))
    [issue] = report_of(project, "--only", "f", "--replay", "wrong.json")["issues"]
    assert issue["code"] == "invalid_input"
    write_case(project, BILL.format("x + 1", "y + 0"), BILL.format("x", "y"))  # another program
    [item] = replayed(report_of(project, "--only", "f", "--replay", "wrong.json"))["inputs"]
    assert (item["outcome"], item["confirms_goal"]) == ("different", False)
    assert "another part of the result" in item["reason"]


def test_a_goal_that_no_result_can_confirm(tmp_path: Path) -> None:
    """Both goals fail for the same input. Only one of them is about the result."""
    head = "from typing import Annotated\nfrom annotated_types import Ge\n"
    helper = "def helper(x: Annotated[int, Ge(1)]) -> int:\n    return x\n"
    text = "def f(x: Annotated[int, Ge(0)]) -> int:\n    return {}\n"
    code = head + helper + text.format("helper(x) + 1 if x == 0 else x")
    project = write_case(tmp_path / "project", code, head + text.format("x"))
    failed_report(project)
    report = report_of(project, "--only", "f", "--replay", "report.json")
    found = {item["goal"]: item for item in replayed(report)["inputs"]}
    assert {name: item["outcome"] for name, item in found.items()} == {
        "helper(x) type": "no input",
        "result equals the model": "different",
    }
    assert found["helper(x) type"]["reason"] == "the goal is not about the results"
    assert replayed(report)["confirmation"] == "unavailable"
    assert report["exit_code"] == 1


def test_a_loop_has_no_input(tmp_path: Path) -> None:
    loop = "def f(xs: tuple[int, ...]) -> int:\n    n = 0\n    for x in xs:\n        n = {}\n"
    texts = [f"{loop.format(step)}    return n\n" for step in ("n + x + 1", "n + x")]
    project = write_case(tmp_path / "project", *texts)
    failed_report(project)
    report = report_of(project, "--only", "f", "--replay", "report.json")
    assert set(outcomes(report)) == {"no input"}
    assert (replayed(report)["confirmation"], report["exit_code"]) == ("unavailable", 1)


TWO = {"returned": {"type": "int", "value": "2"}}
NONE = {"returned": {"type": "other", "class": "builtins.NoneType"}}
ERROR = {"raised": "builtins.KeyError"}


@pytest.mark.parametrize(
    ("model", "code", "given", "expected", "confirms"),
    [
        (ONE, TWO, {}, "different", True),
        (ONE, TWO, {"program": "f" * 64}, "different", False),  # the code changed since then
        (ONE, TWO, {"program": None}, "different", False),
        (ONE, TWO, {"goal": None, "expected": ONE}, "different", False),
        (ONE, ERROR, {}, "different", True),
        (ONE, NONE, {}, "different", True),
        (ONE, ONE, {"program": "f" * 64}, "equal", False),
        (ONE, ONE, {}, "contradiction", False),
        (ONE, ONE, {"goal": None, "expected": ONE}, "contradiction", False),
        (ONE, ONE, {"goal": None, "expected": TWO, "program": None}, "unstable", False),
        (ERROR, ERROR, {}, "model error", False),
        (NONE, NONE, {}, "model error", False),
        (NONE, ONE, {}, "model error", False),
    ],
)
def test_the_decision_about_one_input(
    model: Json, code: Json, given: Json, expected: str, confirms: bool
) -> None:
    source = replace(Input("file", "f", HASH, HASH, CASE, (), goal="a goal"), **given)
    identity = Identity(HASH, HASH)
    item = judge(source, (), Runs(model, code), identity, facts_in([source], [], identity))
    assert (item.outcome, item.confirms_goal) == (expected, confirms)


def items(*found: str) -> tuple[Item, ...]:
    """Make items. `confirmed` is a difference that confirms its goal."""
    given = Input("file", "f", HASH, HASH, CASE, goal="a goal")
    return tuple(
        Item(given, Outcome.DIFFERENT, confirms_goal=True)
        if name == "confirmed"
        else Item(given, Outcome(name))
        for name in found
    )


@pytest.mark.parametrize(
    ("found", "confirmation", "summary"),
    [
        (["confirmed", "confirmed"], "confirmed", "DIFFERENT RESULTS"),
        (["confirmed", "different"], "unavailable", "DIFFERENT RESULTS"),
        (["confirmed", "no input"], "unavailable", "DIFFERENT RESULTS"),
        (["confirmed", "equal"], "unavailable", "DIFFERENT RESULTS"),
        (["confirmed", "stale"], "unavailable", "DIFFERENT RESULTS"),
        (["confirmed", "failed"], "unavailable", "DIFFERENT RESULTS"),
        (["confirmed", "model error"], "unavailable", "DIFFERENT RESULTS"),
        (["confirmed", "unstable"], "unstable", "DIFFERENT RESULTS"),
        (["equal", "contradiction"], "unstable", "NO CONCLUSION"),
        (["equal", "no input"], "unavailable", "NO CONCLUSION"),
        (["equal", "equal"], "none", "SAME RESULTS"),
    ],
)
def test_one_confirmed_goal_is_not_enough(
    found: list[str], confirmation: str, summary: str
) -> None:
    result = Replay(items(*found))
    assert (result.confirmation, result.summary) == (confirmation, summary)
    assert result.ok is (summary == "SAME RESULTS")
    proof = gate.Obligation("project", "case", "f", "prove")
    evidence = [gate.Evidence(proof, ("REFUTED",))]
    facts = gate.Facts([proof], evidence, "valid", "unchanged", "none", result.confirmation)
    assert (gate.decide(facts).action == "repair") is (confirmation == "confirmed")


def test_no_inputs_are_not_a_success() -> None:
    assert not Replay(()).ok


OLD = "1" * 64  # the hash of another program


def source(file: str, program: str) -> Source:
    return Source(file, HASH, Proof("f", CASE, Report(()), program=program))


def test_only_a_new_difference_is_saved(tmp_path: Path) -> None:
    folder, identity = tmp_path / "saved", Identity(HASH, HASH)
    sources = [source("file", OLD)]
    given = Input("file", "f", HASH, HASH, CASE, goal="a goal")
    argument = Argument("x", "positional_or_keyword", 1)
    without_goal = replace(given, goal=None, expected=ONE)
    for origin, outcome in (
        (without_goal, Outcome.DIFFERENT),
        *((given, outcome) for outcome in Outcome if outcome is not Outcome.DIFFERENT),
    ):
        item = Item(origin, outcome, None, (argument,), ONE, TWO)
        assert module.save_differences(folder, {}, CASE, identity, [item], sources) == [item]
    assert not folder.exists()
    # Another goal has the same arguments, but this input does not show its failure.
    different = Item(given, Outcome.DIFFERENT, None, (argument,), ONE, TWO)
    other = replace(different, input=replace(given, goal="other"), outcome=Outcome.CONTRADICTION)
    first, second = module.save_differences(folder, {}, CASE, identity, [different, other], sources)
    assert first.saved_as is not None
    assert second.saved_as is None
    saved = json.loads(Path(first.saved_as).read_text())["origin"]
    assert saved["reports"] == [{"sha256": HASH, "program": OLD, "goals": ["a goal"]}]


def test_an_input_without_a_known_model() -> None:
    """Two unknown hashes are not equal hashes."""
    given = Input("file", "f", None, None, CASE, (X_IS_1,))
    item = module.prepare(given, Identity(None, None, (X,)))
    assert isinstance(item, Item)
    assert item.outcome is Outcome.STALE


# --- Nothing in a file is trusted --------------------------------------------------------------


def saved_input(**changes: Any) -> Json:
    origin = {"references": asdict(CASE), "program": HASH}
    origin |= {"commit": "another program can add this"}
    content = {
        "schema_version": 1,
        "case": "f",
        "specification": HASH,
        "arguments": [NUMBER],
        "expected": ONE,
        "origin": origin,
    }
    found = {**content, **changes}
    return {name: value for name, value in found.items() if value is not ...}


@pytest.mark.parametrize(
    "changes",
    [
        {"schema_version": 2},
        {"schema_version": True},
        {"schema_version": "1"},
        {"schema_version": ...},
        {"case": 1},
        {"case": ...},
        {"specification": None},
        {"specification": "0" * 63},
        {"specification": "O" * 64},
        {"arguments": {}},
        {"arguments": [{"name": "x"}]},
        {"arguments": [{**NUMBER, "value": 1}]},
        {"arguments": [{**NUMBER, "value": "01"}]},
        {"arguments": [{**NUMBER, "value": "__import__('os').abort()"}]},
        {"arguments": ...},
        {"expected": ERROR},
        {"expected": NONE},
        {"expected": {"returned": {"type": "int", "value": 1}}},
        {"expected": ONE | ERROR},
        {"origin": {}},
        {"origin": {"program": HASH}},
        {"origin": {"references": asdict(CASE)}},
        {"origin": {"references": {"code": "a:f"}, "program": HASH}},
        {"origin": {"references": asdict(CASE), "program": 1}},
        {"result": "equal"},
        {"subjects": []},
    ],
    ids=str,
)
def test_a_saved_input_that_is_not_valid(tmp_path: Path, changes: Json) -> None:
    file = tmp_path / "a.json"
    file.write_text(json.dumps(saved_input()))
    assert len(read(file).inputs) == 1
    SAVED.validate(saved_input())
    file.write_text(json.dumps(saved_input(**changes)))
    with pytest.raises(InputError, match=re.escape(str(file))):
        read(file)


@pytest.mark.parametrize(
    "text",
    ["", "[]", "1", "{", "\xff", '{"schema_version": 1, "schema_version": 1}', "[" * 100_000],
    ids=["empty", "list", "number", "part", "binary", "two equal names", "deep"],
)
def test_a_file_that_is_not_a_json_object(tmp_path: Path, text: str) -> None:
    file = tmp_path / "a.json"
    file.write_text(text, encoding="latin-1")
    with pytest.raises(InputError):
        read(file)


def test_a_file_with_two_answers(tmp_path: Path) -> None:
    """Another program can read the first `case`, and py-fv the second one."""
    file = tmp_path / "a.json"
    file.write_text(json.dumps(saved_input()).replace('"case"', '"case": "g", "case"'))
    with pytest.raises(InputError, match="a name appears two times"):
        read(file)


def test_a_very_large_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    file = tmp_path / "a.json"
    file.write_text(json.dumps(saved_input()))
    monkeypatch.setattr(inputs, "LARGEST", file.stat().st_size - 1)
    with pytest.raises(InputError, match="too large"):
        read(file)


def test_a_folder(tmp_path: Path) -> None:
    (tmp_path / "part").mkdir()
    files = {
        "a": saved_input(),
        "part/b": saved_input(arguments=[{**NUMBER, "value": "2"}]),
        "c": saved_input(specification="1" * 64),
        "d": saved_input(case="another"),
    }
    for name, content in files.items():
        (tmp_path / f"{name}.json").write_text(json.dumps(content))
    (tmp_path / "README.md").write_text("Reviewed inputs")
    found = read(tmp_path, "f", "another")
    names = [[Path(item.file).stem for item in items] for items in (found.inputs, found.others)]
    assert names == [["a", "c", "b"], ["d"]]
    (tmp_path / "e.json").write_text(json.dumps(saved_input(expected=TWO)))
    with pytest.raises(InputError, match=r"e\.json: the same input as in .*a\.json"):
        read(tmp_path, "f", "another")


@pytest.mark.parametrize(
    "arguments",
    [
        (),
        (X_IS_1, X_IS_1),
        (replace(X_IS_1, value=True),),
        (replace(X_IS_1, name="y"),),
        (replace(X_IS_1, kind="keyword_only"),),
        (replace(X_IS_1, value=-1),),  # outside of the limits
    ],
    ids=str,
)
def test_arguments_that_the_model_does_not_allow(
    monkeypatch: pytest.MonkeyPatch, arguments: tuple[Argument, ...]
) -> None:
    monkeypatch.setattr(module, "run_trial", lambda *_, **__: pytest.fail("a function runs"))
    identity = Identity(HASH, HASH, (replace(X, limits=(("ge", 0),)),))
    tree = Tree(Path(), Path(), frozenset(), (), Path())
    given = Input("file", "f", HASH, HASH, CASE, arguments)
    [item] = replay(tree, Case("a:f", "b:f"), identity, [given])
    assert item.outcome is Outcome.FAILED
    assert "the arguments are not valid" in (item.reason or "")


def report(goals: list[Json], **subject: Any) -> Json:
    hashes = {"specification": HASH, "program": HASH}
    proof = {"summary": "FAILED", "reason": None, "goal_count": len(goals), "goals": goals}
    methods: Json = {"prove": proof | {"not_compared": []}}
    found = {
        "project": ".",
        "kind": "case",
        "name": "f",
        "references": {"code": "a:f", "model": "b:f", "rules": None},
        "required": ["prove"],
        "fingerprints": hashes,
        "methods": methods,
    }
    return {
        "schema_version": 1,
        "scope": "local",
        "complete": True,
        "run": RUN,
        "subjects": [found | subject],
        "comparison": None,
        "issues": [],
        "next_action": "investigate",
        "exit_code": 1,
    }


WITNESS = {"status": "candidate", "reason": None, "arguments": [NUMBER]}
NO_INPUT = {"status": "intermediate", "reason": "x", "arguments": []}
GOAL: Json = {
    "name": "result equals the model",
    "where": None,
    "status": "refuted",
    "answers": {"z3": "refuted", "cvc5": "refuted"},
    "display_values": {},
    "is_inside_loop": False,
    "is_result": True,
    "result_path": [],
    "witness": WITNESS,
}
PROVED = {"status": "proved", "answers": {"z3": "proved", "cvc5": "proved"}, "witness": None}
CONFLICT = {"status": "conflict", "answers": {"z3": "refuted", "cvc5": "proved"}}


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"result_path": None, "is_result": False}, "not about the results"),
        ({"witness": NO_INPUT, "is_inside_loop": True}, "no exact input"),
        ({"witness": NO_INPUT | {"status": "incomplete"}}, "no exact input"),
        ({"witness": NO_INPUT | {"status": "unavailable"}}, "no exact input"),
    ],
)
def test_a_failed_goal_without_an_input_stays_in_the_list(
    tmp_path: Path, change: Json, reason: str
) -> None:
    file = tmp_path / "report.json"
    file.write_text(json.dumps(report([GOAL, GOAL | PROVED, GOAL | change, GOAL | CONFLICT])))
    first, second, third = read(file).inputs
    assert (first.arguments, first.problem) == (third.arguments, None) == ((X_IS_1,), None)
    assert second.arguments == ((X_IS_1,) if reason == "not about the results" else None)
    assert reason in (second.problem or "")


def test_an_old_report_has_no_inputs() -> None:
    folder = Path(__file__).parent / "old_reports"
    found = read(folder / "failed.json", "billing").inputs
    assert [(item.arguments, item.specification) for item in found] == [(None, None)]
    assert "does not name the model" in (found[0].problem or "")


def test_a_report_that_is_not_valid(tmp_path: Path) -> None:
    file = tmp_path / "report.json"
    two = report([GOAL])
    two["subjects"] *= 2
    proof = report([GOAL])["subjects"][0]["methods"]["prove"]
    for content in (
        two,
        report([GOAL], methods={"prove": proof | {"goal_count": 2}}),
        report([GOAL | {"status": None}]),
        report([GOAL | {"name": 1}]),
        report([GOAL | {"result_path": [1]}]),
        report([GOAL | {"result_path": [1], "is_result": False}]),
        report([GOAL | {"result_path": None}]),
        report([GOAL | {"is_result": False}]),
        report([GOAL | {"is_inside_loop": True}]),
        report([GOAL | {"is_inside_loop": None}]),
        report([GOAL | PROVED | {"is_inside_loop": None}]),
        report([{name: value for name, value in GOAL.items() if name != "result_path"}]),
        report([GOAL | {"status": "proved"}]),
        report([GOAL | {"answers": {"z3": "refuted"}}]),
        report([GOAL | {"answers": {"z3": "refuted", "cvc5": "wrong"}}]),
        report([GOAL | {"answers": {"z3": "refuted", "cvc5": []}}]),
        report([GOAL | {"answers": PROVED["answers"]}]),
        report([GOAL | {"witness": None}]),
        report([GOAL | PROVED | {"witness": WITNESS}]),
        report([GOAL | {"witness": "candidate"}]),
        report([GOAL | {"witness": WITNESS | {"arguments": None}}]),
        report([GOAL], fingerprints={"specification": "x", "program": HASH}),
        report([GOAL], fingerprints={"specification": HASH}),
        report([GOAL], kind=1),
    ):
        file.write_text(json.dumps(content))
        with pytest.raises(InputError):
            read(file)


def test_the_name_of_a_saved_file(tmp_path: Path) -> None:
    """A project can use any text as a name, also a path."""
    name = "../../x y"
    file = save(tmp_path / "saved", {}, name, HASH, [NUMBER], ONE, ORIGIN)
    assert file.parent == tmp_path / "saved"
    assert re.fullmatch(r"______x_y-[0-9a-f]{16}\.json", file.name)
    assert read(tmp_path / "saved", name).inputs[0].expected == ONE
    reviewed = file.read_text().replace('"program": null', '"program": null, "commit": "1"')
    file.write_text(reviewed)
    known = read(tmp_path / "saved", name).saved
    assert save(tmp_path / "saved", known, name, HASH, [NUMBER], ONE, ORIGIN) == file
    assert file.read_text() == reviewed, "a person can add something to the file"
    keys = {key_of(name, HASH, [NUMBER]), key_of("a", HASH, [NUMBER]), key_of(name, HASH, [])}
    assert len(keys | {key_of(name, "1" * 64, [NUMBER])}) == 4


# --- The answer of a process ---------------------------------------------------------------------


def test_an_answer_that_is_not_valid(tmp_path: Path) -> None:
    file = tmp_path / "answer"

    def read_one(text: str) -> Answer:
        file.write_text(text)
        try:
            return read_trial(read_answer(file, "1"), 1)
        except ValueError as error:  # `run_trial` does the same
            raise TrialError(str(error)) from error

    correct = {"trial": "1", "outcomes": [ONE], "used": {"1:2:3": "g in a.py"}}
    assert read_one(json.dumps(correct)) == Answer([ONE], {"1:2:3": "g in a.py"})
    outcomes = f'"outcomes": [{json.dumps(ONE)}]'
    for text in (
        "",
        '{"trial": "1", "outcomes": [{"returned"',
        json.dumps([]),
        json.dumps(correct | {"trial": "2"}),
        f'{{"trial": "1", "used": {{}}, {outcomes}, {outcomes}}}',
        json.dumps({"outcomes": [ONE], "used": {}}),
        json.dumps({"trial": "1"}),
        json.dumps({"trial": "1", "outcomes": [ONE]}),
        json.dumps(correct | {"verdict": "PROVED"}),
        json.dumps(correct | {"outcomes": [{"returned": 1}]}),
        json.dumps(correct | {"outcomes": []}),
        json.dumps(correct | {"outcomes": [ONE, ONE]}),
        json.dumps(correct | {"outcomes": ONE}),
        json.dumps(correct | {"used": {"g": 1}}),
        json.dumps({"trial": "1", "failure": "no memory"}),
        json.dumps(correct | {"more": "x" * 2_000_000}),
        "[" * 100_000,
    ):
        with pytest.raises(TrialError):
            read_one(text)


def record(**fields: Json) -> Json:
    return {"type": "record", "class": "a.B", "fields": fields}


@pytest.mark.parametrize(
    "data",
    [
        None,
        {},
        {"returned": None},
        {"returned": {"type": "int", "value": "1"}, "raised": "x"},
        {"raised": ""},
        {"raised": "\ud83d\ude00"},
        {"returned": {"type": "str", "value": "\ud83d\ude00"}},
        {"raised": 1},
        {"returned": {"type": "int", "value": "1.0"}},
        {"returned": {"type": "int", "value": True}},
        {"returned": {"type": "bool", "value": 1}},
        {"returned": {"type": "str", "value": None}},
        {"returned": {"type": "float", "value": "1"}},
        {"returned": {"type": "int", "value": "1", "class": "x"}},
        {"returned": {"type": "record", "class": "a.B"}},
        {"returned": {"type": "record", "class": "a.B", "fields": {"x": 1}}},
        {"returned": {"type": "other", "class": None}},
        {"returned": {"type": ["int"], "value": "1"}},
        {"returned": reduce(lambda part, _: record(x=part), range(21), ONE["returned"])},
    ],
    ids=str,
)
def test_an_outcome_that_is_not_valid(data: Any) -> None:
    with pytest.raises(OutcomeError):
        check_outcome(data)


def every(_: type) -> bool:
    return True


def test_values_with_exact_types(make_module: Callable[[str], Any]) -> None:
    found = make_module(
        RECORD
        + "\n\n@dataclass(frozen=True, slots=True)\nclass Paid:\n    bill: Bill\n    by: str\n"
        "\n\nclass Other(Bill): pass\nclass Number(int): pass\n"
        "class Text(str): pass\n"
    )

    bill = found.Bill(1, 2)
    values = [1, True, "1", "", None, 1.0, found.Number(1), found.Text("1"), bill]
    values += [found.Other(1, 2)]
    values += [found.Bill(True, 2), found.Bill(None, 2), found.Paid(bill, "x")]
    outcomes = [check_outcome(json.loads(json.dumps(returned(value, every)))) for value in values]
    for i, first in enumerate(outcomes):
        assert [is_different(first, second) for second in outcomes] == [
            i != j for j in range(len(outcomes))
        ]
    is_known = [is_comparable(outcome) for outcome in outcomes]
    assert is_known == [True] * 4 + [False] * 4 + [True, False, True, False, True]
    assert shown(outcomes[-1]) == "returns Paid(bill=Bill(price=1, tax=2), by='x')"
    paid = [returned(found.Paid(each, "x"), every) for each in (bill, found.Bill(1, 3))]
    paths: list[tuple[str, ...]] = [(), ("bill",), ("bill", "tax"), ("bill", "price"), ("by",)]
    found_in = [is_different(paid[0], paid[1], path) for path in paths]
    assert found_in == [True, True, True, False, False]
    assert is_different(paid[0], ONE, ("by",)), "the difference is before this field"
    assert is_different(paid[0], ERROR, ("by",))
    twin = {"returned": paid[0]["returned"] | {"class": "a.Paid"}}
    assert is_different(paid[0], twin, ("by",)), "another class has an equal field"
    assert is_different(raised(KeyError()), raised(LookupError()))
    assert not is_different(raised(KeyError(1)), raised(KeyError(2))), "only the class counts"
    deep: Any = 1
    for _ in range(50):
        deep = found.Paid(deep, "x")
    assert not is_comparable(check_outcome(returned(deep, every)))


# --- The hashes ----------------------------------------------------------------------------------


STRANGE = '''"""A text."""
from __future__ import annotations
type Pair[T] = tuple[T, T]
def f[T](x: T = None, /, *a: int, k: str = "é\\u0378", **o: object) -> None:
    match x:
        case None | True | -1 | {"a": 1, **r} | [_, *y]: return None
        case _: return
    lambda: (yield)
async def g(): return [*(f"{x!r:>{1}}" async for x in y if x), b"\\xff", 1.5, 2j, u"x", ...]
'''


def test_a_hash_does_not_depend_on_the_version_of_python() -> None:
    """The jobs for each version of Python compare the same constant."""
    found = fingerprint(STRANGE.encode(), is_python=True)
    assert found == "34b49cbb2be4848dd5e455bd6db517a0a5f0a65b517b9cf9da8ea4a85e6fb0f5"


@pytest.mark.parametrize(
    ("first", "second", "is_same"),
    [
        ("x = 1", "x = 1  # a comment", True),
        ("x = (1)", "x=1", True),
        ("x = 1", "x = True", False),
        ("x = 1", "x = 1.0", False),
        ("x = 1", "x = '1'", False),
        ("x = b'1'", "x = '1'", False),
        ("x = None", "x = ''", False),
        ("def f(): return", "def f(): return None", False),
        ("def f(a, /): 1", "def f(a): 1", False),
        ("def f(a, b=1): 1", "def f(a=1, b=1): 1", False),
        ("x: int", "x: int = None", False),
        ("x = []", "x = ()", False),
        ("a < b < c", "(a < b) < c", False),
        ("from . import a", "from .. import a", False),
        ("from .a import b", "from a import b", False),
    ],
)
def test_a_hash_shows_each_change_of_the_meaning(first: str, second: str, is_same: bool) -> None:
    hashes = [fingerprint(text.encode(), is_python=True) for text in (first, second)]
    assert (hashes[0] == hashes[1]) is is_same


def test_the_rules_belong_to_the_model(tmp_path: Path) -> None:
    project = write_case(tmp_path / "project", CODE.format("x"), MODEL)
    rules = "def rules(result: int, x: int) -> bool:\n    return result {} x\n"
    (project / "rules.py").write_text(rules.format("=="))
    edit(project / "pyproject.toml", ':f" }', ':f", rules = "rules:rules" }')
    first = report_of(project)["subjects"][0]
    assert first["methods"]["prove"]["summary"] == "PROVED"
    (project / "rules.py").write_text(rules.format(">="))
    second = report_of(project)["subjects"][0]
    assert first["fingerprints"]["specification"] != second["fingerprints"]["specification"]


def test_a_model_that_py_fv_cannot_read(tmp_path: Path) -> None:
    """Then nobody knows which inputs belong to it."""
    model = f"import functools\n\n\n@functools.cache\n{MODEL}"
    project = write_case(tmp_path / "project", CODE.format("x"), model)
    assert report_of(project)["subjects"][0]["fingerprints"] == dict.fromkeys(
        ("specification", "program")
    )
    save(tmp_path / "saved", {}, "f", HASH, [NUMBER], ONE, ORIGIN)
    report = report_of(project, "--only", "f", "--replay", "saved")
    [issue] = report["issues"]
    assert (issue["code"], report["exit_code"]) == ("program_error", 2)
    assert "py-fv cannot read reference:f" in issue["message"]


def test_what_the_hashes_contain(failed: Path, tmp_path: Path) -> None:
    def hashes(project: Path) -> tuple[str | None, str | None]:
        found = report_of(project, *BILLING)["subjects"][0]["fingerprints"]
        return found["specification"], found["program"]

    specification, program = hashes(failed)
    copied = Path(shutil.copytree(failed, tmp_path / "another place/examples"))
    assert hashes(copied) == (specification, program), "a folder is not a part of it"
    edit(copied / "shop/billing.py", "price if", "price - paid if")
    assert hashes(copied)[0] == specification
    assert hashes(copied)[1] != program
    edit(copied / "shop/domain.py", "Ge(0)", "Ge(1)")
    assert hashes(copied)[0] != specification
    for call in ("round(price)", "factorial(price)"):  # py-fv does not read this code completely
        text = "from _random import Random as factorial\nfrom shop.domain import Cents\n\n\n"
        text += "def additional_charge(price: Cents, paid: Cents) -> Cents:\n    return "
        (failed / "shop/billing.py").write_text(f"{text}{call}\n")
        assert hashes(failed) == (specification, None)
