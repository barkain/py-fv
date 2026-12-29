"""`pyproject.toml` says which methods a case needs. No change can make this weaker unnoticed."""

import json
import os
import signal
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from projects import CASE, Json, edit, git, pyfv, report_of, validate, write_case

from pyfv import worker
from pyfv.config import Case, ProgramError, read_cases
from pyfv.gate import Action, Evidence, Facts, Obligation, decide
from pyfv.generator import Plan
from pyfv.reports import proofs_in
from pyfv.snapshot import Tree
from pyfv.strict_json import FormError
from pyfv.testing import run_tests
from pyfv.trial import files_in

TEXT = "def f(text: str) -> str:\n    "
NUMBER = "def f(x: int) -> int:\n    "
BOOLEAN = "def f(x: bool) -> int:\n    "
BOTH = '["prove", "test"]'


def set_requirement(project: Path, methods: str, testing: str = "samples = 50") -> None:
    table = f"\n[tool.pyfv.cases.f.testing]\n{testing}\n" if testing else ""
    (project / "pyproject.toml").write_text(
        '[tool.pyfv.cases.f]\ncode = "implementation:f"\nmodel = "reference:f"\n'
        f"require = {methods}\n{table}"
    )


def make(folder: Path, code: str, model: str, methods: str = '["test"]') -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    project = write_case(folder / "project", code, model)
    set_requirement(project, methods)
    return project


def commit(project: Path) -> None:
    if not (project / ".git").exists():
        git(project, "init", "-q", "-b", "main")
    git(project, "add", ".")
    git(project, "commit", "-qm", "base")


@pytest.fixture
def text(tmp_path: Path) -> Path:
    """A model with a helper. The proof supports neither of the functions."""
    model = "from helper import SPACE\n\n" + TEXT + "return text.removeprefix(SPACE)\n"
    project = make(tmp_path, TEXT + 'return text[1:] if text[:1] == " " else text\n', model)
    (project / "helper.py").write_text('SPACE = " "\n')
    commit(project)
    return project


def method(report: Json, name: str) -> Json:
    [subject] = report["subjects"]
    found: Json = subject["methods"][name]
    return found


def compared(project: Path, *options: str) -> tuple[int, str, list[str]]:
    report = report_of(project, "--base", "main", *options)
    [item] = report["comparison"]["items"]
    return report["exit_code"], item["summary"], item["details"]


# --- The registration ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("content", "require", "testing"),
    [
        ("", ("prove",), None),
        ('require = ["prove"]', ("prove",), None),
        ('require = ["test"]', ("test",), Plan()),
        ('require = ["test", "prove"]', ("prove", "test"), Plan()),
        ('require = ["test"]\ntesting = { seed = 0 }', ("test",), Plan(seed=0)),
    ],
)
def test_a_correct_requirement(
    tmp_path: Path, content: str, require: tuple[str, ...], testing: Plan | None
) -> None:
    text = f'[tool.pyfv.cases.f]\ncode = "implementation:f"\nmodel = "reference:f"\n{content}'
    (tmp_path / "pyproject.toml").write_text(text)
    assert read_cases(tmp_path) == {"f": replace(CASE, require=require, testing=testing)}


METHODS = 'require must be a list with "prove", "test" or both'


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        ("require = []", METHODS),
        ('require = "test"', METHODS),
        ("require = true", METHODS),
        ("require = [true]", METHODS),
        ('require = [["test"]]', METHODS),
        ('require = ["tests"]', METHODS),
        ('require = ["prove", "tlc"]', METHODS),
        ('require = ["test", "test"]', "require has a method two times"),
        ('requires = ["test"]', "unexpected keyword argument 'requires'"),
        ("testing = {}", 'testing needs "test" in require'),
        ('require = ["prove"]\ntesting = { samples = 10 }', 'testing needs "test" in require'),
        ('require = ["test"]\ntesting = 10', "testing must be a table"),
        ('require = ["test"]\ntesting = { sample = 10 }', "unexpected keyword argument 'sample'"),
        ('require = ["test"]\ntesting = { samples = true }', "samples must be a whole number"),
        ('require = ["test"]\ntesting = { samples = 0 }', "samples must be a whole number"),
        ('require = ["test"]\ntesting = { seed = 1.0 }', "seed must be a whole number"),
        ('require = ["test"]\ntesting = { max_attempts = 9 }', "max_attempts must not be smaller"),
        ('require = ["test"]\nrules = "reference:r"', "the generated tests cannot check rules"),
    ],
)
def test_a_wrong_requirement(tmp_path: Path, content: str, reason: str) -> None:
    text = f'[tool.pyfv.cases.f]\ncode = "implementation:f"\nmodel = "reference:f"\n{content}'
    (tmp_path / "pyproject.toml").write_text(text)
    with pytest.raises(ProgramError, match="The registration of f is not correct") as error:
        read_cases(tmp_path)
    assert reason in str(error.value)


def test_a_system_has_no_requirement(tmp_path: Path) -> None:
    text = '[tool.pyfv.systems.s]\nspec = "S.tla"\noperators = { F = "a:f" }\nrequire = ["test"]'
    (tmp_path / "pyproject.toml").write_text(text)
    run = pyfv(tmp_path, "--tla")
    assert (run.returncode, "'require'" in run.stderr) == (2, True)


# --- The results -----------------------------------------------------------------------------


def test_a_test_can_be_enough(text: Path) -> None:
    run = pyfv(text)
    expected = "f: TESTED (50 generated inputs, this is not a proof)\n"
    assert (run.returncode, run.stdout, run.stderr) == (0, expected, "")
    report = report_of(text)
    [subject] = report["subjects"]
    assert (subject["required"], [*subject["methods"]]) == (["test"], ["test"])
    assert (method(report, "test")["summary"], report["next_action"]) == ("TESTED", "run_full")
    assert method(report, "test")["plan"]["samples"] == 50
    assert "PROVED" not in json.dumps(report)


def test_equal_samples_do_not_replace_a_proof(text: Path) -> None:
    """The proof cannot read the function. So 1000 equal results change nothing."""
    set_requirement(text, BOTH, "")
    report = report_of(text)
    assert (report["exit_code"], report["next_action"]) == (1, "investigate")
    assert method(report, "prove")["summary"] == "NOT TRANSLATABLE"
    tested = method(report, "test")
    assert (tested["summary"], tested["sample"]["unique"]) == ("TESTED", 1000)


def test_both_methods_are_independent(tmp_path: Path) -> None:
    """The error is only for an input that the test does not have."""
    project = make(tmp_path, NUMBER + "return x + 1 if x == 7777 else x", NUMBER + "return x", BOTH)
    report = report_of(project)
    assert report["exit_code"] == 1
    assert [method(report, name)["summary"] for name in ("prove", "test")] == ["FAILED", "TESTED"]
    edit(project / "implementation.py", "x + 1 if x == 7777 else x", "x")
    run = pyfv(project)
    lines = ["f: PROVED (1/1 goals)", "f: TESTED (50 generated inputs, this is not a proof)"]
    assert (run.returncode, run.stdout.splitlines()) == (0, lines)


def test_a_difference(tmp_path: Path) -> None:
    project = make(tmp_path, TEXT + "return text.strip()", TEXT + 'return text.strip(" ")')
    run = pyfv(project)
    lines = ["f: FAILED (generated tests)", "  MISMATCH: text='\\xa0'"]
    lines += ["    the model returns '\\xa0', and the code returns ''"]
    assert (run.returncode, run.stdout.splitlines()) == (1, lines)
    [finding] = method(report_of(project), "test")["findings"]
    assert finding["arguments"][0]["value"] == "\xa0"
    assert finding["original"] is not None


@pytest.mark.parametrize("code", ["import os\n" + NUMBER + "os._exit(0)\n    return x"])
def test_a_missing_result_keeps_the_proof(tmp_path: Path, code: str) -> None:
    project = make(tmp_path, code, NUMBER + "return x", BOTH)
    (project / "other.py").write_text(NUMBER + "return x")
    text = '[tool.pyfv.cases.g]\ncode = "other:f"\nmodel = "reference:f"\n'
    (project / "pyproject.toml").write_text((project / "pyproject.toml").read_text() + text)
    report = report_of(project)
    f, g = report["subjects"]
    assert (report["exit_code"], report["next_action"], report["complete"]) == (2, "hold", True)
    assert [issue["code"] for issue in report["issues"]] == ["not_tested"]
    assert report["issues"][0]["subjects"] == [{"kind": "case", "name": "f"}]
    assert (f["methods"]["test"]["summary"], f["methods"]["test"]["sample"]) == ("NOT TESTED", None)
    assert g["methods"]["prove"]["summary"] == "PROVED"


def test_the_proof_and_the_test_use_the_same_files(tmp_path: Path) -> None:
    """A file can change after the proof, and before the functions run."""
    project = make(tmp_path, NUMBER + "return x", NUMBER + "return x")
    tree = Tree(project, project, frozenset(), (str(project),), project)
    found = run_tests(tree, CASE, Plan(samples=5), files={"reference": ("reference.py", "0" * 64)})
    assert [finding.reason for finding in found.findings] == ["reference changed during the check"]
    other = {"helper": (str(project / "helper.py"), "0" * 64)}
    (project / "helper.py").write_text("")
    (project / "reference.py").write_text("import helper\n" + NUMBER + "return x")
    found = run_tests(tree, CASE, Plan(samples=5), files=other)
    [finding] = found.findings
    assert "helper is not the file that py-fv checked" in finding.reason


SECOND_IMPORT = r"""
from pathlib import Path

folder = Path(__file__).parent
if (folder / "imported").exists():
    (folder / "helper.py").write_text("def step(x: int) -> int:\n    return x + 1\n")
(folder / "imported").touch()
from helper import step

"""


def test_a_file_that_changes_after_the_proof(tmp_path: Path) -> None:
    """The proof is about `x`, and all processes of the test see `x + 1`."""
    model = NUMBER + "return x"
    project = make(tmp_path, SECOND_IMPORT + NUMBER + "return step(x)", model, BOTH)
    (project / "helper.py").write_text("def step(x: int) -> int:\n    return x\n")
    report = report_of(project)
    assert method(report, "prove")["summary"] == "PROVED"
    [finding] = method(report, "test")["findings"]
    assert "helper is not the file that py-fv checked" in finding["reason"]
    assert (method(report, "test")["summary"], report["exit_code"]) == ("NOT TESTED", 2)


def test_a_replay_needs_a_proof(text: Path) -> None:
    run = pyfv(text, "--only", "f", "--replay", "report.json")
    assert (run.returncode, "f requires no proof" in run.stderr) == (2, True)


def test_a_replay_with_both_methods(tmp_path: Path) -> None:
    """A saved input knows only the functions. Another requirement does not change its meaning."""
    project = make(tmp_path, NUMBER + "return x + 1", NUMBER + "return x", BOTH)
    (tmp_path / "report.json").write_text(json.dumps(report_of(project)))
    options = ("--only", "f", "--save", str(tmp_path / "saved"))
    report = report_of(project, *options, "--replay", str(tmp_path / "report.json"))
    assert (report["exit_code"], report["complete"]) == (1, True)
    assert [method(report, name) for name in ("prove", "test")] == [{"summary": "NOT RUN"}] * 2
    set_requirement(project, '["prove"]', "")
    again = report_of(project, "--only", "f", "--replay", str(tmp_path / "saved"))
    assert method(again, "replay")["summary"] == "DIFFERENT RESULTS"


def test_an_input_of_another_case_with_both_methods(tmp_path: Path) -> None:
    """The file is about another case. Its functions are the present ones."""
    project = make(tmp_path, NUMBER + "return x + 1", NUMBER + "return x", BOTH)
    settings = project / "pyproject.toml"
    settings.write_text(settings.read_text() + settings.read_text().replace("cases.f", "cases.g"))
    (tmp_path / "report.json").write_text(json.dumps(report_of(project)))
    report = report_of(project, "--only", "f", "--replay", str(tmp_path / "report.json"))
    unused = method(report, "replay")["unused_inputs"]
    assert [(given["case"], given["is_current"]) for given in unused] == [("g", True)] * 2


def test_a_failed_test_in_a_folder_of_reports(tmp_path: Path) -> None:
    """`--replay` cannot use its input yet, but it must not lose the failure without a message."""
    project = make(tmp_path, NUMBER + "return 1 if x == 0 else x", NUMBER + "return x")
    (folder := tmp_path / "reports").mkdir()
    set_requirement(project, '["prove"]', "")
    (folder / "proof.json").write_text(json.dumps(report_of(project)))
    (project / "implementation.py").write_text(NUMBER + "return 0 if x == 1 else x")
    set_requirement(project, '["test"]', "samples = 5")
    (folder / "test.json").write_text(json.dumps(report_of(project)))
    set_requirement(project, '["prove"]', "")
    report = report_of(project, "--only", "f", "--replay", str(folder))
    first, second = method(report, "replay")["inputs"]
    assert (first["outcome"], second["outcome"], report["exit_code"]) == ("equal", "no input", 1)
    assert "--replay cannot use their inputs yet" in second["reason"]
    (project / "implementation.py").write_text(NUMBER + "return x")
    set_requirement(project, '["test"]', "samples = 5")
    (folder / "test.json").write_text(json.dumps(report_of(project)))  # now it says `TESTED`
    set_requirement(project, '["prove"]', "")
    assert report_of(project, "--only", "f", "--replay", str(folder))["exit_code"] == 0


# --- The comparison --------------------------------------------------------------------------


def test_a_comment_is_not_a_change(text: Path) -> None:
    edit(text / "reference.py", "\n\n", "\n# a comment\n\n")
    edit(text / "implementation.py", 'text[:1] == " "', 'text.startswith(" ")')
    assert compared(text) == (0, "MODEL UNCHANGED", [])


@pytest.mark.parametrize("helper", ["helper", "tools.helper"])
@pytest.mark.parametrize(
    "start",
    [
        "from {helper} import SPACE\n" + TEXT,
        "import {helper} as h\nSPACE = h.SPACE\n" + TEXT,
        "from {package} import {name} as h\nSPACE = h.SPACE\n" + TEXT,
        "import {helper}\n" + TEXT + "from {helper} import SPACE\n    ",
        "if True:\n    from {helper} import SPACE\n" + TEXT,
        "from middle import SPACE\n" + TEXT,
    ],
)
def test_each_import_of_the_model_counts(tmp_path: Path, start: str, helper: str) -> None:
    package, _, name = helper.rpartition(".")
    if not package and "{package}" in start:
        pytest.skip("this helper is in no package")
    start = start.format(helper=helper, package=package, name=name)
    project = make(tmp_path, TEXT + "return text", start + "return text + SPACE[1:]")
    file = project / f"{helper.replace('.', '/')}.py"
    file.parent.mkdir(exist_ok=True)
    file.write_text('SPACE = " "\n')
    (project / "middle.py").write_text(f"from {helper} import *\n")
    commit(project)
    assert compared(project) == (0, "MODEL UNCHANGED", [])
    edit(file, '" "', '"-"')
    changed = str(file.relative_to(project))
    assert compared(project) == (3, "MODEL CHANGED", [changed])


def test_the_package_of_a_type_counts(tmp_path: Path) -> None:
    """Python runs `__init__.py` before the module, so it can change the meaning of the model."""
    model = "from shop.types import Score\n\ndef f(x: Score) -> int:\n    return x"
    project = make(tmp_path, model, model)
    (project / "shop").mkdir()
    types = "from typing import Annotated\nfrom annotated_types import Ge\n"
    (project / "shop/types.py").write_text(types + "Score = Annotated[int, Ge(0)]")
    (project / "shop/__init__.py").write_text("")
    commit(project)
    (project / "shop/__init__.py").write_text("LIMIT = 5\n")
    edit(project / "shop/types.py", "Ge(0)", "Ge(10)")
    details = ["shop/__init__.py", "shop/types.py"]
    assert compared(project) == (3, "MODEL CHANGED", details)


OTHER_WAY = (
    "The model reads files without a normal `import` at the top of a module, "
    "so nothing compares them:"
)
FILE = """import os
import sqlite3
from importlib import import_module
from pathlib import Path

folder = Path(__file__).parent
file = folder / "fee"
"""
MISSING = """try:
    (folder / "missing").read_text()
except FileNotFoundError:
    pass
"""
BROKEN = """try:
    import broken
except SyntaxError:
    pass
"""
WAYS_TO_READ = {  # how a model reads a file, and the name in the message
    "a data file": ("file.read_text()", "fee"),
    "a file descriptor": ("os.open(file, 0)", "fee"),
    "a path from an open folder": ('os.open("fee", 0, dir_fd=os.open(folder, 0))', "."),
    "a path from a folder outside": ('open("project/fee")', "fee"),
    "a missing file": (MISSING, "missing"),
    "a link, and the folder above": ('(folder / "current/../fee").read_text()', "old/fee"),
    "a folder outside": ('(folder / "rules/fee").read_text()', "rules/fee"),
    "a pipe": ('os.open(folder / "pipe", os.O_NONBLOCK)', "pipe"),
    "a name of a library": (
        '(folder / "vendor/site-packages/fee").read_text()',
        "vendor/site-packages/fee",
    ),
    "SQLite": ("sqlite3.connect(file)", "fee"),
    "SQLite with an address": ('sqlite3.connect(f"file:{file}?mode=ro", uri=True)', "fee"),
    "its own text": ("Path(__file__).read_text()", "reference.py"),
    "a module and its text": ('(folder / "helper.py").read_text()\nimport helper', "helper.py"),
    "a module with a text as the name": ('import_module("helper")', "helper.py"),
    "a module that is not correct": (BROKEN, "broken.py"),
}


@pytest.mark.parametrize(("use", "name"), WAYS_TO_READ.values(), ids=[*WAYS_TO_READ])
def test_a_model_that_reads_a_file(tmp_path: Path, use: str, name: str) -> None:
    """py-fv does not compare the content, so the model is never `MODEL UNCHANGED`."""
    project = make(tmp_path, NUMBER + "return x", f"{FILE}{use}\n\n{NUMBER}return x")
    for place in ("fee", "old/fee", "old/v1/fee", "vendor/site-packages/fee", "../rules/fee"):
        (project / place).parent.mkdir(parents=True, exist_ok=True)
        (project / place).write_text("")
    (project / "helper.py").write_text("")
    (project / "broken.py").write_text("SPACE = = 1")
    (project / "current").symlink_to("old/v1")
    (project / "rules").symlink_to(tmp_path / "rules")
    os.mkfifo(tmp_path / "pipe")
    (project / "pipe").symlink_to(tmp_path / "pipe")
    commit(project)
    assert compared(project) == (3, "MODEL NOT COMPARED", [OTHER_WAY, name])


# The result depends on the first call. So only one order of the inputs shows the use of the file.
CACHE = """if x is FIRST:
        cache.setdefault(2, 1)
        return 0
    if 2 not in cache:
        cache[2] = {}
    return cache[2]"""
CALLS = {  # the result of the code, the use of the file, and the body of the model
    "each input": ("x", "int(file.read_text() == '')", "return x + {}"),
    "an import in the function": ("x", "0", "import fee\n    return x + {}"),
    "a simpler input after a failure": (
        "x if x < 2 else 0",
        "int(file.read_text() == '')",
        "return x + ({} if x == 2 else 0)",
    ),
    "only one order": ("0 if x else 1", "len(file.read_text())", CACHE.replace("FIRST", "True")),
    "the other order": ("1 if x else 0", "len(file.read_text())", CACHE.replace("FIRST", "False")),
}


@pytest.mark.parametrize(("code", "use", "model"), CALLS.values(), ids=[*CALLS])
def test_a_call_that_reads_a_file(tmp_path: Path, code: str, use: str, model: str) -> None:
    """py-fv looks at all calls of the model, also at the ones after a failure."""
    start = f"{FILE}cache = dict[int, int]()\n\n"
    signature = BOOLEAN if "cache" in model else NUMBER
    model = start + signature + model.replace("{}", use)
    project = make(tmp_path, f"{signature}return {code}", model)
    name = "fee.py" if "import fee" in model else "fee"
    (project / name).write_text("1")
    commit(project)
    assert compared(project)[1:] == ("MODEL NOT COMPARED", [OTHER_WAY, name])


def test_a_file_that_only_the_old_model_reads(tmp_path: Path) -> None:
    """The text of the model is the same, and no result of the tests changes."""
    model = FILE + "fees = file.read_text() if file.exists() else ''\n\n" + NUMBER
    model += 'return x + (1 if x == 777777 and fees == "1" else 0)'
    project = make(tmp_path, NUMBER + "return x", model)
    (project / "fee").write_text("1")
    commit(project)
    (project / "fee").unlink()
    assert compared(project) == (3, "MODEL NOT COMPARED", [OTHER_WAY, "fee"])


def test_a_new_case_that_reads_a_file(tmp_path: Path) -> None:
    """The file is not in git, so nobody can see it in the pull request."""
    project = make(tmp_path, NUMBER + "return x", f"{FILE}file.read_text()\n\n{NUMBER}return x")
    (project / ".gitignore").write_text("fee")
    commit(project)
    (project / "fee").write_text("")
    edit(project / "pyproject.toml", "[tool.pyfv.cases.f", "[tool.pyfv.cases.new")
    items = report_of(project, "--base", "main")["comparison"]["items"]
    assert items[0]["summary"] == "MODEL NOT COMPARED"
    assert items[0]["details"] == ["review the model and its types", OTHER_WAY, "fee"]
    assert items[1]["summary"] == "CASE REMOVED"


SIZE = "file.stat().st_size"
OTHER_USES = {  # the use of the file, and the body of the model
    "the size": (SIZE, "return x + {}"),
    "the existence": ("int(file.exists())", "return x + {}"),
    "a list of files": ('len([*folder.glob("fee")])', "return x + {}"),
    "a folder outside": ('int(os.path.exists("project/fee"))', "return x + {}"),
    "a path in a variable": ('int(os.path.exists(os.environ["FEE"]))', "return x + {}"),
    "only one order": (SIZE, CACHE.replace("FIRST", "True")),
    "the other order": (SIZE, CACHE.replace("FIRST", "False")),
}


@pytest.mark.parametrize(("use", "model"), OTHER_USES.values(), ids=[*OTHER_USES])
def test_a_model_that_uses_a_file_without_its_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, use: str, model: str
) -> None:
    """The old model runs with the same inputs. So py-fv does not need to know why it changed."""
    signature, code, is_free = NUMBER, "return x + 1", "x is" not in model
    if not is_free:
        signature, code = BOOLEAN, f"return int(x is not {'x is True' in model})"
    start = f"{FILE}cache = dict[int, int]()\n\n"
    project = make(tmp_path, signature + code, start + signature + model.replace("{}", use))
    (project / "fee").write_text("1")
    commit(project)
    monkeypatch.setenv("FEE", str(project / "fee"))
    assert compared(project) == (0, "MODEL UNCHANGED", [])
    if not is_free:
        (project / "fee").write_text("12")
        git(project, "commit", "-qam", "two")
        (project / "fee").write_text("1")
        value = "x is True" not in model
        change = f"For x={value}, the old model returns 2, and it now returns 1"
    else:
        (project / "fee").unlink()
        if use == SIZE:
            (project / "fee").write_text("")
        edit(project / "implementation.py", "x + 1", "x + 0")
        change = "For x=0, the old model returns 1, and it now returns 0"
    assert compared(project) == (3, "MODEL CHANGED", [change])


def test_the_example_after_a_failure(tmp_path: Path) -> None:
    """The report shows this input, so its result must not be the one of another model."""
    model = f"{FILE}\n{NUMBER}return x + ({SIZE} if x == 2 else 0)"
    project = make(tmp_path, NUMBER + "return x if x < 2 else 0", model)
    (project / "fee").write_text("1")
    commit(project)
    (project / "fee").write_text("")
    change = "For x=2, the old model returns 3, and it now returns 2"
    assert compared(project) == (1, "MODEL CHANGED", [change])


def test_an_old_model_that_does_not_run(tmp_path: Path) -> None:
    """The import of the old model succeeds, but its process stops."""
    model = "import os\n\n" + NUMBER + '_ = os.path.exists(__file__ + ".txt") or os._exit(0)\n'
    project = make(tmp_path, NUMBER + "return x", model + "    return x")
    commit(project)
    (project / "reference.py.txt").write_text("")
    git(project, "add", ".")  # else the base version also gets this file
    status, summary, [reason] = compared(project)
    assert (status, summary) == (3, "MODEL NOT COMPARED")
    assert reason.startswith("The model of the base version does not run with the same inputs: ")


def test_a_model_with_another_text(tmp_path: Path) -> None:
    """A person must look at it, so the old model does not run. It can have side effects."""
    old = f"{FILE}\n{NUMBER}Path({str(tmp_path / 'called')!r}).touch()\n    return x"
    project = make(tmp_path, NUMBER + "return x", old)
    commit(project)
    (project / "reference.py").write_text(f"{FILE}\n{NUMBER}return x")
    assert compared(project) == (3, "MODEL CHANGED", ["reference.py"])
    assert not (tmp_path / "called").exists()


def test_a_model_that_opens_the_code(tmp_path: Path) -> None:
    """No change of the code is necessary to see this."""
    model = f'{FILE}(folder / "implementation.py").read_text()\n\n{NUMBER}return x'
    project = make(tmp_path, NUMBER + "return x", model)
    commit(project)
    assert compared(project)[:2] == (3, "MODEL DEPENDS ON THE CODE")


WAIT = "import os\nimport signal\nfrom threading import Event\n"
IMPORTS = {
    "the only timer of the process": "signal.alarm(1)\nsignal.alarm(0)\nEvent().wait(20)\n",
    "a second process that continues": "if os.fork():\n    Event().wait(20)\n",
}


@pytest.mark.parametrize("wait", IMPORTS.values(), ids=[*IMPORTS])
def test_an_import_without_an_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wait: str
) -> None:
    """The first import has all modules of the project, before the time of a case starts."""
    project = make(tmp_path / "new", NUMBER + "return x", NUMBER + "return x")
    old = make(tmp_path / "old", NUMBER + "return x", f"{WAIT}{wait}\n{NUMBER}return x")
    monkeypatch.setattr(worker, "LONGEST_IMPORT", 1)
    set_requirement(old, '["test"]', "seconds = 2")
    set_requirement(project, '["prove"]', "")
    new = Tree(project, project, frozenset(), (str(project),), project)
    assert worker.seconds_for_import(new) is None, "a project without tests has no new limit"
    alone = Tree(old, old, frozenset(), (str(old),), old)
    for tree in (alone, replace(alone, new=new)):  # only the base version has a test
        with pytest.raises(ProgramError, match="the import of the project needs more than 2 sec"):
            worker.run(tree, read_cases(old), {}, compare=False)
    assert worker.seconds_for_import(replace(new, new=alone)) == 2


@pytest.mark.parametrize("is_imported", [True, False])
def test_the_limit_is_only_for_the_import(tmp_path: Path, is_imported: bool) -> None:
    if is_imported:
        (tmp_path / "imported").touch()
    command = [sys.executable, "-c", "import time; time.sleep(1)"]
    with subprocess.Popen(command) as process:
        if is_imported:
            assert worker.wait_for(process, 0, tmp_path / "imported") == 0
        else:
            with pytest.raises(ProgramError, match="needs more than 0 seconds"):
                worker.wait_for(process, 0, tmp_path / "imported")
            assert process.wait() == -signal.SIGKILL


def test_the_mark_after_the_import(tmp_path: Path) -> None:
    tree = Tree(tmp_path, tmp_path, frozenset(), (str(tmp_path),), tmp_path)
    worker.answer_for(tree, {}, {}, compare=False, imported=tmp_path / "imported")
    assert (tmp_path / "imported").exists()


NOT_RUN = (
    "The generated tests did not run, so py-fv does not know which files the model opens. "
    "Compare it without `--only`."
)


def test_a_case_that_did_not_run(text: Path) -> None:
    """`--only` leaves the case out, but the comparison contains it. A file can be unknown."""
    model = (
        "from importlib import import_module\n\nSPACE = import_module('helper').SPACE\n\n" + TEXT
    )
    model += "return text.removeprefix(SPACE)\n"
    (text / "reference.py").write_text(model + "\ndef g(x: int) -> int:\n    return x\n")
    (text / "other.py").write_text("def g(x: int) -> int:\n    return x + 0\n")
    with (text / "pyproject.toml").open("a") as file:
        file.write('[tool.pyfv.cases.g]\ncode = "other:g"\nmodel = "reference:g"\n')
    commit(text)
    edit(text / "helper.py", '" "', '"-"')
    report = report_of(text, "--base", "main", "--only", "g")
    first, second = report["comparison"]["items"]
    assert (first["summary"], first["details"]) == ("MODEL NOT COMPARED", [NOT_RUN])
    assert (second["summary"], report["exit_code"]) == ("MODEL UNCHANGED", 3)


def test_an_incomplete_run_has_no_comparison(text: Path) -> None:
    """It did not open all files, so it must not say anything about the model."""
    (text / "implementation.py").write_text("import os\n" + TEXT + "os._exit(0)")
    report = report_of(text, "--base", "main")
    assert (report["exit_code"], report["comparison"]["items"]) == (2, [])


def test_a_virtual_environment_in_the_repository() -> None:
    """The comparison never contains installed packages, so these files are not unknown."""
    for library in (json, pytest):  # the second one is not a library of py-fv
        assert library.__file__
        root = Path(library.__file__).parents[2]
        tree = Tree(root, root, frozenset(), (), root)
        assert files_in(tree, {library.__file__: True}) == {}


def test_a_weaker_requirement_is_never_hidden(text: Path) -> None:
    """The base version does not run. The message still says what the case loses."""
    set_requirement(text, BOTH)
    (text / "reference.py").write_text("import missing\n" + NUMBER + "return x")
    commit(text)
    git(text, "checkout", "-q", "HEAD^", "--", "reference.py")
    set_requirement(text, '["test"]')
    status, summary, details = compared(text)
    assert (status, summary) == (3, "MODEL NOT COMPARED")
    assert details[-1] == WEAKER.format("a proof")


def test_a_package_that_imports_the_code(tmp_path: Path) -> None:
    project = make(tmp_path, TEXT + "return text", "import shop\n" + TEXT + "return text")
    (project / "shop").mkdir()
    # This file is unknown too, but the more important message stays.
    (project / "shop/__init__.py").write_text(
        "import implementation\nopen(__file__ + '.txt').close()\n"
    )
    (project / "shop/__init__.py.txt").write_text("")
    commit(project)
    status, summary, _ = compared(project)
    assert (status, summary) == (3, "MODEL DEPENDS ON THE CODE")


WEAKER = "This version does not require {} any more"


@pytest.mark.parametrize(
    ("before", "after", "details"),
    [
        (
            (BOTH, "samples = 50"),
            ('["test"]', "samples = 50"),
            ["require = test (before: prove, test)", WEAKER.format("a proof")],
        ),
        (
            (BOTH, "samples = 50"),
            ('["prove"]', ""),
            ["require = prove (before: prove, test)", WEAKER.format("generated tests")],
        ),
        (
            ('["prove"]', ""),
            ('["test"]', "samples = 50"),
            ["require = test (before: prove)", WEAKER.format("a proof")],
        ),
        (
            ('["test"]', "samples = 50"),
            (BOTH, "samples = 50"),
            ["require = prove, test (before: test)"],
        ),
        (
            ('["test"]', "samples = 50"),
            ('["test"]', "samples = 5\nseed = 1"),
            [
                "testing.samples = 5 (before: 50)",
                "testing.seed = 1 (before: 42)",
                "This version requires fewer inputs",
            ],
        ),
        (
            ('["test"]', "samples = 50"),
            ('["test"]', "samples = 50\nseconds = 20\nmax_attempts = 60"),
            ["testing.max_attempts = 60 (before: 10000)", "testing.seconds = 20 (before: 30)"],
        ),
    ],
)
def test_a_changed_requirement(
    tmp_path: Path, before: tuple[str, str], after: tuple[str, str], details: list[str]
) -> None:
    """The proof does not read the helper, and the test does. This is not a change."""
    project = make(tmp_path, NUMBER + "return x", "import helper\n" + NUMBER + "return x")
    (project / "helper.py").write_text("SPACE = 1\n")
    set_requirement(project, *before)
    commit(project)
    set_requirement(project, *after)
    status, summary, found = compared(project)
    assert (status, summary) == (3, "MODEL CHANGED")
    assert [line.removeprefix("registration: ") for line in found] == details
    assert compared(project, "--accept-model-changes")[0] == 0


def test_the_default_values_are_not_a_change(tmp_path: Path) -> None:
    project = make(tmp_path, NUMBER + "return x", NUMBER + "return x")
    (project / "pyproject.toml").write_text(
        '[tool.pyfv.cases.f]\ncode = "implementation:f"\nmodel = "reference:f"\n'
    )
    commit(project)
    set_requirement(project, '["prove"]', "")
    assert compared(project) == (0, "MODEL UNCHANGED", [])


def test_a_weaker_case_in_another_project(tmp_path: Path) -> None:
    """The case moves, and another project keeps only its test."""
    same = NUMBER + "return x"
    first, second = (make(tmp_path / name, same, same, BOTH) for name in "ab")
    (second / "pyproject.toml").write_text("")
    git(tmp_path, "init", "-q", "-b", "main")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "base")
    set_requirement(first, '["test"]')
    set_requirement(second, '["test"]')
    items = report_of(second, "--base", "main")["comparison"]["items"]
    assert [item["summary"] for item in items] == ["NEW CASE", "CHANGED IN ANOTHER PROJECT"]


def test_a_changed_business_rule(tmp_path: Path) -> None:
    """The model and the code change together. Both methods accept it, and a person must look."""
    project = make(tmp_path, NUMBER + "return x", NUMBER + "return x", BOTH)
    commit(project)
    for file in ("implementation.py", "reference.py"):
        edit(project / file, "return x", "return x + 1")
    report = report_of(project, "--base", "main")
    [item] = report["comparison"]["items"]
    assert (report["exit_code"], item["summary"]) == (3, "MODEL CHANGED")
    assert item["old_model"]["agrees"] is False, "the old rule is history"
    edit(project / "implementation.py", "x + 1", "x + 2")
    assert report_of(project, "--base", "main")["exit_code"] == 1, "no review accepts a failure"


# --- The rules and the reports ---------------------------------------------------------------


def test_a_proof_against_a_test(tmp_path: Path) -> None:
    """If a proof and a test do not agree, then one of them is wrong."""
    names = [Obligation("project", "case", "f", name) for name in ("prove", "test")]
    evidence = [Evidence(names[0], ("PROVED",)), Evidence(names[1], ("MISMATCH",))]
    facts = Facts(names, evidence, "valid", "unchanged", "none", "confirmed")
    assert decide(facts).action is Action.INVESTIGATE


@pytest.fixture(scope="module")
def reports(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Json]:
    folder = tmp_path_factory.mktemp("reports")
    good = make(folder / "good", TEXT + "return text", TEXT + "return text")
    bad = make(folder / "bad", TEXT + "return text.strip()", TEXT + "return text")
    return {"good": report_of(good), "bad": report_of(bad)}


@pytest.mark.parametrize(
    ("name", "changes", "reason"),
    [
        ("bad", {"summary": "TESTED"}, "the summary must be FAILED"),
        ("bad", {"outcomes": ["TESTED"]}, "the findings do not give these outcomes"),
        ("bad", {"outcomes": ["TESTED"], "findings": []}, "the findings do not give"),
        ("bad", {"findings": []}, "the findings do not give these outcomes"),
        ("good", {"sample": None}, "the findings do not give these outcomes"),
        ("good", {"outcomes": []}, "is too short"),
        ("good", {"confirmation": "unstable"}, "the findings do not give these outcomes"),
        ("good", {"summary": "NOT TESTED"}, "the summary must be TESTED"),
    ],
)
def test_a_changed_report(
    reports: dict[str, Json], name: str, changes: dict[str, Any], reason: str
) -> None:
    report = json.loads(json.dumps(reports[name]))
    method(report, "test").update(changes)
    with pytest.raises(FormError, match=reason):
        proofs_in(report)


def test_a_report_without_a_required_method(reports: dict[str, Json]) -> None:
    report = json.loads(json.dumps(reports["good"]))
    report["subjects"][0]["required"] = ["prove", "test"]
    with pytest.raises(FormError, match="the methods are not the required ones"):
        proofs_in(report)
    validate(reports["good"])


def test_a_case_in_python_needs_only_a_proof() -> None:
    assert Case("a:f", "b:f").require == ("prove",)
