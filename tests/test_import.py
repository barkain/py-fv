"""The import of a project can depend on its process.

py-fv loads many modules for its own work, and it starts Python with its own settings. A program in
production does not have them. So for a verdict, a second process is exactly the Python of the
caller, and it imports the project before py-fv. Many examples use `urllib.parse`: py-fv loads it,
but `import urllib` does not.

One module of a project can also change what another one means. So there is a third kind of process,
which only imports the module of the code, or only the one of the model.
"""

import errno
import json
import os
import py_compile
import subprocess
import sys
import zipfile
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from projects import git, log_line
from test_process import run, write

from pyfv import base, checker, proving, worker
from pyfv.cli import options_of
from pyfv.config import System, read_cases
from pyfv.reports import proofs_in
from pyfv.snapshot import Tree
from pyfv.worker import Answer, Identity, differences, without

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
    assert found["impl"].untranslatable == f"{worker.DEPENDS} that only imports impl"
    assert found["policy"].untranslatable is None


def test_an_operator_after_another_one(tmp_path: Path) -> None:
    """Only a new Python with both modules shows the difference."""
    both = CODE.replace("if not", "if 'policy' in sys.modules and not")
    write(
        tmp_path, {**FILES, "impl.py": both, "s.tla": "---- MODULE s ----\nCONSTANT F(_)\n====\n"}
    )
    tree = Tree(tmp_path, tmp_path, frozenset(), (str(tmp_path), *sys.path), tmp_path)
    systems = {name: System("s.tla", {"F": f"{name}:f"}) for name in ("policy", "impl")}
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
    assert differences(found, found) == {}
    parts = {"cases": found.cases, "identities": found.identities, "systems": {}, "meanings": {}}
    other = Answer(**{**parts, part: {}}, described={})  # type: ignore[arg-type]
    after = without(found, differences(found, other))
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
    "a folder for bytecode": "sys.pycache_prefix",
    "a file for bytecode": "(not __cached__.startswith(os.path.dirname(__file__)))",
}


@pytest.mark.parametrize("setting", SETTINGS)
@pytest.mark.parametrize("method", ["prove", "test"])
def test_a_setting_of_pyfv_changes_the_import(tmp_path: Path, setting: str, method: str) -> None:
    code = CODE.replace("not hasattr(urllib, 'parse')", f"not {SETTINGS[setting]}")
    cases = f'{FILES["pyproject.toml"]}require = ["{method}"]\n'
    write(tmp_path, {**FILES, "impl.py": code, "pyproject.toml": cases})
    status, output = start("-m", "pyfv.cli", str(tmp_path))
    # Without a difference between the two processes, the solvers find the wrong result.
    seen = "FAILED (0/1" if setting.endswith("for bytecode") else "NOT TRANSLATABLE"
    assert (f"c: {seen}" if method == "prove" else "c: FAILED (generated") in output
    assert status == 1


@pytest.mark.parametrize("method", ["prove", "test"])
def test_a_check_writes_no_file(tmp_path: Path, method: str) -> None:
    """Python could use bytecode of this check after a change of the code."""
    cases = f'{FILES["pyproject.toml"]}require = ["{method}"]\n'
    write(tmp_path, {**FILES, "impl.py": f"{HEAD}x + 1\n", "pyproject.toml": cases})
    before = {*tmp_path.rglob("*")}
    status, output = start("-m", "pyfv.cli", str(tmp_path))
    assert "c: FAILED" in output
    assert status == 1
    assert {*tmp_path.rglob("*")} == before


def test_the_options_of_the_caller(tmp_path: Path) -> None:
    """With `-P`, Python itself uses `rates.py`, so this is the correct file."""
    code = CODE.replace("not hasattr(urllib, 'parse')", f"not {SETTINGS['a safe path']}")
    write(tmp_path, {**FILES, "impl.py": code})
    status, output = start("-P", "-m", "pyfv.cli", str(tmp_path))
    assert "c: PROVED" in output
    assert status == 0


@pytest.mark.parametrize(
    ("command", "options"),
    [
        ("python -m pyfv.cli . -O", ""),
        ("python -um pyfv.cli . -O", "-u"),
        ("python -B -c code -O", "-B"),
        ("python -Bqc code -O", "-Bq"),
        ("python -BWerror -Xdev -uWignore -m pyfv.cli", "-BWerror -Xdev -uWignore"),
        ("python -W error -BX dev -m pyfv.cli", "-W error -BX dev"),
        ("python --check-hash-based-pycs never -S a.py -O", "--check-hash-based-pycs never -S"),
        ("python -E - -O", "-E"),
        ("python -E -- a.py -O", "-E"),
        ("python", ""),
    ],
)
def test_the_options_in_a_command(command: str, options: str) -> None:
    assert options_of(command.split()) == options.split()


@pytest.mark.parametrize("variables", [{}, {"PYTHONINSPECT": "1"}])
def test_an_interactive_python(tmp_path: Path, variables: dict[str, str]) -> None:
    """After an error, such a process would wait for a person."""
    write(tmp_path, FILES)
    options = [] if variables else ["-i"]
    code = f"from pyfv.cli import main; import os; os._exit(main([{str(tmp_path)!r}]))"
    status, output = start(*options, "-c", code, **variables)
    assert "py-fv does not support the option -i of Python" in output
    assert status == 2


SEEN = """
import sys
names = sorted(sys.modules)
def deepest(n=1):
    try:
        return deepest(n + 1)
    except RecursionError:
        return n
depth = deepest()
import json, os, threading
from pathlib import Path
seen = {
    "modules": names,
    "depth": depth,
    "flags": str(sys.flags),
    "buffers": [file.write_through for file in (sys.stdout, sys.stderr)],
    "cache": [sys.pycache_prefix, __cached__, __spec__.cached],
    "variables": dict(os.environ),
    "bytecode": sys.dont_write_bytecode,
    "hooks": [len(sys.meta_path), len(sys.path_hooks)],
    "limit": sys.getrecursionlimit(),
    "options": [sys.warnoptions, sys._xoptions],
    "threads": threading.active_count(),
    "folder": os.getcwd(),
}
"""


@pytest.mark.parametrize(
    "options",
    [
        (),
        ("-X", "dev"),
        ("-I",),
        ("-S",),
        ("-uqO", "-b", "-W", "error"),
        ("-X", "pycache_prefix=cache", "-B"),
    ],
)
def test_the_second_process_is_the_python_of_the_caller(
    tmp_path: Path, options: tuple[str, ...]
) -> None:
    """The start file is different. Everything else that a module sees is the same."""
    project = tmp_path / "app"
    main = f"import sys\nsys.path.insert(0, {str(project)!r})\nimport impl\n"
    seen = tmp_path / "seen"
    code = f"{SEEN}{log_line(seen, 'json.dumps(seen)')}\n{HEAD}x\n"
    write(project, {**FILES, "impl.py": code, "main.py": main})
    # With `-S`, Python does not find py-fv, so the path contains it.
    places = os.pathsep.join(path for path in sys.path if path.endswith(("src", "-packages")))
    own = {"OWN": "1"} | ({"PYTHONPATH": places} if "-S" in options else {})
    assert start(*options, str(project / "main.py"), **own) == (0, "")
    status, output = start(*options, "-m", "pyfv.cli", str(project), **own)
    assert status == 0, output
    alone, *others = map(json.loads, seen.read_text().splitlines())
    # py-fv starts three processes with the code at the same time. Only one has its own settings.
    assert [process == alone for process in others].count(True) == 2
    assert len(others) == 3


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


# --- Each side alone -------------------------------------------------------------------------


# With this code, `rates.py` hides the file that the model uses alone. Only the model is correct.
HIDDEN = {
    "impl.py": f"from rates import adjust\n\n{HEAD}adjust(x)\n",
    "policy.py": f"import os, sys\n{OTHER_FOLDER}from rates import adjust\n\n{HEAD}adjust(x)\n",
}


@pytest.mark.parametrize("method", ["prove", "test"])
def test_the_code_hides_a_file_of_the_model(tmp_path: Path, method: str) -> None:
    cases = f'{FILES["pyproject.toml"]}require = ["{method}"]\n'
    write(tmp_path, {**FILES, **HIDDEN, "pyproject.toml": cases})
    code, output = run(tmp_path)
    file = tmp_path.resolve() / "legacy" / "rates.py"
    if method == "prove":
        assert f"{worker.DEPENDS} that only imports policy; rates is then {file}" in output
    else:
        assert "the model: rates is not the file that py-fv checked" in output
    assert "PROVED" not in output
    assert "c: TESTED" not in output
    assert code != 0


@pytest.mark.parametrize("part", ["f", "rule"])
def test_the_code_changes_a_function_of_the_model(tmp_path: Path, part: str) -> None:
    """All files are the same. Only the goals show the difference."""
    steps = "".join(
        f"def {name}(x: int) -> int:\n    return x + {n}\n\n"
        for name, n in {"f": 1, "rule": 1, "other": 2}.items()
    )
    change = f"import sys, steps\nif 'impl' not in sys.modules:\n    steps.{part} = steps.other\n"
    names = "from steps import f as step, rule as limit\n"
    rule = "def rule(y: int, x: int) -> bool:\n    return y <= limit(x)\n"
    files = {**FILES, "impl.py": f"{HEAD}x + 1\n", "steps.py": steps}
    files["policy.py"] = f"{change}{names}\n{HEAD}step(x)\n\n{rule}"
    files["pyproject.toml"] += 'rules = "policy:rule"\n'
    write(tmp_path, files)
    code, output = run(tmp_path)
    assert f"c: NOT TRANSLATABLE\n  {worker.DEPENDS} that only imports policy" in output
    assert code == 1


def test_the_rules_change_the_model(tmp_path: Path) -> None:
    """Without its rules, the model is another function."""
    rules = f"import importlib, os, sys\nimport policy, rates\n\n{OTHER_FOLDER}"
    rules += "importlib.reload(rates)\nimportlib.reload(policy)\n\n"
    rules += "def rule(y: int, x: int) -> bool:\n    return y > x\n"
    files = {**FILES, "impl.py": f"{HEAD}x + 1\n", "rules.py": rules}
    files["policy.py"] = f"from rates import adjust\n\n{HEAD}adjust(x)\n"
    files["pyproject.toml"] += 'rules = "rules:rule"\n'
    write(tmp_path, files)
    code, output = run(tmp_path)
    file = tmp_path.resolve() / "rates.py"
    assert f"{worker.DEPENDS} that only imports policy; rates is then {file}" in output
    assert code == 1


def test_a_model_hides_a_file_of_the_code(tmp_path: Path) -> None:
    """An operator of a system is a side too."""
    write(tmp_path, {**FILES, "impl.py": HIDDEN["policy.py"], "policy.py": HIDDEN["impl.py"]})
    write(tmp_path, {"s.tla": "---- MODULE s ----\nCONSTANT F(_), G(_)\n====\n"})
    tree = Tree(tmp_path, tmp_path, frozenset(), (str(tmp_path), *sys.path), tmp_path)
    systems = {
        "both": System("s.tla", {"F": "policy:f", "G": "impl:f"}),
        "one": System("s.tla", {"F": "policy:f"}),
    }
    found = worker.run(tree, {}, systems, compare=False).systems
    assert found["one"].untranslatable is None
    assert f"{worker.DEPENDS} that only imports impl" in str(found["both"].untranslatable)


def test_a_case_hides_a_file_of_another_case(tmp_path: Path) -> None:
    cases = CASE.format("a", "a", "a_policy") + FILES["pyproject.toml"]
    files = {**FILES, "a.py": HIDDEN["impl.py"], "impl.py": HIDDEN["policy.py"]}
    write(tmp_path, {**files, "pyproject.toml": cases, "a_policy.py": f"{HEAD}x\n"})
    code, output = run(tmp_path)
    assert "a: PROVED" in output
    assert f"c: NOT TRANSLATABLE\n  {worker.DEPENDS} that only imports impl; rates is" in output
    assert code == 1


def test_two_cases_with_different_texts(tmp_path: Path) -> None:
    """py-fv gives a number to each text. It must not depend on the other cases."""
    files = {"pyproject.toml": ""}
    for name in ("a", "b"):
        files["pyproject.toml"] += CASE.format(name, name, f"{name}_policy")
        kind = f"from typing import Literal\n\ndef f(x: Literal['no', '{name}']) -> bool:\n"
        text = f"{kind}    return x == '{name}'\n"
        files |= {f"{name}.py": text, f"{name}_policy.py": text}
    write(tmp_path, files)
    code, output = run(tmp_path)
    assert output == "a: PROVED (1/1 goals)\nb: PROVED (1/1 goals)\n"
    assert code == 0


def test_a_module_in_a_zip_file(tmp_path: Path) -> None:
    """py-fv cannot read this module. The other case keeps its result."""
    cases = CASE.format("a", "a", "policy") + FILES["pyproject.toml"]
    code = OTHER_FOLDER.replace("legacy", "code.zip")
    code = f"import os, sys\n{code}from zipped import adjust\n\n{HEAD}adjust(x)\n"
    write(tmp_path, {**FILES, "pyproject.toml": cases, "a.py": f"{HEAD}x\n", "impl.py": code})
    with zipfile.ZipFile(tmp_path / "code.zip", "w") as archive:
        archive.writestr("zipped.py", RATES)
    status, output = start("-B", "-m", "pyfv.cli", str(tmp_path))
    assert "a: PROVED" in output
    assert "c: NOT TRANSLATABLE" in output
    assert status == 1


def test_a_model_that_needs_the_code(tmp_path: Path) -> None:
    code = f"import os, sys\n{OTHER_FOLDER}{HEAD}x + 1\n"
    files = {**FILES, "impl.py": code, "policy.py": HIDDEN["impl.py"]}
    del files["rates.py"]
    write(tmp_path, files)
    status, output = run(tmp_path)
    assert "that only imports policy; Cannot import policy: ModuleNotFoundError" in output
    assert status == 1


# --- The copy for the old model --------------------------------------------------------------


@pytest.mark.parametrize("shared", ['code = "impl:g"', None])
def test_a_link_to_the_old_registration(tmp_path: Path, shared: str | None) -> None:
    """The base version had a link. Now its target registers another function, or it is away."""
    code = f"{HEAD}x{{}}\n\n\n{HEAD.replace('def f', 'def g')}x\n"
    write(tmp_path, {"shared.toml": FILES["pyproject.toml"], "impl.py": code.format("")})
    write(tmp_path, {"policy.py": FILES["policy.py"]})
    (tmp_path / "pyproject.toml").symlink_to("shared.toml")
    for command in (("init", "-q", "-b", "main"), ("add", "."), ("commit", "-qm", "base")):
        git(tmp_path, *command)
    (tmp_path / "pyproject.toml").unlink()
    (tmp_path / "shared.toml").unlink()
    write(tmp_path, {"impl.py": code.format(" + 1"), "policy.py": f"{HEAD}x + 1\n"})
    write(tmp_path, {"pyproject.toml": FILES["pyproject.toml"]})
    if shared:
        text = FILES["pyproject.toml"].replace('code = "impl:f"', shared)
        write(tmp_path, {"shared.toml": text})
    git(tmp_path, "add", ".")
    status, output = run(tmp_path, "--base", "main")
    assert "c: PROVED" in output
    assert "The new code does not agree with the old specification" in output
    assert status == 3


OLD = "The old specification does not fit into the folders of the new code."


WAYS = [
    ("v1", "does not agree with the"),
    ("a/v1", OLD),
    ("/v1", "The base version does not run here: pyproject.toml is not in this git repository"),
]


@pytest.mark.parametrize(("folder", "message"), WAYS)
def test_a_link_to_another_folder(tmp_path: Path, folder: str, message: str) -> None:
    """The project is a link. Both models are in the same file, and `shared` is next to `v2`."""
    start = tmp_path if folder.startswith("/") else Path()  # a complete path leaves each copy
    folder = folder.removeprefix("/")
    model = f"from policy_types import n\n\n{HEAD}n(x)\n\n"
    model += "def g(x: int) -> int:\n    return n(x) + 1\n"
    shared = "def n(x: int) -> int:\n    return x\n"
    link = "import os, sys\nsys.path.append(os.path.join(os.path.dirname(__file__), '{}shared'))\n"
    for name, end, function in ((folder, "", "f"), ("v2", " + 1", "g")):
        path = link.format("../" * (name.count("/") + 1))
        text = FILES["pyproject.toml"].replace("policy:f", f"policy:{function}")
        files = {"pyproject.toml": text, "policy.py": path + model, "impl.py": f"{HEAD}x{end}\n"}
        write(tmp_path / name, files)
    write(tmp_path, {"shared/policy_types.py": shared})
    (tmp_path / "current").symlink_to(start / folder)
    for command in (("init", "-q", "-b", "main"), ("add", "."), ("commit", "-qm", "base")):
        git(tmp_path, *command)
    (tmp_path / "current").unlink()
    (tmp_path / "current").symlink_to(start / "v2")
    status, output = run(tmp_path, "current", "--base", "main")
    assert "c: PROVED" in output
    assert message in output
    assert status == 3


def test_an_old_file_is_a_folder_now(tmp_path: Path) -> None:
    write(tmp_path, {**FILES, "impl.py": f"{HEAD}x\n", "policy": FILES["policy.py"]})
    (tmp_path / "policy.py").unlink()
    (tmp_path / "policy.py").symlink_to("policy")
    for command in (("init", "-q", "-b", "main"), ("add", "."), ("commit", "-qm", "base")):
        git(tmp_path, *command)
    for name in ("policy", "policy.py"):
        (tmp_path / name).unlink()
    write(tmp_path, {"impl.py": f"{HEAD}x + 1\n", "policy/rate.py": f"{HEAD}x + 1\n"})
    (tmp_path / "policy.py").symlink_to("policy/rate.py")
    status, output = run(tmp_path, "--base", "main")
    assert f"c: MODEL CHANGED\n  policy\n  policy/rate.py\n  {OLD}" in output
    assert status == 3


def test_the_copy_has_another_registration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The second proof is only about the case that the base version registers."""
    write(tmp_path, {**FILES, "impl.py": f"{HEAD}x\n"})
    for command in (("init", "-q", "-b", "main"), ("add", "."), ("commit", "-qm", "base")):
        git(tmp_path, *command)
    write(tmp_path, {"policy.py": f"{HEAD}x + 0\n"})

    def change(root: Path, *rest: Any) -> None:
        fill(root, *rest)
        write(root, {"pyproject.toml": CASE.format("c", "impl", "rates")})

    fill = base.fill
    monkeypatch.setattr(base, "fill", change)
    folder = tmp_path.resolve()
    tree = base.in_repository(Tree(folder, folder, frozenset(), (str(folder), *sys.path), folder))
    translate = partial(worker.run, tree, {}, {}, compare=True)
    _, compared = base.translate_and_compare(tree, "main", base.registered(tree), translate)
    assert isinstance(compared, tuple)
    [found] = compared[1]
    assert found.old_model
    assert found.old_model.message == "The new code does not run with the old registration."


def test_the_tests_come_last(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A generated call can change a file of another case, of a system or of the old model."""
    first = CASE.format("a", "impl", "policy") + 'require = ["test"]\n'
    system = '[tool.pyfv.systems.s]\nspec = "s.tla"\noperators = {F = "policy:f"}\n'
    cases = first + CASE.format("c", "impl", "policy") + system
    write(tmp_path, {**FILES, "pyproject.toml": cases, "impl.py": f"{HEAD}x\n", "s.tla": ""})
    order = []

    def note(name: str) -> None:
        def stop(*_: Any, **__: Any) -> None:
            order.append(name)
            raise OSError(name)

        monkeypatch.setattr(checker, name, stop)

    def decide(translation: Any) -> Any:
        order.append("decide")
        return proving.decide(translation)

    note("run_tests")
    note("check_system")
    monkeypatch.setattr(checker, "decide", decide)
    assert checker.main([str(tmp_path), "--tla"], [str(tmp_path), *sys.path], []) == 2
    assert order == ["decide", "check_system", "run_tests"]
    assert capsys.readouterr().out.startswith("c: PROVED")


PROBLEMS = [
    ("pyfv.base.link_other_files", "base_unavailable"),
    ("shutil.copy2", "base_unavailable"),  # the copy for the old model
    ("pyfv.checker.select", "tool_error"),  # an error that py-fv does not expect
    ("pyfv.checker.decide", "base_unavailable"),  # after the translation
]


@pytest.mark.parametrize(("function", "code"), PROBLEMS)
def test_a_full_disk(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    function: str,
    code: str,
) -> None:
    """This problem is not a verdict, and the report is still complete."""
    write(tmp_path, {**FILES, "impl.py": f"{HEAD}x\n"})
    for command in (("init", "-q", "-b", "main"), ("add", "."), ("commit", "-qm", "base")):
        git(tmp_path, *command)
    write(tmp_path, {"policy.py": f"{HEAD}x + 0\n"})

    def stop(*_: Any, **__: Any) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(function, stop)
    options = [str(tmp_path), "--base", "main", "--format", "json"]
    path = [str(tmp_path), *sys.path]
    assert checker.main(options, path, []) == 2
    report = json.loads(capsys.readouterr().out)
    [issue] = report["issues"]
    if function != "pyfv.checker.select":  # then the report has no subjects
        assert proofs_in(report)
    assert issue["code"] == code
    assert "No space left on device" in issue["message"]


@pytest.mark.parametrize("target", ["config", "pipe", "pyproject.toml"])
def test_the_registration_is_no_file(tmp_path: Path, target: str) -> None:
    """The link leads to a folder, to a pipe without an end, or to itself."""
    write(tmp_path, {"config/pyproject.toml": FILES["pyproject.toml"]})
    os.mkfifo(tmp_path / "pipe")
    (tmp_path / "pyproject.toml").symlink_to(target)
    status, output = run(tmp_path, "--format", "json")
    assert '"code": "invalid_registration"' in output
    assert (target == "pyproject.toml") != ("pyproject.toml is not a file" in output)
    assert status == 2


def test_a_test_changes_the_registration(tmp_path: Path) -> None:
    """The comparison uses the registration that planned the run."""
    plan = '["prove", "test"]\ntesting = {samples = 5}\n'
    toml = f"{FILES['pyproject.toml']}require = {plan}"
    code = f"from shutil import copyfile\n\n{HEAD}x\n"
    write(tmp_path, {**FILES, "impl.py": code, "pyproject.toml": toml, "template": toml})
    for command in (("init", "-q", "-b", "main"), ("add", "."), ("commit", "-qm", "base")):
        git(tmp_path, *command)
    target = str(tmp_path / "pyproject.toml")
    call = f"copyfile({str(tmp_path / 'template')!r}, {target!r})"
    write(tmp_path, {"impl.py": code.replace("    return", f"    {call}\n    return")})
    write(tmp_path, {"pyproject.toml": toml.replace('"prove", ', "")})
    status, output = run(tmp_path, "--base", "main")
    assert (tmp_path / "pyproject.toml").read_text() == toml
    assert "This version does not require a proof any more" in output
    assert status == 3


FROM_FOLDER = "import os, sys\nsys.path.append(os.environ['RATES'])\nfrom rates import adjust\n\n"


@pytest.mark.parametrize("project", ["active/..", "alias/..", None])
def test_two_dots_after_a_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, project: str | None
) -> None:
    """`active/..` is the folder with the target of the link, so each version has its own one."""
    is_project = project is not None
    needs = 'require = ["prove", "test"]\ntesting = {samples = 5}\n'
    for name, number in (("v1", 1), ("v2", 2)):
        files = {**FILES, "bin/launch.py": "", "impl.py": f"{HEAD}{number}\n"}
        files["policy.py"] = f"{FROM_FOLDER}{HEAD}adjust(x)\n"
        files["pyproject.toml"] += needs if is_project and number == 1 else ""
        files["rates.py"] = f"def adjust(x: int) -> int:\n    return {number}\n"
        write(tmp_path / name, files)
    shared = tmp_path / "v1"
    if is_project:  # only the registration is different
        for name in ("impl.py", "rates.py"):
            (tmp_path / "v2" / name).write_text((tmp_path / "v1" / name).read_text())
    else:  # only the search path uses the link
        shared = tmp_path / "shared"
        write(shared, {k: v for k, v in files.items() if k not in ("rates.py", "bin/launch.py")})
    (tmp_path / "active").symlink_to("v1/bin")
    for command in (("init", "-q", "-b", "main"), ("add", "."), ("commit", "-qm", "base")):
        git(tmp_path, *command)
    (tmp_path / "active").unlink()
    (tmp_path / "active").symlink_to("v2/bin")
    (tmp_path / "alias").symlink_to("active")  # this link is not in git
    monkeypatch.setenv("RATES", f"{tmp_path}/active/..")
    status, output = run(tmp_path, project or "shared", "--base", "main")
    assert "c: PROVED" in output
    assert "c: MODEL CHANGED" in output
    lost = "This version does not require generated tests any more"
    assert (lost if is_project else "v1/rates.py") in output
    assert status == 3


def test_an_unrelated_link(tmp_path: Path) -> None:
    """One link was in the base version, and is a folder now. The other one leads to itself."""
    write(tmp_path / "project", {**FILES, "impl.py": f"{HEAD}x\n"})
    (tmp_path / "alias").symlink_to("project")
    (tmp_path / "loop").symlink_to("loop")
    for command in (("init", "-q", "-b", "main"), ("add", "."), ("commit", "-qm", "base")):
        git(tmp_path, *command)
    (tmp_path / "alias").unlink()
    changed = dict.fromkeys(("project/impl.py", "project/policy.py"), f"{HEAD}x + 1\n")
    write(tmp_path, {"alias/readme.txt": "text", **changed})
    git(tmp_path, "add", ".")
    status, output = run(tmp_path / "project", "--base", "main")
    assert "c: PROVED" in output
    assert "The new code does not agree with the old specification" in output
    assert status == 3
