"""Each test is a finding of the review of `--replay`, or another form of the same mistake."""

import io
import json
import os
import py_compile
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from projects import (
    BILLING,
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
from test_replay import CODE, MODEL, NUMBER, ONE, run_code

from pyfv import checker, inputs
from pyfv.config import Case
from pyfv.plain import OutcomeError, Watch
from pyfv.replay import Replay
from pyfv.strict_json import decode, encode

F = ("--only", "f")
HEAD = "from typing import Annotated\nfrom annotated_types import Ge\n"


def replay(project: Path, source: str) -> tuple[int, str, Json]:
    """Return the exit code, the message of the first issue, and the report."""
    report = report_of(project, *F, "--replay", source)
    return report["exit_code"], report["issues"][0]["message"] if report["issues"] else "", report


def save(project: Path, value: int, expected: Json, name: str = "saved") -> None:
    """Save an input for the present model."""
    [subject] = report_of(project, *F)["subjects"]
    specification = subject["fingerprints"]["specification"]
    arguments = [{**NUMBER, "value": str(value)}]
    origin = {"references": subject["references"], "program": None}
    inputs.save(project.parent / name, {}, "f", specification, arguments, expected, origin)


def returns(value: int) -> Json:
    return {"returned": {"type": "int", "value": str(value)}}


# --- 1: a report that somebody changed ---------------------------------------------------------


@pytest.fixture
def two_goals(tmp_path: Path) -> Path:
    """Both goals fail for x=0. Only one of them is about the result."""
    helper = "def helper(x: Annotated[int, Ge(1)]) -> int:\n    return x\n"
    text = "def f(x: Annotated[int, Ge(0)]) -> int:\n    return {}\n"
    code = HEAD + helper + text.format("helper(x) + 1 if x == 0 else x")
    project = write_case(tmp_path / "project", code, HEAD + text.format("x"))
    failed_report(project)
    return project


def change_path(goals: list[Json]) -> None:
    goals[0]["result_path"] = []


def change_kind(goals: list[Json]) -> None:
    goals[0] |= {"result_path": [], "is_result": True}


def remove(goals: list[Json]) -> None:
    del goals[0]


def copy_other(goals: list[Json]) -> None:
    goals[0] = goals[-1]


def change_status(goals: list[Json]) -> None:
    goals[0]["status"] = "proved"


def change_order(goals: list[Json]) -> None:
    goals.reverse()


def change_loop(goals: list[Json]) -> None:
    witness = {"status": "intermediate", "reason": "a loop", "arguments": []}
    goals[-1] |= {"is_inside_loop": True, "witness": witness}


def change_name(goals: list[Json]) -> None:
    goals[-1]["name"] = "another goal"


@pytest.mark.parametrize("corrects_count", [False, True])
@pytest.mark.parametrize(
    "change",
    [
        change_path,
        change_kind,
        remove,
        copy_other,
        change_status,
        change_order,
        change_loop,
        change_name,
    ],
)
def test_a_changed_report(
    two_goals: Path, change: Callable[[list[Json]], None], corrects_count: bool
) -> None:
    file = two_goals.parent / "report.json"
    report = json.loads(file.read_text())
    proof = report["subjects"][0]["methods"]["prove"]
    assert [goal["status"] for goal in proof["goals"]] == ["refuted", "refuted"]
    change(proof["goals"])
    if corrects_count:
        proof["goal_count"] = len(proof["goals"])
    file.write_text(json.dumps(report))
    exit_code, message, report = replay(two_goals, "report.json")
    assert exit_code == 2, report
    assert report["issues"][0]["code"] == "invalid_input"
    assert "report.json: " in message


# --- 2: a field that does not exist ------------------------------------------------------------


RECORDS = """from dataclasses import dataclass


@dataclass(frozen=True)
class Bill:
    price: int
    tax: int


@dataclass(frozen=True)
class Box:
    bill: Bill
"""


@pytest.mark.parametrize("is_same_program", [True, False])
@pytest.mark.parametrize("path", [["bill", "taxx"], ["bil"], ["bill", "tax", "x"]])
def test_a_field_that_does_not_exist(
    tmp_path: Path, path: list[str], is_same_program: bool
) -> None:
    text = "from boxes import Bill, Box\n\n\ndef f(x: int) -> Box:\n    return Box(Bill({}, {}))\n"
    code = text.format("1 if x == 0 else x", 0)
    project = write_case(tmp_path / "project", code, text.format("x", "x"))
    (project / "boxes.py").write_text(RECORDS)
    report = failed_report(project)
    price, tax = report["subjects"][0]["methods"]["prove"]["goals"]
    assert (price["result_path"], tax["result_path"]) == (["bill", "price"], ["bill", "tax"])
    assert price["witness"] != tax["witness"]
    tax |= {name: price[name] for name in ("witness", "display_values")}
    tax |= {"name": f"result.{'.'.join(path)} equals the model", "result_path": path}
    if not is_same_program:
        report["subjects"][0]["fingerprints"]["program"] = "f" * 64
    (tmp_path / "report.json").write_text(json.dumps(report))
    exit_code, message, report = replay(project, "report.json")
    assert exit_code == 2, report
    if not is_same_program:
        assert "the result of the model does not have this field" in message


# --- 3: the meaning of a relative import -------------------------------------------------------


def test_a_model_that_moves_into_a_package(tmp_path: Path) -> None:
    model = (
        "from ..helpers import h\nfrom pkg.helpers import h as a\n"
        "from pkg.inner.helpers import h as b\n\n\n"
        "def f(x: int) -> int:\n    return h(x) + a(x) + b(x)\n"
    )
    project = write_case(tmp_path / "project", CODE.format("4 * x"), "")
    edit(project / "pyproject.toml", "reference:f", "pkg.inner.target:f")
    (project / "pkg/inner").mkdir(parents=True)
    for name, text in {
        "pkg/__init__.py": "",
        "pkg/inner/__init__.py": "",
        "pkg/helpers.py": "def h(x: int) -> int:\n    return x\n",
        "pkg/inner/helpers.py": "def h(x: int) -> int:\n    return 2 * x\n",
        "pkg/inner/target.py": model,
    }.items():
        (project / name).write_text(text)
    before = report_of(project)["subjects"][0]
    assert before["methods"]["prove"]["summary"] == "PROVED"
    save(project, 0, returns(0))
    assert replay(project, "saved")[0] == 0
    (project / "pkg/inner/target").mkdir()
    (project / "pkg/inner/target.py").rename(project / "pkg/inner/target/__init__.py")
    after = report_of(project)["subjects"][0]
    assert after["methods"]["prove"]["summary"] == "FAILED"
    for name in ("specification", "program"):
        assert before["fingerprints"][name] != after["fingerprints"][name]
    exit_code, _, report = replay(project, "saved")
    assert (exit_code, outcomes(report)) == (2, ["stale"])


# --- 4: bytecode from an older source ----------------------------------------------------------


def test_old_bytecode(tmp_path: Path) -> None:
    """Python uses a file in `__pycache__` if only the size and the time are equal."""
    code = "from helper import more\n\n\ndef f(x: int) -> int:\n    return more(x)\n"
    project = write_case(tmp_path / "project", code, MODEL)
    helper = project / "helper.py"
    text = "def more(x: int) -> int:\n    return x + {}\n"
    helper.write_text(text.format(0))
    save(project, 1, ONE)
    assert replay(project, "saved")[0] == 0
    py_compile.compile(str(helper))
    time = helper.stat()
    helper.write_text(text.format(1))
    os.utime(helper, ns=(time.st_atime_ns, time.st_mtime_ns))
    old = [sys.executable, "-c", "import helper; print(helper.more(1))"]
    run = subprocess.run(old, cwd=project, capture_output=True, text=True, check=True)
    assert run.stdout == "1\n", "Python itself uses the old bytecode"
    exit_code, _, report = replay(project, "saved")
    assert (exit_code, outcomes(report)) == (1, ["different"])
    assert replayed(report)["inputs"][0]["code"] == returns(2), "the result of the source"


# --- 5 and 10: the way of a result between two processes ----------------------------------------


def test_two_texts_that_json_makes_equal(tmp_path: Path) -> None:
    pair, smile = r"\ud83d\ude00", "\\U0001f600"
    text = (
        "from typing import Literal\n\n\n"
        f'def f(x: int) -> Literal["{smile}", "first", "{pair}"]:\n    return "{{}}"\n'
    )
    project = write_case(tmp_path / "project", text.format("first"), text.format(smile))
    save(project, 1, {"returned": {"type": "str", "value": "\U0001f600"}})
    assert outcomes(replay(project, "saved")[2]) == ["different"]
    (project / "implementation.py").write_text(text.format(pair))
    failed_report(project)
    for source in ("saved", "report.json"):
        exit_code, _, report = replay(project, source)
        assert (exit_code, outcomes(report)) == (1, ["different"])
    assert replayed(report)["confirmation"] == "confirmed"


def test_no_text_changes_between_two_processes() -> None:
    texts = ["\U0001f600", "\ud83d\ude00", "\ud83d", "\ude00", 'é\n"\\\0']
    assert decode(encode(texts)) == texts
    assert len({*texts}) == len(texts)


def test_an_answer_with_two_equal_names(tmp_path: Path) -> None:
    """The project can write the answer itself. Python would read only the second name."""
    code = (
        "import os, re, sys\n\nfor name in re.findall(r\"'([^']+/answer)'\", sys.orig_argv[-1]):\n"
        '    open(name, "w").write(\'{"error": "a", "error": "b"}\')\nos._exit(0)\n'
    )
    project = write_case(tmp_path / "project", CODE.format("x"), MODEL)
    save(project, 1, ONE)
    (project / "implementation.py").write_text(code)
    for options in ([], [*F, "--replay", "saved"]):
        [issue] = report_of(project, *options)["issues"]
        assert issue["code"] == "program_error"
        assert "a name appears two times" in issue["message"]


# --- 6: code that uses its own model -----------------------------------------------------------


THREAD = "from threading import Thread\nfrom reference import f as ref\n"
USES_THREAD = """    found = []
    thread = Thread(target=lambda: found.append(ref(x)))
    thread.start()
    thread.join()
    return found[0]
"""
AT_IMPORT = "from reference import f as ref\n\nKNOWN = {x: ref(x) for x in range(3)}\n"


def test_a_module_that_calls_its_own_function(tmp_path: Path) -> None:
    """The second process imports both modules. This does not mean that one uses the other one."""
    ends = "\n\nKNOWN = f(1)\n"
    project = write_case(tmp_path / "project", CODE.format("x") + ends, MODEL + ends)
    save(project, 1, ONE)
    exit_code, _, report = replay(project, "saved")
    assert (exit_code, outcomes(report)) == (0, ["equal"])


@pytest.mark.parametrize(
    ("head", "body"),
    [
        ("from reference import f as ref\n", "    return ref(x)\n"),
        ("from reference import f as ref\n", "    print(x)\n    return ref(x)\n"),
        ("import reference\n", "    print(x)\n    return reference.f(x)\n"),
        ("from reference import f as ref\n", "    return [ref][0](x)\n"),
        ("from reference import f as ref\n", "    return next(map(ref, [x]))\n"),
        ("", "    from reference import f as ref\n    return next(map(ref, [x]))\n"),
        ("import importlib\n", "    return importlib.import_module('reference').f(x)\n"),
        ("from other import more\n", "    return more(x)\n"),
        (THREAD, USES_THREAD),
        (AT_IMPORT, "    return KNOWN[x]\n"),
        ("import runpy\n", "    return runpy.run_module('reference')['f'](x)\n"),
    ],
)
def test_code_that_uses_its_own_model(tmp_path: Path, head: str, body: str) -> None:
    """py-fv cannot translate this code. So the replay must see that the model runs."""
    project = write_case(tmp_path / "project", CODE.format("x"), MODEL)
    other = "import functools\nfrom reference import f\n\n\n@functools.cache\ndef more(x):\n"
    (project / "other.py").write_text(f"{other}    return f(x)\n")
    save(project, 1, ONE)
    (project / "implementation.py").write_text(f"{head}\n\ndef f(x: int) -> int:\n{body}")
    exit_code, message, report = replay(project, "saved")
    assert exit_code == 2, report
    if report["issues"][0]["code"] == "incomplete_replay":
        assert "it uses the other function" in replayed(report)["inputs"][0]["reason"]
    else:  # py-fv can read this code
        assert (report["issues"][0]["code"], body) == ("not_independent", "    return ref(x)\n")


def test_code_that_uses_only_the_file_of_its_model(tmp_path: Path) -> None:
    """A type or a constant can be in the same file."""
    project = write_case(tmp_path / "project", CODE.format("x"), f"ONE = 1\n\n\n{MODEL}")
    save(project, 1, ONE)
    code = f"import reference\n\n\n{CODE.format('round(x * reference.ONE)')}"
    (project / "implementation.py").write_text(code)
    assert outcomes(replay(project, "saved")[2]) == ["equal"]


def test_a_model_that_runs_its_code(tmp_path: Path) -> None:
    """py-fv reads the complete model before a replay. The process of the model looks again."""
    model = f"import functools\nfrom implementation import f as g\n\n\n{MODEL}"
    model = model.replace("return x", "return next(map(g, [x]))")
    item = run_code(tmp_path / "project", CODE.format("x"), model)
    assert item.outcome == "failed"
    assert (item.reason or "").startswith("the model: it uses the other function")


def test_no_place_for_the_monitor() -> None:
    """Then nobody can see what runs, so there is no outcome."""
    free = [number for number in range(6) if not sys.monitoring.get_tool(number)]
    for number in free:
        sys.monitoring.use_tool_id(number, "test")
    try:
        with pytest.raises(OutcomeError, match="all places"), Watch([]):
            pass
    finally:
        for number in free:
            sys.monitoring.free_tool_id(number)


def test_equal_names_in_two_files(tmp_path: Path) -> None:
    """Only the function of the case counts, and not another one with the same name."""
    project = write_case(tmp_path / "project", CODE.format("x"), MODEL)
    save(project, 1, ONE)
    (project / "other.py").write_text(CODE.format("x"))
    code = f"import other\n\n\n{CODE.format('next(map(other.f, [x]))')}"
    (project / "implementation.py").write_text(code)
    assert outcomes(replay(project, "saved")[2]) == ["equal"]


# --- 7 and 8: folders with saved inputs --------------------------------------------------------


def test_a_folder_that_nobody_can_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`root` can read each folder, so the error comes from a replaced function."""
    project = write_case(tmp_path / "project", CODE.format("x"), MODEL)
    save(project, 1, ONE)
    (tmp_path / "saved/part").mkdir()
    scandir = os.scandir

    def without_permission(path: Any = ".") -> Any:
        if Path(path).name == "part":
            raise PermissionError(13, "Permission denied", str(path))
        return scandir(path)

    monkeypatch.setattr(os, "scandir", without_permission)
    with pytest.raises(inputs.InputError, match=r"part.*Permission denied|Permission denied.*part"):
        read(tmp_path / "saved")


@pytest.mark.parametrize(("only", "code"), [("saved", "invalid_input"), ("new", "not_saved")])
def test_a_path_that_nobody_can_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    only: str,
    code: str,
) -> None:
    def read_inputs(place: Path, name: str, cases: dict[str, Case]) -> inputs.Found:
        if place.name == only:
            raise PermissionError(13, "Permission denied", str(place))
        return inputs.read_inputs(place, name, cases)

    project = write_case(tmp_path / "project", CODE.format("x"), MODEL)
    save(project, 1, ONE)
    (tmp_path / "new").mkdir()
    monkeypatch.setattr(checker, "read_inputs", read_inputs)
    folders = ["--replay", str(tmp_path / "saved"), "--save", str(tmp_path / "new")]
    assert checker.main([str(project), *F, *folders, "--format", "json"], sys.path, []) == 2
    assert [issue["code"] for issue in json.loads(capsys.readouterr().out)["issues"]] == [code]


def test_a_full_disk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A part of a file would stop each later replay."""

    class Full(io.TextIOWrapper):
        def write(self, text: str) -> int:
            super().write(text[:9])
            raise OSError(28, "No space left on device")

    monkeypatch.setattr(Path, "open", lambda file, mode: Full(io.FileIO(file, mode)))
    with pytest.raises(OSError, match="No space"):
        inputs.save(tmp_path / "saved", {}, "f", "0" * 64, [NUMBER], ONE, {})
    assert [*(tmp_path / "saved").iterdir()] == []


def test_a_link_to_a_folder(tmp_path: Path) -> None:
    project = write_case(tmp_path / "project", CODE.format("x"), MODEL)
    save(project, 1, ONE)
    save(project, 2, returns(2), "elsewhere")
    (tmp_path / "saved/part").symlink_to(tmp_path / "elsewhere")
    exit_code, message, _ = replay(project, "saved")
    assert (exit_code, "does not follow it" in message) == (2, True)


def test_a_name_that_is_not_a_file(tmp_path: Path) -> None:
    """A pipe has no end, and a link can lead to nothing."""
    project = write_case(tmp_path / "project", CODE.format("x"), MODEL)
    save(project, 1, ONE)
    for make in (os.mkfifo, lambda path: path.symlink_to("nothing")):
        make(tmp_path / "saved/other.json")
        exit_code, message, _ = replay(project, "saved")
        assert (exit_code, "is not a file" in message) == (2, True)
        (tmp_path / "saved/other.json").unlink()


def test_a_saved_file_with_another_name(failed: Path) -> None:
    """The content of a file decides if an input is new."""
    options = (*BILLING, "--replay", "report.json", "--save", "saved")
    pyfv(failed, *options)
    [file] = (failed.parent / "saved").iterdir()
    reviewed = file.rename(file.with_name("reviewed.JSON"))
    [item] = replayed(report_of(failed, *options))["inputs"]
    assert item["saved_as"] == "saved/reviewed.JSON"
    assert [*(failed.parent / "saved").iterdir()] == [reviewed]


@pytest.mark.parametrize("changes_only_result", [False, True])
def test_a_saved_file_with_another_input(failed: Path, changes_only_result: bool) -> None:
    """The run shows another result. A file with another input is not a regression of this one.

    So py-fv saves this input with another name, and it does not replace the file.
    """
    options = (*BILLING, "--replay", "report.json", "--save", "saved")
    pyfv(failed, *options)
    [file] = (failed.parent / "saved").iterdir()
    saved = json.loads(file.read_text())
    price, paid = (int(argument["value"]) for argument in saved["arguments"])
    if not changes_only_result:
        saved["arguments"][0]["value"] = str(price + 1)
        del saved["origin"]["reports"]  # they are about the first input
    saved["expected"] = returns(price + 5 - paid)
    text = json.dumps(saved)
    file.write_text(text)
    report = report_of(failed, *options)
    found = [issue["code"] for issue in report["issues"]], report["exit_code"]
    assert found == ([], 1)
    assert outcomes(report) == ["unstable" if changes_only_result else "different"]
    assert file.read_text() == text
    if not changes_only_result:
        [item] = replayed(report)["inputs"]
        assert item["saved_as"] == f"saved/{file.stem}-2.json"
        file.with_name(f"{file.stem}-3.json").write_bytes(file.read_bytes())
        file.with_name(f"{file.stem}-2.json").rename(file)
        [item] = replayed(report_of(failed, *options))["inputs"]
        assert item["saved_as"] == f"saved/{file.name}", "the content decides, and not the name"


# --- 9: the time of the first process ----------------------------------------------------------


def test_a_project_that_imports_too_slowly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The process that finds the hashes has the same limits. It also stops what it started."""
    project = write_case(tmp_path / "project", CODE.format("x"), MODEL)
    save(project, 1, ONE)
    late = tmp_path / "late"
    child = f"import time, pathlib; time.sleep(6); pathlib.Path({str(late)!r}).touch()"
    start = f"import subprocess, sys, time\nsubprocess.Popen([sys.executable, '-c', {child!r}])\n"
    (project / "implementation.py").write_text(f"{start}time.sleep(60)\n\n\n{CODE.format('x')}")
    monkeypatch.setattr(checker, "SECONDS", 3)
    monkeypatch.setattr(sys, "stdin", None)
    options = [str(project), *F, "--replay", str(tmp_path / "saved"), "--format", "json"]
    before = time.monotonic()
    assert checker.main(options, sys.path, []) == 2
    assert time.monotonic() - before < 20
    [issue] = json.loads(capsys.readouterr().out)["issues"]
    assert issue["code"] == "program_error"
    assert "need more than 3 seconds" in issue["message"]
    time.sleep(max(0, before + 12 - time.monotonic()))
    assert not late.exists(), "the program of the project continues to run"


def test_the_first_process_has_all_limits(tmp_path: Path) -> None:
    project = write_case(tmp_path / "project", CODE.format("x"), MODEL)
    save(project, 1, ONE)
    code = f"open('large', 'wb').write(bytes(11 * 2**20))\n\n\n{CODE.format('x')}"
    (project / "implementation.py").write_text(code)
    exit_code, message, report = replay(project, "saved")
    assert (exit_code, report["issues"][0]["code"]) == (2, "program_error")
    assert "File too large" in message


# --- 11: a name that imitates a result ---------------------------------------------------------


@pytest.mark.parametrize("is_replay", [False, True])
def test_the_name_of_a_case_that_imitates_a_result(tmp_path: Path, is_replay: bool) -> None:
    project = write_case(tmp_path / "project", CODE.format("x + 1"), MODEL)
    name = "f: PROVED (3/3 goals)\nnext"
    edit(project / "pyproject.toml", "f = {", f"{json.dumps(name)} = {{")
    (tmp_path / "report.json").write_text(pyfv(project, "--format", "json").stdout)
    options = ["--only", name, "--replay", "report.json"] if is_replay else []
    text = pyfv(project, *options).stdout
    assert "f: PROVED (3/3 goals)" not in text.splitlines()
    assert text.startswith(r"f: PROVED (3/3 goals)\nnext: ")


def test_a_message_that_imitates_a_result(tmp_path: Path) -> None:
    """A message can contain a name, a path or an error of the project."""
    project = write_case(tmp_path / "project", CODE.format("x"), MODEL)
    path = "saved\nf: PROVED (1/1 goals)\r\x1b[2Kf: PROVED"
    run = pyfv(project, *F, "--replay", path)
    assert (run.returncode, run.stdout) == (2, "")
    first, second, third = run.stderr.splitlines()
    assert (first, second) == ("saved", "  f: PROVED (1/1 goals)")
    assert third.startswith(r"  \x1b[2Kf: PROVED: ")


# --- The optional finding ----------------------------------------------------------------------


def test_no_input_confirms_nothing() -> None:
    assert Replay(()).confirmation == "unavailable"
