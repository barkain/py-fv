"""`pyproject.toml` says which methods a case needs. No change can make this weaker unnoticed."""

import json
import signal
import sqlite3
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
    assert compared(project) == (3, "MODEL CHANGED", ["shop/__init__.py", "shop/types.py", OTHER])


OTHER = (
    "The model of the base version does not run with the same inputs: its parameters are different"
)
DYNAMIC = {
    "a text as the name": 'import importlib\nSPACE = importlib.import_module("helper").SPACE\n'
    + TEXT,
    "during the call": TEXT + 'SPACE = __import__("helper").SPACE\n    ',
    "a file descriptor": "import os\nfrom pathlib import Path\n"
    + 'SPACE = chr(os.read(os.open(Path(__file__).with_name("helper.py"), os.O_RDONLY), 10)[9])\n'
    + TEXT,
    "a data file": "from pathlib import Path\n"
    + 'SPACE = Path(__file__).with_name("helper.py").read_text()[9]\n'
    + TEXT,
}


@pytest.mark.parametrize("start", DYNAMIC.values(), ids=[*DYNAMIC])
def test_a_file_that_no_import_names(text: Path, start: str) -> None:
    """The process of the model shows it, so py-fv can compare its content."""
    (text / "reference.py").write_text(start + "return text.removeprefix(SPACE)\n")
    commit(text)
    assert compared(text) == (0, "MODEL UNCHANGED", [])
    edit(text / "helper.py", '" "', '"-"')
    status, summary, details = compared(text)
    changed = "For text=' ', the old model returns '', and it now returns ' '"
    assert (status, summary, details) == (1, "MODEL CHANGED", ["helper.py", changed])
    edit(text / "pyproject.toml", "[tool.pyfv.cases.f", "[tool.pyfv.cases.new")
    items = report_of(text, "--base", "main")["comparison"]["items"]
    assert [item["summary"] for item in items] == ["NEW CASE", "CASE REMOVED"]


FILE = 'import os\nfrom pathlib import Path\nfile = Path(__file__).with_name("fee")\n'
OPTIONAL = """
try:
    fee = int(file.read_text())
except FileNotFoundError:
    fee = 0
"""
FOLDER = 'fee = int(os.read(os.open("fee", 0, dir_fd=os.open(file.parent, 0)), 9))\n'
WAYS = {  # how a model can use a file, the new content of the file, and what py-fv names
    "a file that is missing now": (OPTIONAL, None, ["fee"]),
    "a path from a folder": (FOLDER, "0", []),
    "the size": ("fee = file.stat().st_size\n", "", []),
    "the existence": ("fee = int(file.exists())\n", None, []),
    "a list": ('fee = len([*file.parent.glob("fee")])\n', None, []),
}


@pytest.mark.parametrize(("use", "content", "names"), WAYS.values(), ids=[*WAYS])
def test_a_changed_result_of_the_model(
    tmp_path: Path, use: str, content: str | None, names: list[str]
) -> None:
    """The old model runs with the same inputs. So py-fv does not need to know why it changed."""
    model = FILE + use + NUMBER + "return x + fee"
    project = make(tmp_path, NUMBER + "return x + 1", model)
    (project / "fee").write_text("1")
    commit(project)
    assert compared(project) == (0, "MODEL UNCHANGED", [])
    (project / "fee").unlink()
    if content is not None:
        (project / "fee").write_text(content)
    edit(project / "implementation.py", "x + 1", "x + 0")
    changed = "For x=0, the old model returns 1, and it now returns 0"
    assert compared(project) == (3, "MODEL CHANGED", [*names, changed])


def test_an_absolute_path_in_a_variable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """For the old model, the path must lead to the base version."""
    model = 'import os\n\nfee = os.stat(os.environ["FEE"]).st_size\n' + NUMBER + "return x + fee"
    project = make(tmp_path, NUMBER + "return x + 1", model)
    (project / "fee").write_text("1")
    commit(project)
    monkeypatch.setenv("FEE", str(project / "fee"))
    assert compared(project) == (0, "MODEL UNCHANGED", [])
    (project / "fee").write_text("")
    edit(project / "implementation.py", "x + 1", "x + 0")
    changed = "For x=0, the old model returns 1, and it now returns 0"
    assert compared(project) == (3, "MODEL CHANGED", [changed])


def test_only_the_inputs_of_the_sample_are_important(tmp_path: Path) -> None:
    """After a failure, more inputs run. The old model does not run with them."""
    model = FILE + NUMBER + 'os.close(os.open(f"{file}{x}", os.O_CREAT))\n    return x'
    project = make(tmp_path, NUMBER + "return x if x < 10 else 0", model)
    tree = Tree(project, project, frozenset(), (str(project),), project)
    found = run_tests(tree, CASE, Plan(samples=20)).model
    assert found is not None
    names = {f"fee{row[0].value}" for row in found.outcomes}
    assert {name for path in found.opened if (name := Path(path).name).startswith("fee")} == names
    assert len({*project.glob("fee*")}) > len(names), "the test for a simpler input did not run"


def test_a_comment_can_be_data(tmp_path: Path) -> None:
    """The model reads its own text. A normal import of the same file needs no comments."""
    model = "# fee=1\n" + FILE + "fee = int(Path(__file__).read_text()[6])\n"
    project = make(tmp_path, NUMBER + "return x + 1", model + NUMBER + "return x + fee")
    commit(project)
    edit(project / "reference.py", "fee=1", "fee=1, as agreed")
    assert compared(project) == (3, "MODEL CHANGED", ["reference.py"])


TABLE = """import sqlite3
from pathlib import Path

file = Path(__file__).with_name("fees")
rows = dict(sqlite3.connect({}).execute("select * from fee"))

"""


@pytest.mark.parametrize("name", ["file", 'f"file:{file}?mode=ro", uri=True'])
def test_a_table_in_sqlite(tmp_path: Path, name: str) -> None:
    """The changed row belongs to an input that no test uses. SQLite opens its file itself."""
    project = make(
        tmp_path,
        NUMBER + "return x",
        TABLE.replace("{}", name) + NUMBER + "return x + rows.get(x, 0)",
    )

    def fill(fee: int) -> None:
        (project / "fees").unlink(missing_ok=True)
        connection = sqlite3.connect(project / "fees")
        connection.execute("create table fee(x, fee)")
        connection.execute("insert into fee values (777777, ?)", (fee,))
        connection.commit()
        connection.close()

    fill(1)
    commit(project)
    fill(2)
    assert compared(project) == (3, "MODEL CHANGED", ["fees"])


READ = """from pathlib import Path

text = Path(__file__).with_name("current").joinpath("../fees").read_text()
fees = dict(line.split("=") for line in text.splitlines())

"""


def test_another_target_of_a_link(tmp_path: Path) -> None:
    """The path contains `..` after a link, and no result of the tests changes."""
    model = READ + NUMBER + 'return x + int(fees.get(str(x), "0"))'
    project = make(tmp_path, NUMBER + "return x", model)
    for name in ("old", "new"):
        (project / name / "v1").mkdir(parents=True)
        (project / name / "v1/empty").write_text("")
        (project / name / "fees").write_text(f"777777={len(name)}")
    (project / "current").symlink_to("old/v1")
    commit(project)
    assert compared(project) == (0, "MODEL UNCHANGED", [])
    (project / "old/fees").write_text("777777=4")
    assert compared(project) == (3, "MODEL CHANGED", ["old/fees"])
    git(project, "checkout", "--", "old")
    (project / "current").unlink()
    (project / "current").symlink_to("new/v1")
    assert compared(project) == (3, "MODEL CHANGED", ["new/fees", "old/fees"])


def test_a_file_that_is_not_in_git(tmp_path: Path) -> None:
    """Nobody can see a change of this file in a pull request."""
    project = make(tmp_path, NUMBER + "return x + 1", FILE + OPTIONAL + NUMBER + "return x + fee")
    (project / ".gitignore").write_text("fee")
    commit(project)
    (project / "fee").write_text("1")
    reason = "The model opens files that are not in git:"
    assert compared(project) == (3, "MODEL NOT COMPARED", [reason, "fee"])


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


def test_an_old_model_with_other_parameters(tmp_path: Path) -> None:
    """The text shows the change already. The old model cannot have the inputs of the new one."""
    project = make(tmp_path, NUMBER + "return x", NUMBER + "return x")
    commit(project)
    for name in ("implementation.py", "reference.py"):
        edit(project / name, "x: int", "x: int, y: int")
    assert compared(project) == (3, "MODEL CHANGED", ["reference.py", OTHER])


def test_a_file_that_is_data_and_also_a_module(tmp_path: Path) -> None:
    """The import comes later, and it must not hide that the comment is important."""
    model = FILE + 'fee = int(file.with_name("helper.py").read_text()[6])\n' + NUMBER
    project = make(tmp_path, NUMBER + "return x + 1", model + "import helper\n    return x + fee")
    (project / "helper.py").write_text("# fee=1\n")
    commit(project)
    edit(project / "helper.py", "fee=1", "fee=1, as agreed")
    assert compared(project) == (3, "MODEL CHANGED", ["helper.py"])


def test_a_comment_in_a_file_that_only_an_import_reads(text: Path) -> None:
    model = DYNAMIC["a text as the name"] + "return text.removeprefix(SPACE)\n"
    (text / "reference.py").write_text(model)
    commit(text)
    (text / "helper.py").write_text("# a space\n" + (text / "helper.py").read_text())
    assert compared(text) == (0, "MODEL UNCHANGED", [])


@pytest.mark.parametrize("end", ["=", "\0"])
def test_an_import_that_fails(text: Path, end: str) -> None:
    """The model continues without the module, and the result stays the same."""
    model = "try:\n    import broken\nexcept SyntaxError:\n    pass\n\n"
    (text / "reference.py").write_text(model + (text / "reference.py").read_text())
    (text / "broken.py").write_text("SPACE = 1" + end)
    commit(text)
    assert compared(text) == (0, "MODEL UNCHANGED", [])
    (text / "broken.py").write_text("SPACE = 2" + end)
    assert compared(text) == (3, "MODEL CHANGED", ["broken.py"])


def test_a_model_that_opens_the_code(tmp_path: Path) -> None:
    """No change of the code is necessary to see this."""
    model = (
        'from pathlib import Path\n\nPath(__file__).with_name("implementation.py").read_text()\n'
    )
    project = make(tmp_path, NUMBER + "return x", model + NUMBER + "return x")
    commit(project)
    assert compared(project)[:2] == (3, "MODEL DEPENDS ON THE CODE")


def test_an_import_without_an_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The first import has all modules of the project, before the time of a case starts."""
    model = "from threading import Event\n\nEvent().wait(20)\n" + NUMBER + "return x"
    project = make(tmp_path, NUMBER + "return x", model)
    monkeypatch.setattr(worker, "LONGEST_IMPORT", 1)
    set_requirement(project, '["test"]', "seconds = 2")
    tree = Tree(project, project, frozenset(), (str(project),), project)
    for used in (tree, replace(tree, new=tree)):  # the base version has the same limit
        with pytest.raises(ProgramError, match="the import of the project needs more than 2 sec"):
            worker.run(used, read_cases(project), {}, compare=False)
    set_requirement(project, '["prove"]', "")
    assert worker.seconds_for_import(tree) is None, "a project without tests has no new limit"
    worker.answer_for(tree, {}, {}, compare=False, limit=100)
    assert signal.alarm(0) == 0, "the limit is only for the import"


NOT_RUN = (
    "The generated tests did not run, so py-fv does not know which files the model opens. "
    "Compare it without `--only`."
)


def test_a_case_that_did_not_run(text: Path) -> None:
    """`--only` leaves the case out, but the comparison contains it. A file can be unknown."""
    model = DYNAMIC["a text as the name"] + "return text.removeprefix(SPACE)\n"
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
    root = Path(json.__file__).parents[1]
    tree = Tree(root, root, frozenset(), (), root)
    assert files_in(tree, {json.__file__: True}) == {}


def test_a_link_to_a_file_outside(tmp_path: Path) -> None:
    """Git contains only the link. The base version has another place, so it finds another file."""
    project = make(tmp_path, NUMBER + "return x", FILE + OPTIONAL + NUMBER + "return x + 0 * fee")
    (tmp_path / "fee").write_text("1")
    (project / "fee").symlink_to("../fee")
    commit(project)
    assert compared(project) == (3, "MODEL CHANGED", ["fee"])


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
