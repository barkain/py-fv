"""The import of a project can depend on the modules that Python already loaded.

py-fv loads many modules for its own work, and a program in production does not have them. So for a
verdict, a second process imports the project before py-fv. The examples use `urllib.parse`: py-fv
loads it, but `import urllib` does not.
"""

import subprocess
import sys
from pathlib import Path

import pytest
from test_process import run, write

from pyfv import worker
from pyfv.config import System, read_cases
from pyfv.snapshot import Tree
from pyfv.worker import Answer, Identity, without_differences

CASE = '[tool.pyfv.cases.{0}]\ncode = "{1}:f"\nmodel = "{2}:f"\n'
HEAD = "def f(x: int) -> int:\n    return "
RATES = "def adjust(x: int) -> int:\n    return x"
IS_NEW = "import importlib, os, sys, urllib\nif not hasattr(urllib, 'parse'):\n    "
OTHER_FOLDER = "sys.path.insert(0, os.path.join(os.path.dirname(__file__), 'legacy'))\n"
# With this code, only a new Python uses `legacy/rates.py`, and the result is wrong.
CODE = f"{IS_NEW}{OTHER_FOLDER}from rates import adjust\n\n{HEAD}adjust(x)\n"
FILES = {
    "pyproject.toml": CASE.format("c", "impl", "policy"),
    "impl.py": CODE,
    "policy.py": f"{HEAD}x\n",
    "rates.py": f"{RATES}\n",
    "legacy/rates.py": f"{RATES} + 1\n",
}


def test_a_new_python_uses_another_file(tmp_path: Path) -> None:
    write(tmp_path, FILES)
    code, output = run(tmp_path)
    assert "c: NOT TRANSLATABLE" in output
    assert worker.DEPENDS in output
    assert f"rates is then {tmp_path.resolve() / 'legacy' / 'rates.py'}" in output
    assert code == 1


def test_an_earlier_case_loads_the_module(tmp_path: Path) -> None:
    """In production, nobody imports the model of the first case. The first case stays proved."""
    cases = CASE.format("a", "a", "a_policy") + FILES["pyproject.toml"]
    model = f"import urllib.parse\n{HEAD}x\n"
    write(tmp_path, {**FILES, "pyproject.toml": cases, "a.py": f"{HEAD}x\n", "a_policy.py": model})
    code, output = run(tmp_path)
    assert "a: PROVED" in output
    assert "c: NOT TRANSLATABLE" in output
    assert code == 1


def test_a_new_python_loads_a_class_again(tmp_path: Path) -> None:
    """Then the two functions return different classes, although each one alone is correct."""
    records = "from dataclasses import dataclass\n\n@dataclass(frozen=True)\nclass R:\n    n: int\n"
    function = "from records import R\n\ndef f(x: int) -> R:\n    return R(x)\n"
    model = f"import records\n{IS_NEW}importlib.reload(records)\n{function}"
    write(tmp_path, {**FILES, "records.py": records, "impl.py": function, "policy.py": model})
    code, output = run(tmp_path)
    assert f"c: NOT TRANSLATABLE\n  {worker.DEPENDS}\n" in output
    assert code == 1


def test_an_import_that_works_only_with_pyfv(tmp_path: Path) -> None:
    code = f"import urllib\nNAME = urllib.parse.quote('a')\n\n{HEAD}x\n"
    write(tmp_path, {**FILES, "impl.py": code})
    result = subprocess.run(
        [sys.executable, "-B", "-m", "pyfv.cli", "."],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    status, output = result.returncode, result.stdout + result.stderr
    assert "In a new Python that has not loaded py-fv: Cannot import impl: AttributeError" in output
    assert status == 2


def test_a_system_with_another_operator(tmp_path: Path) -> None:
    write(tmp_path, {**FILES, "s.tla": "---- MODULE s ----\nCONSTANT F(_)\n====\n"})
    tree = Tree(tmp_path, tmp_path, frozenset(), (str(tmp_path), *sys.path), tmp_path)
    systems = {name: System("s.tla", {"F": f"{name}:f"}) for name in ("impl", "policy")}
    found = worker.run(tree, {}, systems, compare=False).systems
    assert found["impl"].untranslatable == worker.DEPENDS
    assert found["policy"].untranslatable is None


def test_a_project_that_does_not_depend_on_it(tmp_path: Path) -> None:
    """Both processes give exactly the same answer."""
    write(tmp_path, {**FILES, "impl.py": f"from rates import adjust\n\n{HEAD}adjust(x)\n"})
    tree = Tree(tmp_path, tmp_path, frozenset(), (str(tmp_path), *sys.path), tmp_path)
    found = worker.run(tree, read_cases(tmp_path), {}, compare=True)
    assert found.cases["c"].untranslatable is None
    assert found.identities["c"].problem is None
    assert found.identities["c"].files.keys() == {"impl", "policy", "rates"}


@pytest.mark.parametrize("part", ["cases", "identities"])
def test_a_difference_removes_the_result(tmp_path: Path, part: str) -> None:
    """The files stay known, because the generated tests compare them."""
    write(tmp_path, {**FILES, "impl.py": f"{HEAD}x\n"})
    tree = Tree(tmp_path, tmp_path, frozenset(), (str(tmp_path), *sys.path), tmp_path)
    found = worker.run(tree, read_cases(tmp_path), {}, compare=False)
    assert without_differences(found, found) == found
    parts = {"cases": found.cases, "identities": found.identities, "systems": {}}
    other = Answer(**{**parts, part: {}}, described={})  # type: ignore[arg-type]
    after = without_differences(found, other)
    assert after.cases["c"].untranslatable == worker.DEPENDS
    files = found.identities["c"].files
    assert after.identities["c"] == Identity(files=files, problem=worker.DEPENDS)


TOOLS = {
    "a finder": "class Finder:\n    @staticmethod\n    def find_spec(name, *_):\n"
    "        assert not name.startswith('pyfv')\n\nsys.meta_path.insert(0, Finder)\n",
    "a path hook": "def hook(path):\n    assert not path.endswith('pyfv')\n    raise ImportError\n"
    "\nsys.path_hooks.insert(0, hook)\n",
    "a finder in the cache": "folders = [path for path in sys.path if path.endswith('-packages')]\n"
    "sys.path_importer_cache.update(dict.fromkeys(folders))\n",
    "a low limit": "sys.setrecursionlimit(60)\n",
    "a warning is an error": "import warnings\nwarnings.simplefilter('error')\n",
}


@pytest.mark.parametrize("tool", TOOLS)
def test_a_tool_that_changes_each_import(tmp_path: Path, tool: str) -> None:
    """Some tools change the code of each module during its import. py-fv must stay the same."""
    code = f"import sys\n{TOOLS[tool]}from rates import adjust\n\n{HEAD}adjust(x)\n"
    write(tmp_path, {**FILES, "impl.py": code})
    status, output = run(tmp_path)
    assert "c: PROVED" in output
    assert status == 0
