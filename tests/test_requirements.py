"""`pyproject.toml` says which methods a case needs. No change can make this weaker unnoticed."""

import json
import os
import re
import signal
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from projects import (
    CASE,
    NOT_READ,
    Json,
    edit,
    git,
    log_line,
    pyfv,
    report_of,
    validate,
    write_case,
)

from pyfv import worker
from pyfv.config import Case, ProgramError, read_cases
from pyfv.dependencies import IMPURE, IMPURE_WORDS, PURE, names_outside
from pyfv.gate import Action, Evidence, Facts, Obligation, decide
from pyfv.generator import Plan
from pyfv.reports import proofs_in
from pyfv.snapshot import Tree
from pyfv.source import Module
from pyfv.strict_json import FormError
from pyfv.testing import run_tests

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
    return report["exit_code"], item["summary"], [*item["details"], *item["lost"]]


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


LATER_IMPORT = r"""
from pathlib import Path
folder = Path(__file__).parent
if os.path.getsize(folder.parent / "imports") > 8:  # three for the proof, one for the inputs
    # Python does not report what a function in C does. This is the same as another program.
    helper = ctypes.CDLL(None).open(bytes(folder / "helper.py"), os.O_WRONLY | os.O_TRUNC)
    os.write(helper, (folder.parent / "new").read_bytes())
    os.close(helper)
from helper import step

"""


def test_a_file_that_changes_after_the_proof(tmp_path: Path) -> None:
    """The proof is about `x`, and all processes of the test see `x + 1`."""
    model = NUMBER + "return x"
    code = log_line(tmp_path / "imports", "1") + LATER_IMPORT + NUMBER + "return step(x)"
    project = make(tmp_path, code, model, BOTH)
    (project / "helper.py").write_text("def step(x: int) -> int:\n    return x\n")
    (project.parent / "new").write_text("def step(x: int) -> int:\n    return x + 1\n")
    report = report_of(project)
    assert method(report, "prove")["summary"] == "PROVED"
    [finding] = method(report, "test")["findings"]
    assert "helper is not the file that py-fv checked" in finding["reason"]
    assert (method(report, "test")["summary"], report["exit_code"]) == ("NOT TESTED", 2)


@pytest.mark.parametrize("way", NOT_READ)
@pytest.mark.parametrize("is_code", [True, False], ids=["code", "model"])
def test_a_refused_function_does_not_run(tmp_path: Path, way: str, is_code: bool) -> None:
    texts = (NOT_READ[way], NUMBER + "return x")
    project = make(tmp_path, *(texts if is_code else texts[::-1]))
    report = report_of(project)
    [finding] = method(report, "test")["findings"]
    assert finding["outcome"] == "ERROR"
    assert not [*tmp_path.rglob("runs")]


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


@pytest.mark.parametrize("listed", ['["vat"]', '("vat",)'])
def test_a_star_import_loads_each_part(tmp_path: Path, listed: str) -> None:
    """No text contains `import vat`, but Python loads this file."""
    project = make(tmp_path, NUMBER + "return x", f"from load import FEE\n{NUMBER}return x * FEE")
    (project / "rates").mkdir()
    (project / "rates/__init__.py").write_text(f"__all__ = {listed}\n")
    (project / "rates/vat.py").write_text("FEE = 1\n")
    (project / "load.py").write_text("from rates import *\nFEE = vat.FEE\n")
    commit(project)
    assert compared(project) == (0, "MODEL UNCHANGED", [])
    edit(project / "rates/vat.py", "1", "0 + 1")
    assert compared(project) == (3, "MODEL CHANGED", ["rates/vat.py"])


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
    lost = "The new model permits fewer inputs, for example not x=0"
    details = ["shop/__init__.py", "shop/types.py", lost]
    assert compared(project) == (3, "MODEL CHANGED", details)


OUTSIDE = "The model uses parts that py-fv cannot compare. A person must look at them:"
START = {
    "Python modules": "import collections.abc\nimport datetime as dt\nimport json, math, re\n"
    "from collections import Counter, abc\nfrom collections.abc import Mapping\n"
    "from dataclasses import dataclass, field\nfrom decimal import ROUND_HALF_UP, Decimal\n"
    "from enum import Enum\nfrom functools import cache\nfrom typing import Annotated, NamedTuple\n"
    "from urllib.parse import quote\npattern = re.compile('a')\n",
    "types": "from __future__ import annotations\nfrom typing import TYPE_CHECKING\n"
    "if TYPE_CHECKING:\n    from collections.abc import Iterable\n",
    "a name inside a class or a function": "class Form:\n    input = 1\n"
    "    def compile(self, open):\n        return self.input + open\n",
    "a folder without a file": "import tools.fees as own\nfrom tools import fees\n"
    "from tools.fees import FEE\n",
    "a package": "import pack.sub\nfrom pack import thing\nfrom pack.sub import other\n"
    "def g():\n    from pack import later\n",
}


def with_files(tmp_path: Path, start: str) -> Path:
    project = make(tmp_path, NUMBER + "return x", f"{start}\n{NUMBER}return x")
    texts = {
        "tools/fees.py": "FEE = 1\n",
        "tools/late.py": "",
        "pack/__init__.py": "thing, later = 1, None\n",
        "pack/sub.py": "from . import thing\nfrom .more import *\n",
        "pack/more.py": "other = 1\n",
        "pack/later.py": "FEE = 1\n",
        "late.py": "FEE = 1\n",
        "reads.py": "import os\n",
        "star.py": "from os.path import *\n",
        "names.py": "from typing import *\n",
        "broken.py": "FEE = = 1\n",
    }
    for name, content in texts.items():
        (project / name).parent.mkdir(exist_ok=True)
        (project / name).write_text(content)
    commit(project)
    return project


@pytest.mark.parametrize("start", START.values(), ids=[*START])
def test_a_model_that_only_calculates(tmp_path: Path, start: str) -> None:
    assert compared(with_files(tmp_path, start)) == (0, "MODEL UNCHANGED", [])


OUTSIDE_USES = {  # the start of the model, and what the message names
    "import os.path": "`os` in reference.py",
    "from pathlib import Path": "`pathlib` in reference.py",
    "import sys": "`sys` in reference.py",  # it has no file
    "from star import join": "`os.path` in star.py",
    "from warnings import formatwarning": "`warnings` in reference.py",  # it shows a line of a file
    "from zoneinfo import ZoneInfo": "`zoneinfo` in reference.py",
    "import urllib.request": "`urllib.request` in reference.py",
    "import pytest": "`pytest` in reference.py",  # an installed package
    "import reads": "`os` in reads.py",
    "def g():\n    return open('fee')": "`open` in reference.py",
    "g = [lambda use=open: use]": "`open` in reference.py",
    "from functools import partial\nopen = partial(open)": "`open` in reference.py",
    "from typing import get_type_hints as g": "`get_type_hints` in reference.py",
    "import typing\ng = typing.ForwardRef": "`ForwardRef` in reference.py",
    "import typing\ng = getattr(typing, 'get_annotations', 1)": "`get_annotations` in reference.py",
    "from contextlib import chdir": "`chdir` in reference.py",  # it needs a folder
    "from functools import singledispatch": "`singledispatch` in reference.py",
    "def g():\n    help('late')": "`help` in reference.py",  # it imports this module
    "class A:\n    fee = eval('1')": "`eval` in reference.py",
    "fee = __loader__": "`__loader__` in reference.py",
    "late = __import__('late')": "`__import__` in reference.py",
    "def g():\n    from late import FEE": "`late` in reference.py",
    "import tools\n\ndef g():\n    from tools import late": "`tools.late` in reference.py",
    # The package already has another value with this name, but this `import` loads the file.
    "import pack\n\ndef g():\n    import pack.later": "`pack.later` in reference.py",
    "import names": "`typing.*` in names.py",
    "try:\n    import broken\nexcept SyntaxError:\n    pass": "`broken` in reference.py",
}


@pytest.mark.parametrize(("start", "name"), OUTSIDE_USES.items())
def test_a_model_that_uses_something_else(tmp_path: Path, start: str, name: str) -> None:
    """The text is equal, but it is not all that the result depends on."""
    project = with_files(tmp_path, start)
    assert compared(project) == (3, "MODEL NOT COMPARED", [OUTSIDE, name])


@pytest.mark.parametrize("versions", [(False, True), (True, False), (True, True)])
@pytest.mark.parametrize("start", ["import difflib", "from collections import Counter"])
def test_a_file_with_the_name_of_a_python_module(
    tmp_path: Path, start: str, versions: tuple[bool, bool]
) -> None:
    """`difflib` imports `heapq` at its start, and `Counter` imports it only in a call."""
    project = make(tmp_path, NUMBER + "return x", f"{start}\n\n{NUMBER}return x")
    for has_file in versions:
        (project / "heapq.py").unlink(missing_ok=True)
        if has_file:
            (project / "heapq.py").write_text("def nlargest(n, values):\n    return values[:n]\n")
        if not (project / ".git").exists():
            commit(project)
    details = [OUTSIDE, "heapq.py takes the place of a Python module"]
    assert compared(project) == (3, "MODEL NOT COMPARED", details)


@pytest.mark.parametrize("versions", [(False, True), (True, False)])
def test_a_file_in_another_folder_of_the_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, versions: tuple[bool, bool]
) -> None:
    """py-fv has already loaded `ipaddress` of Python. This does not hide the file."""
    project = make(tmp_path, NUMBER + "return x", f"import urllib.parse\n\n{NUMBER}return x")
    (project / "src").mkdir()
    (project / "src/keep.txt").touch()
    for has_file in versions:
        (project / "src/ipaddress.py").unlink(missing_ok=True)
        if has_file:
            (project / "src/ipaddress.py").write_text("def ip_address(text):\n    return text\n")
        if not (project / ".git").exists():
            commit(project)
    monkeypatch.setenv("PYTHONPATH", str(project / "src"), prepend=os.pathsep)
    details = [OUTSIDE, "src/ipaddress.py takes the place of a Python module"]
    assert compared(project) == (3, "MODEL NOT COMPARED", details)


def test_the_document_names_each_module() -> None:
    text = (Path(__file__).parents[1] / "docs/TESTS.md").read_text()
    section = text.partition("### Python modules for a model")[2].partition("\n## ")[0]
    assert {*re.findall(r"`(\w[\w.]*)`", section)} == PURE | IMPURE | IMPURE_WORDS


def test_a_module_that_is_not_a_text(tmp_path: Path) -> None:
    """Only the import knows what such a file does."""
    project = with_files(tmp_path, "from tools import fees")
    module = Module("tools.fees")
    fees = ModuleType("tools.fees")
    fees.__file__ = str(project / "tools/fees.so")
    with pytest.MonkeyPatch.context() as patch:
        patch.setitem(sys.modules, "tools.fees", fees)
        tree = Tree(project, project, frozenset(), (), project)
        assert [*names_outside(tree, module)] == ["tools.fees"]


def test_a_new_case_that_uses_something_else(tmp_path: Path) -> None:
    project = make(tmp_path, NUMBER + "return x", f"import os\n\n{NUMBER}return x")
    commit(project)
    edit(project / "pyproject.toml", "[tool.pyfv.cases.f", "[tool.pyfv.cases.new")
    items = report_of(project, "--base", "main")["comparison"]["items"]
    assert items[0]["summary"] == "MODEL NOT COMPARED"
    details = ["review the model and its types", OUTSIDE, "`os` in reference.py"]
    assert (items[0]["details"], items[1]["summary"]) == (details, "CASE REMOVED")


def test_a_proof_can_use_other_modules(tmp_path: Path) -> None:
    """The proof reads each line of the model, so an import alone is not important."""
    project = make(tmp_path, NUMBER + "return x", f"import os\n\n{NUMBER}return x", BOTH)
    commit(project)
    assert compared(project) == (0, "MODEL UNCHANGED", [])


def test_a_model_that_needs_no_other_part_any_more(tmp_path: Path) -> None:
    """The correct way: the data is now in a Python file, and git shows each change of it."""
    start = "from pathlib import Path\n\nFEE = int(Path(__file__).with_name('fee').read_text())\n"
    project = make(tmp_path, NUMBER + "return x + 1", f"{start}{NUMBER}return x + FEE")
    (project / "fee").write_text("1")
    commit(project)
    (project / "reference.py").write_text(f"from data import FEE\n\n{NUMBER}return x + FEE")
    (project / "data.py").write_text("FEE = 1\n")
    number, summary, details = compared(project)
    assert (number, summary) == (3, "MODEL CHANGED")
    assert details[-2:] == ["data.py", "reference.py"]  # the first one is the file of `pathlib`


def test_the_comparison_never_runs_a_model(tmp_path: Path) -> None:
    """The comparison only reads the base version. A model can have side effects."""
    file = tmp_path / "calls"
    model = f"import os\n\n{NUMBER}os.close(os.open({str(file)!r}, os.O_CREAT))\n    return x"
    project = make(tmp_path, NUMBER + "return x", model)
    commit(project)
    (project / "reference.py").write_text(f"import os\n\n{NUMBER}return x")
    details = [OUTSIDE, "`os` in reference.py"]
    assert compared(project) == (3, "MODEL NOT COMPARED", ["reference.py", *details])
    assert not file.exists()


WAIT = "import os\nimport signal\nfrom threading import Event\n"
IMPORTS = {
    "the only timer of the process": "signal.alarm(1)\nsignal.alarm(0)\nEvent().wait(20)\n",
    "a second process that continues": "if os.fork():\n    Event().wait(20)\n",
}


@pytest.mark.parametrize("methods", ['["test"]', '["prove"]'])
@pytest.mark.parametrize("wait", IMPORTS.values(), ids=[*IMPORTS])
def test_an_import_without_an_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wait: str, methods: str
) -> None:
    """The first import has all modules of the project, before the time of a case starts."""
    model = f"{WAIT}{wait}\n{NUMBER}return x"
    project = make(tmp_path, NUMBER + "return x", model)
    set_requirement(project, methods, "")
    monkeypatch.setattr(worker, "LONGEST_IMPORT", 2)
    tree = Tree(project, project, frozenset(), (str(project),), project)
    with pytest.raises(ProgramError, match="the import of the project needs more than 2 seconds"):
        worker.run(tree, read_cases(project), {}, compare=False)


@pytest.mark.parametrize("is_imported", [True, False])
def test_the_limit_is_only_for_the_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, is_imported: bool
) -> None:
    monkeypatch.setattr(worker, "LONGEST_IMPORT", 0)
    if is_imported:
        (tmp_path / "imported").touch()
    command = [sys.executable, "-c", "import time; time.sleep(1)"]
    with subprocess.Popen(command) as process:
        if is_imported:
            assert worker.wait_for(process, tmp_path / "imported") == 0
        else:
            with pytest.raises(ProgramError, match="needs more than 0 seconds"):
                worker.wait_for(process, tmp_path / "imported")
            assert process.wait() == -signal.SIGKILL


def test_the_mark_after_the_import(tmp_path: Path) -> None:
    tree = Tree(tmp_path, tmp_path, frozenset(), (str(tmp_path),), tmp_path)
    worker.answer_for(tree, {}, {}, {}, tmp_path / "imported")
    assert (tmp_path / "imported").exists()


def test_a_case_that_did_not_run(text: Path) -> None:
    """`--only` leaves the case out, but the comparison contains it. It needs no run."""
    (text / "other.py").write_text(NUMBER + "return x + 0\n")
    (text / "others.py").write_text(NUMBER + "return x\n")
    with (text / "pyproject.toml").open("a") as file:
        file.write('[tool.pyfv.cases.g]\ncode = "other:f"\nmodel = "others:f"\n')
    commit(text)
    edit(text / "helper.py", '" "', '"-"')
    report = report_of(text, "--base", "main", "--only", "g")
    first, second = report["comparison"]["items"]
    assert (first["summary"], first["details"]) == ("MODEL CHANGED", ["helper.py"])
    assert (second["summary"], report["exit_code"]) == ("MODEL UNCHANGED", 3)


@pytest.mark.parametrize("is_submodule", [False, True])
@pytest.mark.parametrize("place", ["vendor/site-packages", "lib"])
def test_a_shared_file_with_the_path_of_a_package(
    tmp_path: Path, place: str, is_submodule: bool
) -> None:
    """The link has the path of an installed package, but the file is in git."""
    start = "import sys\nfrom pathlib import Path\n"
    start += f'sys.path.insert(0, str(Path(__file__).parent / "{place}"))\nimport helper\n\n'
    project = make(tmp_path, *[start + NUMBER + "return helper.inc(x)"] * 2)
    shared = project / "shared"
    shared.mkdir()
    (shared / "helper.py").write_text("def inc(x: int) -> int:\n    return x + 1\n")
    if is_submodule:  # git then lists only the folder
        commit(shared)
    (project / place).mkdir(parents=True)
    (project / place / "helper.py").symlink_to(shared / "helper.py")
    commit(project)
    report = report_of(project)
    assert report["exit_code"] == 2
    [finding] = method(report, "test")["findings"]
    assert finding["reason"].startswith("both functions use inc in helper.py")


@pytest.mark.parametrize("methods", ['["test"]', BOTH])
def test_a_project_of_links(tmp_path: Path, methods: str) -> None:
    """A deployment can have links to the sources in a folder with the name `site-packages`."""
    sources = tmp_path / "src"
    sources.mkdir()
    model = "from rates import inc\n" + NUMBER + "return inc(x)"
    project = make(tmp_path / "vendor/site-packages", NUMBER + "return x + 1", model, methods)
    (project / "rates.py").write_text("def inc(x: int) -> int:\n    return x + 1\n")
    for file in project.glob("*.py"):
        file.rename(sources / file.name)
        file.symlink_to(Path("../../../src", file.name))
    commit(tmp_path)
    (sources / "rates.py").write_text("def inc(x: int) -> int:\n    return x + 2\n")
    (sources / "implementation.py").write_text(NUMBER + "return x + 2")
    number, summary, details = compared(project)
    assert (number, summary) == (3, "MODEL CHANGED")
    assert details[-1].endswith("src/rates.py")


def test_an_incomplete_run_shows_a_weaker_requirement(text: Path) -> None:
    (text / "implementation.py").write_text("import os\n" + TEXT + "os._exit(0)")
    set_requirement(text, '["test"]', "samples = 9")
    report = report_of(text, "--base", "main")
    [item] = report["comparison"]["items"]
    assert report["exit_code"] == 2
    assert item["lost"] == ["This version requires fewer inputs"]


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
