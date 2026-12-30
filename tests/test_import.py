"""The import of a project can depend on its process.

py-fv loads many modules for its own work, and it starts Python with its own settings. A program in
production does not have them. So for a verdict, a second process is exactly the Python of the
caller, and it imports the project before py-fv. Many examples use `urllib.parse`: py-fv loads it,
but `import urllib` does not.
"""

import json
import os
import py_compile
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from projects import git
from test_process import run, write

from pyfv import worker
from pyfv.cli import FLAGS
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
    assert "In a new Python without py-fv: Cannot import impl: AttributeError" in output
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


# --- The settings of Python ------------------------------------------------------------------


NOT_SET = ("GIT_LFS_SKIP_SMUDGE", "PYTHONSAFEPATH", "PYTHONDONTWRITEBYTECODE")


def start(*arguments: str, **variables: str) -> tuple[int, str]:
    """Start Python as a person does."""
    usual = {name: value for name, value in os.environ.items() if name not in NOT_SET}
    command = [sys.executable, *arguments]
    result = subprocess.run(
        command, env={**usual, **variables}, capture_output=True, text=True, check=False
    )
    return result.returncode, result.stdout + result.stderr


SETTINGS = {
    "a variable for git": "os.getenv('GIT_LFS_SKIP_SMUDGE')",
    "a safe path": "sys.flags.safe_path",
    "no bytecode": "sys.dont_write_bytecode",
}


@pytest.mark.parametrize("setting", SETTINGS)
@pytest.mark.parametrize("method", ["prove", "test"])
def test_a_setting_of_pyfv_changes_the_import(tmp_path: Path, setting: str, method: str) -> None:
    code = CODE.replace("not hasattr(urllib, 'parse')", f"not {SETTINGS[setting]}")
    cases = f'{FILES["pyproject.toml"]}require = ["{method}"]\n'
    write(tmp_path, {**FILES, "impl.py": code, "pyproject.toml": cases})
    status, output = start("-m", "pyfv.cli", str(tmp_path))
    assert ("c: NOT TRANSLATABLE" if method == "prove" else "c: FAILED (generated") in output
    assert status == 1


def test_the_options_of_the_caller(tmp_path: Path) -> None:
    """With `-P`, Python itself uses `rates.py`, so this is the correct file."""
    code = CODE.replace("not hasattr(urllib, 'parse')", f"not {SETTINGS['a safe path']}")
    write(tmp_path, {**FILES, "impl.py": code})
    status, output = start("-P", "-m", "pyfv.cli", str(tmp_path))
    assert "c: PROVED" in output
    assert status == 0


SEEN = f"""
import sys
FLAGS = {[*FLAGS]}
"""
SEEN += """
names = sorted(sys.modules)
import json, os, threading
from pathlib import Path
flags = {name: getattr(sys.flags, name) for name in FLAGS}
seen = {
    "modules": names,
    "flags": flags,
    "variables": dict(os.environ),
    "bytecode": sys.dont_write_bytecode,
    "hooks": [len(sys.meta_path), len(sys.path_hooks)],
    "limit": sys.getrecursionlimit(),
    "options": [sys.warnoptions, sys._xoptions],
    "threads": threading.active_count(),
    "folder": os.getcwd(),
}
with (Path(__file__).parent / "seen").open("a") as file:
    file.write(json.dumps(seen) + "\\n")
"""


@pytest.mark.parametrize("options", [(), ("-X", "dev"), ("-I",), ("-O", "-b", "-W", "error")])
def test_the_second_process_is_the_python_of_the_caller(
    tmp_path: Path, options: tuple[str, ...]
) -> None:
    """The start file is different. Everything else that a module sees is the same."""
    main = f"import sys\nsys.path.insert(0, {str(tmp_path)!r})\nimport impl\n"
    write(tmp_path, {**FILES, "impl.py": f"{SEEN}\n{HEAD}x\n", "main.py": main})
    assert start(*options, str(tmp_path / "main.py"), OWN="1") == (0, "")
    assert start(*options, "-m", "pyfv.cli", str(tmp_path), OWN="1")[0] == 0
    alone, first, second = map(json.loads, (tmp_path / "seen").read_text().splitlines())
    assert second == alone
    assert first != alone


def test_old_bytecode(tmp_path: Path) -> None:
    """Python does not notice a change with the same size and the same time."""
    files = {**FILES, "impl.py": f"from rates.table import adjust\n\n{HEAD}adjust(x)\n"}
    del files["rates.py"]
    for name, end in (("a", ""), ("b", " + 1")):
        files[f"rates/{name}/table.py"] = f"{RATES}{end}\n"
    package = "__path__.append(__path__[0] + '/{}')\n"
    write(tmp_path, {**files, "rates/__init__.py": package.format("a")})
    file = tmp_path / "rates" / "__init__.py"
    py_compile.compile(str(file))
    status = file.stat()
    file.write_text(package.format("b"))
    os.utime(file, ns=(status.st_atime_ns, status.st_mtime_ns))
    code, output = run(tmp_path)
    assert "c: FAILED" in output
    assert code == 1


@pytest.mark.parametrize("line", ["import pyfv", "from pyfv import prove", "import pyfv.worker"])
def test_a_project_that_imports_pyfv(tmp_path: Path, line: str) -> None:
    write(tmp_path, {**FILES, "impl.py": f"{line}\n\n{HEAD}x\n"})
    code, output = run(tmp_path)
    assert "c: PROVED" in output
    assert code == 0


def test_a_project_that_changes_pyfv(tmp_path: Path) -> None:
    """For example, a tool can change the code of each module that the project imports."""
    change = "import pyfv.worker\n    pyfv.worker.finish = None"
    line = f"import sys\nif 'pyfv' not in sys.modules:\n    {change}"
    write(tmp_path, {**FILES, "impl.py": f"{line}\n\n{HEAD}x\n"})
    code, output = run(tmp_path)
    assert "c: PROVED" in output
    assert code == 0


def old_model(folder: Path, old: dict[str, str], new: dict[str, str]) -> dict[str, Any]:
    """Return what the report says about the new code with the old model."""
    write(folder, {**FILES, **old})
    for command in (("init", "-q", "-b", "main"), ("add", "."), ("commit", "-qm", "base")):
        git(folder, *command)
    write(folder, {"policy.py": f"{HEAD}x\n", **new})
    status, output = run(folder, "--base", "main", "--format", "json")
    assert status == 3, output
    [item] = json.loads(output)["comparison"]["items"]
    found: dict[str, Any] = item["old_model"]
    return found


def test_the_proof_with_the_old_model(tmp_path: Path) -> None:
    """A person reads this proof. The old model needs an `import` of the old code."""
    old = {"impl.py": f"import urllib.parse\n\n{HEAD}x\n", "policy.py": CODE}
    found = old_model(tmp_path, old, {"impl.py": f"{HEAD}x\n"})
    assert found["agrees"] is None
    assert worker.DEPENDS in found["prove"]["reason"]


HOOK = """
import sys
from importlib.util import spec_from_file_location

class Editable:
    def find_spec(name, path=None, target=None):
        if name == "rates":
            return spec_from_file_location(name, FILE)

sys.meta_path.insert(0, Editable)
"""


def test_an_import_hook_and_the_old_model(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The hook knows only the new file. Both processes must use the old one."""
    project, file = tmp_path / "project", "lib/rates.py"
    hook = HOOK.replace("FILE", repr(str(project / file)))
    write(tmp_path / "site", {"sitecustomize.py": hook})
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "site"))
    model = f"from rates import adjust\n\n{HEAD}adjust(x)\n"
    old = {"impl.py": f"{HEAD}x\n", "policy.py": model, file: f"{RATES}\n"}
    found = old_model(project, old, {file: f"{RATES} + 1\n"})
    assert found["agrees"] is True, found
