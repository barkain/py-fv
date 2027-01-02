"""The code of a project can change its process. This must never change the verdict.

An independent attack on this project found these cases.
"""

import ast
import os
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from conftest import MakeModule
from projects import log_line
from test_versions import CASE, Files, Repository, charge

import pyfv
from pyfv import Status, prove
from pyfv.isolation import one_proof, state
from pyfv.proving import goals_for

RIGHT = "def code(a: int, b: int) -> int:\n    return a if a <= b else b\n"
WRONG = "def code(a: int, b: int) -> int:\n    return a if a < b else b + 1\n"
MODEL = "\ndef model(a: int, b: int) -> int:\n    return min(a, b)\n"


def run(folder: Path, *arguments: str) -> tuple[int, str]:
    command = [sys.executable, "-B", "-m", "pyfv.cli", *arguments]
    result = subprocess.run(command, cwd=folder, capture_output=True, text=True, check=False)
    output = result.stdout + result.stderr
    assert "Traceback" not in output, output
    return result.returncode, output


def write(folder: Path, files: Files) -> None:
    for name, text in files.items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(text)


# --- Threads ---------------------------------------------------------------------------------


def test_threads_do_not_mix_their_proofs(make_module: MakeModule) -> None:
    """With one shared z3 state, a wrong program was proved."""
    programs = [make_module(text + MODEL) for text in (RIGHT, WRONG) * 60]
    with ThreadPoolExecutor(8) as threads:
        reports = list(threads.map(lambda p: prove(p.code, p.model), programs))
    expected = [Status.PROVED, Status.REFUTED] * 60
    assert [report.checks[0].status for report in reports] == expected


def test_each_proof_has_its_own_state(make_module: MakeModule) -> None:
    program = make_module(RIGHT + MODEL)
    states = []
    for _ in range(2):
        with one_proof():
            goals = goals_for(program.code, program.model, None)
            assert {goal.formula.ctx for goal in goals} == {state()}
            states.append(state())
    assert states[0] is not states[1]
    with pytest.raises(RuntimeError, match="only a proof can make z3 terms"):
        state()


RACE = """
import queue, threading, time
from pyfv.isolation import new_state
import z3

terms, state, end = queue.SimpleQueue(), new_state(), time.monotonic() + 1.5

def free() -> None:
    while (term := terms.get()) is not None:
        del term

thread = threading.Thread(target=free)
thread.start()
x = z3.Int("x", state)
while time.monotonic() < end:
    terms.put([x + n > n for n in range(9)])
    z3.simplify(z3.Sum([x * n for n in range(20)]))
terms.put(None)
thread.join()
"""


def test_another_thread_can_free_terms() -> None:
    """The garbage collector of Python runs in any thread. This stopped the process."""
    result = subprocess.run([sys.executable, "-c", RACE], timeout=30, check=False)
    assert result.returncode == 0


# --- The state of the process ----------------------------------------------------------------

LEAKS = {
    "a variable": """
import os, sys
from pathlib import Path
os.environ.setdefault("RULES", "{}")
sys.path.insert(0, str(Path(__file__).parent / os.environ["RULES"]))
""",
    "the current folder": """
import os, sys
os.chdir("{}")
sys.path.insert(0, os.getcwd())
""",
}


@pytest.mark.parametrize("text", LEAKS.values(), ids=LEAKS)
def test_the_new_version_does_not_change_the_old_one(tmp_path: Path, text: str) -> None:
    repository = Repository(tmp_path / "repository")
    files = {"old/fee.py": charge(1), "new/fee.py": charge(2), "impl.py": charge(1)}
    head = "import start\n"
    registration = CASE.format("model").replace("impl:", "entry:")
    entry, model = (f"{head}from {name} import charge\n" for name in ("impl", "fee"))
    files |= {"pyproject.toml": registration, "entry.py": entry, "model.py": model}
    files["start.py"] = text.format("old")
    repository.commit(files)
    code, output = repository.check()
    assert (code, "MODEL UNCHANGED" in output) == (0, True), output
    repository.add({"start.py": text.format("new"), "impl.py": charge(2)})
    code, output = repository.check()
    assert "c: PROVED" in output, output
    assert "c: MODEL CHANGED\n  new/fee.py\n  old/fee.py" in output
    assert code == 3


def test_two_projects_in_one_process(tmp_path: Path) -> None:
    """Both projects use the same names, without `__init__.py`."""
    for name, wrong in (("eu", 1), ("us", 2)):
        registration = CASE.format("models.fee").replace("impl:", "shop.fee:")
        files = {"pyproject.toml": registration, "models/fee.py": charge(1)}
        write(tmp_path / name, {**files, "shop/fee.py": charge(wrong)})
    script = "from pyfv.cli import main\nprint([main([name]) for name in ('eu', 'us', 'eu')])"
    command = [sys.executable, "-B", "-c", script]
    result = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True, check=True)
    assert result.stdout.splitlines()[-1] == "[0, 1, 0]", result.stdout


@pytest.mark.parametrize("options", [[], ["--base", "HEAD"]], ids=["alone", "with base"])
def test_the_checker_never_imports_the_project(tmp_path: Path, options: list[str]) -> None:
    """The process that prints the verdict has no module of any version of the project."""
    repository = Repository(tmp_path / "repository")
    files = {"pyproject.toml": CASE.format("policy"), "policy.py": charge(1)}
    log = tmp_path / "log"
    note = log_line(log, "os.getpid()")
    repository.commit({**files, "impl.py": note + charge(1)})
    repository.add({"policy.py": charge(1).replace("+ 1", "+ 1 + 0")})
    script = f"""
import os, sys
from pyfv.cli import main
before = set(sys.modules)
code = main({[str(repository.root), *options]!r})
places = [str(getattr(sys.modules[name], "__file__", "")) for name in set(sys.modules) - before]
print([code, os.getpid(), [place for place in places if {str(tmp_path)!r} in place]])
"""
    command = [sys.executable, "-B", "-c", script]
    result = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True, check=True)
    code, process, imported = ast.literal_eval(result.stdout.splitlines()[-1])
    assert (code, imported) == (3 if options else 0, []), result.stdout
    used = log.read_text().split()
    assert str(process) not in used
    count = 6 if options else 3  # also three processes with the old model
    assert len(used) == len(set(used)) == count


def test_an_installed_module_in_the_place_of_the_model(tmp_path: Path) -> None:
    """A folder without `__init__.py` loses against a package at a later place."""
    registration = CASE.format("models.fee")
    write(tmp_path / "app", {"pyproject.toml": registration, "models/fee.py": charge(1)})
    path = "import sys\nsys.path.append('../other')\n"
    write(tmp_path / "app", {"impl.py": path + charge(2)})
    write(tmp_path / "other", {"models/__init__.py": "", "models/fee.py": charge(2)})
    code, output = run(tmp_path / "app")
    assert "Python imports models.fee from " in output
    assert code == 2


STOPS = {
    "at the import": "import os\nos._exit(0)\n",
    "in another process": "import os\nif os.fork():\n    os._exit(0)\n",
    "in an exit handler": "import atexit, os\natexit.register(os._exit, 0)\n",
}


@pytest.mark.parametrize("base", [False, True], ids=["alone", "with base"])
@pytest.mark.parametrize("way", STOPS)
def test_the_exit_code_of_the_project_is_not_the_verdict(
    tmp_path: Path, way: str, base: bool
) -> None:
    repository = Repository(tmp_path / "repository")
    files = {"pyproject.toml": CASE.format("policy"), "policy.py": charge(1)}
    repository.commit({**files, "impl.py": STOPS[way] + charge(2)})
    code, output = run(repository.root, *(["--base", "HEAD"] if base else []))
    if way == "in an exit handler":
        assert "c: FAILED" in output
        assert code == 1
    else:
        assert output == "the program stops its process with the exit code 0\n"
        assert code == 2


def test_a_program_that_continues_does_not_stop_the_check(tmp_path: Path) -> None:
    """It keeps the output open, for example as a helper of a library."""
    repository = Repository(tmp_path / "repository")
    start = "import subprocess\nsubprocess.Popen(['sleep', '60'])\n"
    files = {"pyproject.toml": CASE.format("policy"), "policy.py": start + charge(1)}
    repository.commit({**files, "impl.py": charge(1)})
    command = [sys.executable, "-B", "-m", "pyfv.cli", ".", "--base", "HEAD"]
    with (tmp_path / "output").open("w") as output:
        result = subprocess.run(
            command, cwd=repository.root, stdout=output, stderr=output, timeout=30
        )
    assert result.returncode == 2
    text = "the import of the project starts another program: subprocess.Popen sleep. "
    assert text in (tmp_path / "output").read_text()


def test_a_thread_that_continues_does_not_stop_the_check(tmp_path: Path) -> None:
    thread = "import threading, time\nthreading.Thread(target=time.sleep, args=[60]).start()\n"
    files = {"pyproject.toml": CASE.format("policy"), "policy.py": thread + charge(1)}
    write(tmp_path, {**files, "impl.py": charge(1)})
    command = [sys.executable, "-B", "-m", "pyfv.cli", "."]
    assert subprocess.run(command, cwd=tmp_path, timeout=30).returncode == 0


@pytest.mark.skipif(os.name != "posix", reason="uses signals")
@pytest.mark.parametrize("condition", ["True", "'pyfv' not in sys.modules"])
def test_a_signal_stops_the_complete_check(tmp_path: Path, condition: str) -> None:
    """For example, `timeout 60 pyfv .` must not leave a process that continues to work."""
    wait = "open('started', 'w').write(str(os.getpid())), time.sleep(60)"
    wait = f"import os, sys, time\nif {condition}: {wait}\n"
    files = {"pyproject.toml": CASE.format("policy"), "policy.py": charge(1)}
    write(tmp_path, {**files, "impl.py": wait + charge(1)})
    command = [sys.executable, "-B", "-m", "pyfv.cli", "."]
    with subprocess.Popen(command, cwd=tmp_path) as check:
        started = tmp_path / "started"
        while not (started.exists() and started.read_text()):
            time.sleep(0.05)
        check.terminate()
        assert check.wait(timeout=10) == 128 + signal.SIGTERM
    with pytest.raises(ProcessLookupError):
        os.kill(int(started.read_text()), 0)


# Python reads this number, but it does not write it as a text. So z3 stops with a ValueError.
LARGE = f"0x1{'0' * 4000}"
HOOK = """
import builtins
python_import = builtins.__import__
builtins.__import__ = lambda *args, **kinds: python_import(*args, **kinds)
"""


@pytest.mark.parametrize("base", [False, True], ids=["alone", "with base"])
@pytest.mark.parametrize("hook", ["", HOOK], ids=["", "with a hook"])
def test_an_error_in_one_case_keeps_the_other_verdicts(
    tmp_path: Path, hook: str, base: bool
) -> None:
    """The guard stops the hook in each case."""
    repository = Repository(tmp_path / "repository")
    good = CASE.format("policy")
    bad = (
        good.replace("cases.c", "cases.bad")
        .replace("impl:", "bad:")
        .replace("policy:charge", "worse:model")
    )
    head = "from typing import Annotated\nfrom annotated_types import Le\n"
    number = 1 if hook else LARGE  # the hook is the only error of its case
    text = f"def {{}}(n: Annotated[int, Le(9)]) -> int:\n    return n + {number}\n"
    files = {"pyproject.toml": good + bad}
    files |= {
        "impl.py": hook + charge(1),
        "policy.py": charge(1),
        "bad.py": head + text.format("charge"),
        "worse.py": head + text.format("model"),
    }
    repository.commit(files)
    command = [sys.executable, "-B", "-m", "pyfv.cli", ".", *(["--base", "HEAD"] if base else [])]
    result = subprocess.run(command, cwd=repository.root, capture_output=True, text=True)
    if hook:
        assert result.stdout.count("the proof would run <lambda> from") == 2, result
    else:
        assert "c: PROVED" in result.stdout, result
        assert "py-fv stops with an unexpected ValueError" in result.stdout, result
    assert "bad: NOT TRANSLATABLE" in result.stdout, result
    assert result.returncode == (2 if base else 1), result
    assert not base or "Cannot compare with HEAD: " in result.stderr, result


@pytest.mark.parametrize("error", ["in the worker", "in the checker"])
def test_an_error_in_one_system_keeps_the_other_verdicts(tmp_path: Path, error: str) -> None:
    case = CASE.format("policy")
    systems = "".join(
        f'[tool.pyfv.systems.{name}]\nspec = "{name}/{name}.tla"\n'
        f'operators = {{ F = "{name}:charge" }}\n'
        for name in ("bad", "good")
    )
    bad = f"def charge(n: int) -> int:\n    return n + {LARGE}\n"
    files = {"pyproject.toml": case + systems, "impl.py": charge(1), "policy.py": charge(1)}
    write(tmp_path, {**files, "bad.py": bad, "good.py": charge(1)})
    for name in ("bad", "good"):
        rows = f"---- MODULE {name} ----\nEXTENDS Integers, {name}Python\nVARIABLE x\n"
        rows += "Init == x = 0\nNext == x' = x\nOk == F(x) = 1\n====\n"
        settings = "INIT Init\nNEXT Next\nINVARIANT Ok\n"
        write(tmp_path, {f"{name}/{name}.tla": rows, f"{name}/{name}.cfg": settings})
    if error == "in the checker":
        (tmp_path / "bad/bad.cfg").unlink()
        (tmp_path / "bad/bad.cfg").mkdir()
    command = [sys.executable, "-B", "-m", "pyfv.cli", ".", "--tla"]
    result = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True)
    if error == "in the checker":
        assert result.returncode == 2, result
        assert "Cannot check bad: " in result.stderr
    else:
        assert result.returncode == 1, result
        assert "\nbad: NOT TRANSLATABLE\n  py-fv stops" in result.stdout
    assert result.stdout.startswith("c: PROVED (1/1 goals)\n")
    assert "\ngood: CHECKED (all 1 states)" in result.stdout


# --- The registration ------------------------------------------------------------------------


REGISTERED = {"pyproject.toml": CASE.format("policy")}
NAMES = "annotated_types argparse ast cvc5 dataclasses json pickle re subprocess tempfile tomllib"
NAMES += " typing z3"


def test_libraries_in_the_search_path(tmp_path: Path) -> None:
    """Some build systems use PYTHONPATH for each library, and install nothing."""
    names = ["z3", "cvc5", "annotated_types"]
    code = f"import {', '.join(names)}\nprint([m.__path__[0] for m in ({', '.join(names)})])"
    found = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    for name, place in zip(names, ast.literal_eval(found.stdout), strict=True):
        (tmp_path / name).mkdir()
        (tmp_path / name / name).symlink_to(place)
    folders = [str(Path(pyfv.__path__[0]).parent), *(str(tmp_path / name) for name in names)]
    write(tmp_path / "app", {**REGISTERED, "impl.py": charge(1), "policy.py": charge(1)})
    # Without the `site` module, Python has no installed packages.
    hide = 'cli.START = \'import sys\\nsys.path[:] = [p for p in sys.path if "-packages" '
    hide += "not in p]' + cli.START"
    start = f"import sys; sys.path[:0] = {folders!r}; from pyfv import cli; {hide}; cli.main()"
    command = [sys.executable, "-S", "-B", "-c", start, "."]
    result = subprocess.run(command, cwd=tmp_path / "app", capture_output=True, text=True)
    assert (result.returncode, result.stdout) == (0, "c: PROVED (1/1 goals)\n"), result


def test_an_error_of_the_checker_is_not_a_verdict(tmp_path: Path) -> None:
    """The exit code 1 means that a goal is not proved."""
    code = "from pyfv import cli\nprint(cli.program('checker'))"
    program = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    result = subprocess.run([sys.executable, "-c", program.stdout], cwd=tmp_path)
    assert result.returncode == 2


@pytest.mark.parametrize("place", ["PYTHONPATH", "current folder"])
def test_files_with_the_names_of_libraries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, place: str
) -> None:
    """The checker must load the real libraries, and not a file of the project."""
    write(
        tmp_path,
        {"pyproject.toml": CASE.format("policy"), "impl.py": charge(1), "policy.py": charge(0)},
    )
    fake = "print('A FILE OF THE PROJECT RAN')\nraise SystemExit(0)\n"
    write(tmp_path / "other", {f"{name}.py": fake for name in NAMES.split()})
    if place == "PYTHONPATH":
        monkeypatch.setenv("PYTHONPATH", str(tmp_path / "other"))
    command = [sys.executable, "-B", "-m", "pyfv.cli", str(tmp_path)]
    folder = tmp_path / "other" if place == "current folder" else tmp_path
    result = subprocess.run(command, cwd=folder, capture_output=True, text=True, check=False)
    assert result.returncode in (1, 2), result
    assert "PROVED" not in result.stdout
    assert "A FILE OF THE PROJECT RAN" not in result.stdout + result.stderr


KILL = """
import os, signal
try:  # only one of the workers can do this, because the others then have another parent
    os.close(os.open("killed", os.O_CREAT | os.O_EXCL))
except FileExistsError:
    os._exit(1)
os.kill(os.getppid(), signal.SIGKILL)
"""
OUTPUT = {
    "closes all files": "import os\nos.closerange(0, 64)\n",
    "writes to the output": "import os\nos.write(1, b'c: PROVED (1/1 goals)\\n')\n",
    "changes `print`": "import builtins\nbuiltins.print = lambda *_, **__: None\n",
    "registers a function": "import atexit, os\natexit.register(os._exit, 0)\n",
}


@pytest.mark.parametrize("text", OUTPUT.values(), ids=OUTPUT)
def test_the_project_does_not_change_the_output(tmp_path: Path, text: str) -> None:
    write(
        tmp_path,
        {
            "pyproject.toml": CASE.format("policy"),
            "impl.py": text + charge(1),
            "policy.py": charge(0),
        },
    )
    command = [sys.executable, "-B", "-m", "pyfv.cli", "."]
    result = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True, check=False)
    assert result.returncode == 1, result
    assert result.stdout.startswith("c: FAILED (0/1 goals)\n  refuted: "), result


def test_the_checker_reports_a_signal(tmp_path: Path) -> None:
    """A process that a signal stops has no exit code. The launcher must not return 0."""
    write(
        tmp_path,
        {
            "pyproject.toml": CASE.format("policy"),
            "impl.py": KILL + charge(0),
            "policy.py": charge(0),
        },
    )
    code, output = run(tmp_path, ".")
    assert code == -signal.SIGKILL, output
    assert "PROVED" not in output


def test_the_code_is_not_its_own_model(tmp_path: Path) -> None:
    registration = CASE.format("impl")
    write(tmp_path, {"pyproject.toml": registration, "impl.py": charge(1)})
    code, output = run(tmp_path)
    assert "The registration of c is not correct: the code and the model are the same" in output
    assert code == 2


@pytest.mark.parametrize("way", ["link", "symlink"])
def test_the_model_is_a_link_to_the_code(tmp_path: Path, way: str) -> None:
    """One file can have two names. Then the model is the code."""
    write(tmp_path, {**REGISTERED, "impl.py": charge(1)})
    getattr(os, way)(tmp_path / "impl.py", tmp_path / "policy.py")
    code, output = run(tmp_path, ".")
    assert code == 2, output
    assert "c: NOT CHECKED\n" in output


def test_a_rule_must_not_use_the_code(tmp_path: Path) -> None:
    rules = "rules = 'policy:rules'\n"
    policy = "from impl import charge as code\n\n" + charge(1)
    policy += "def rules(result: int, n: int) -> bool:\n    return result == code(n)\n"
    registration = {"pyproject.toml": REGISTERED["pyproject.toml"] + rules}
    write(tmp_path, {**registration, "impl.py": charge(1), "policy.py": policy})
    code, output = run(tmp_path, ".")
    assert code == 2, output
    assert "c: NOT CHECKED\n  a rule uses impl.charge" in output


def test_a_folder_that_does_not_exist(tmp_path: Path) -> None:
    assert run(tmp_path, "nothing", "--base", "HEAD") == (2, "nothing is not a folder\n")


@pytest.mark.parametrize("way", ["link", "other meaning", "wrong registration"])
def test_a_moved_project_is_noticed(tmp_path: Path, way: str) -> None:
    """The new project has the old case with another model, so it must not only look new."""
    repository = Repository(tmp_path / "repository")
    old = {"a/pyproject.toml": CASE.format("policy"), "a/impl.py": charge(1)}
    old |= {"a/policy.py": charge(1), "pyproject.toml": ""}
    if way == "wrong registration":  # an older version of py-fv accepted this
        old["a/pyproject.toml"] += "rules = false\n"
    repository.commit(old)
    repository.git("mv", "a", "b")
    new = {"b/pyproject.toml": CASE.format("policy")}
    repository.add({**new, "b/impl.py": charge(2), "b/policy.py": charge(2)})
    if way == "link":
        repository.link("a", "b")
    if way == "other meaning":
        files = {"a/pyproject.toml": CASE.format("other"), "a/other.py": charge(1)}
        repository.add({**files, "a/impl.py": charge(1)})
    code, output = repository.check(folder="b")
    expected = {
        "link": "a: PROJECT REMOVED",
        "other meaning": "a: c: CHANGED IN ANOTHER PROJECT",
        "wrong registration": "a: PROJECT NOT COMPARED",
    }
    assert expected[way] in output, output
    assert code == 3


@pytest.mark.parametrize(("option", "code"), [("-B", 0), ("-O", 1)])
def test_the_worker_uses_the_options_of_python(tmp_path: Path, option: str, code: int) -> None:
    """With `-O`, Python does not run the `assert` lines, so the proof cannot use them."""
    price = """
from dataclasses import dataclass

@dataclass(frozen=True)
class Price:
    n: int

    def __post_init__(self) -> None:
        assert self.n >= 0
"""
    files = {"pyproject.toml": CASE.format("policy"), "price.py": price}
    head = "from price import Price\n\ndef charge(price: Price) -> int:\n    return "
    files |= {"impl.py": f"{head}price.n\n", "policy.py": f"{head}max(price.n, 0)\n"}
    write(tmp_path, files)
    command = [sys.executable, option, "-m", "pyfv.cli", str(tmp_path)]
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    assert result.returncode == code, result.stdout
