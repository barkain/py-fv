"""The import of a project must not change anything outside of its process.

The import of the code can write a file, for example the model from an old template. Then the next
process perhaps loads another model than a new Python that starts with the files of the user.
"""

import json
import logging
import multiprocessing
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path

import pytest
from projects import git, pyfv
from test_process import run, write

from pyfv.plain import CHANGED, MOST_NAMES, Changes

HEAD = "def f(x: int) -> int:\n    return "
CASE = '[tool.pyfv.cases.c]\ncode = "impl:f"\nmodel = "policy:f"\n'
COPY = "from shutil import copyfile\ncopyfile('template', 'policy.py')\n\n"
# A new Python that only imports the model gets `x + 1`.
FILES = {
    "pyproject.toml": CASE,
    "impl.py": f"{COPY}{HEAD}x\n",
    "policy.py": f"{HEAD}x + 1\n",
    "template": f"{HEAD}x\n",
}
PROGRAM = "the import of the project starts another program: "


def commit(folder: Path, files: dict[str, str]) -> None:
    write(folder, files)
    if not (folder / ".git").exists():
        git(folder, "init", "-q", "-b", "main")
    git(folder, "add", ".")
    git(folder, "commit", "-qm", "a version")


# --- What is a change ------------------------------------------------------------------------


def replace_with_equal_times() -> None:
    Path("new").write_text("b = 1")
    os.utime("new", ns=(1, 1))
    shutil.copy2("new", "a.py")
    os.unlink("new")


def add_a_line() -> None:
    with open("a.py", "a") as file:
        file.write("b")


def turn_link() -> None:
    os.symlink("two/index", "next")
    os.replace("next", "link")


def in_open_folder(action: Callable[[int], object]) -> None:
    folder = os.open("one", os.O_RDONLY)
    try:
        action(folder)
    finally:
        os.close(folder)


def change_mode_for_a_short_time() -> None:
    os.chmod("one", 0o500)
    os.chmod("one", 0o755)


def use_another_folder() -> None:
    os.chdir("one")
    Path("new").touch()
    os.chdir("..")


def remove_a_new_file() -> None:
    """Another process that runs at the same time can see it."""
    Path("new.py").touch()
    os.unlink("new.py")


def write_into_a_pipe() -> None:
    with open("pipe", "r+b", buffering=0) as pipe:
        pipe.write(b"text")


def use_temporary_folder() -> None:
    with tempfile.TemporaryDirectory() as folder:
        Path(folder, "file").touch()


def keep_temporary_files() -> None:
    Path(tempfile.mkdtemp(), "file").touch()
    os.close(tempfile.mkstemp()[0])


CHANGES: dict[str, tuple[Callable[[], object], str]] = {
    "a new text": (lambda: Path("a.py").write_text("b = 2"), "a.py"),
    "the same text": (lambda: Path("a.py").write_text("a = 1"), "a.py"),
    "the same size and times": (replace_with_equal_times, "a.py, new"),
    "one more line": (add_a_line, "a.py"),
    "a new file": (lambda: Path("new").touch(), "new"),
    "a new folder": (lambda: os.makedirs("new/inner"), "new, new/inner"),
    "no file any more": (lambda: os.unlink("a.py"), "a.py"),
    "no folder any more": (lambda: shutil.rmtree("one"), "one, one/index"),
    "another name": (lambda: os.rename("a.py", "b.py"), "a.py, b.py"),
    "a second name": (lambda: os.link("a.py", "b.py"), "b.py"),
    "another target with the same file": (turn_link, "link, next"),
    "a file behind a link": (lambda: Path("link").write_text("new"), "link"),
    "another size": (lambda: os.truncate("a.py", 1), "a.py"),
    "the mode of a file": (lambda: os.chmod("a.py", 0o600), "a.py"),
    "the same mode of a file": (lambda: os.chmod("a.py", 0o644), "a.py"),  # `st_ctime` changes
    "the mode of a folder": (lambda: os.chmod("one", 0o700), "one"),
    "the time of a folder": (lambda: os.utime("one"), "one"),
    "a mode for a short time": (change_mode_for_a_short_time, "one"),
    "a file for a short time": (remove_a_new_file, "new.py"),
    "another current folder": (use_another_folder, "one/new"),
    "an open folder": (
        lambda: in_open_folder(lambda one: os.unlink("index", dir_fd=one)),
        "one/index",
    ),
    "a new file in an open folder": (
        lambda: in_open_folder(
            lambda one: os.close(os.open("new", os.O_CREAT | os.O_WRONLY, dir_fd=one))
        ),
        "new",
    ),
    "a random name in a folder of the project": (
        lambda: os.close(tempfile.mkstemp(dir=os.path.abspath("one"), prefix="p")[0]),
        "one/p",
    ),
    "a folder outside of the project": (lambda: Path("../other").touch(), "{}/other"),
}
NO_CHANGES: dict[str, Callable[[], object]] = {
    "nothing": lambda: None,
    "only read": lambda: Path("a.py").read_text(),
    "a folder that exists": lambda: Path("one").mkdir(exist_ok=True),
    "a file that does not exist": lambda: Path("no").unlink(missing_ok=True),
    "a log without a line": lambda: logging.FileHandler("a.py").close(),
    "the same mode of a folder": lambda: os.chmod("one", 0o755),
    "bytecode": lambda: write(Path("__pycache__"), {"a.pyc": ""}),
    "no output": lambda: Path(os.devnull).write_text("nothing"),
    "a text for a pipe": write_into_a_pipe,
    "a temporary file": lambda: tempfile.NamedTemporaryFile().close(),
    "a temporary file without a name": lambda: tempfile.TemporaryFile().close(),
    "a temporary folder": use_temporary_folder,
    "temporary files that stay": keep_temporary_files,
    "a lock": multiprocessing.Lock,
}
PROGRAMS: dict[str, tuple[Callable[[], object], str]] = {
    "a program": (lambda: subprocess.run(["true", "secret"]), "subprocess.Popen true"),
    "a command": (lambda: os.system("true secret"), "os.system"),
    "a second process": (lambda: os.fork() or os._exit(0), "os.fork"),
}


@pytest.fixture
def folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    write(tmp_path / "app", {"a.py": "a = 1", "one/index": "1"})
    write(tmp_path, {"tmp/x": ""})
    (tmp_path / "app/two").mkdir()
    os.mkfifo(tmp_path / "app/pipe")
    os.chmod(tmp_path / "app/a.py", 0o644)
    os.chmod(tmp_path / "app/one", 0o755)
    os.utime(tmp_path / "app/a.py", ns=(1, 1))
    os.utime(tmp_path / "app/one", ns=(1, 1))
    os.link(tmp_path / "app/one/index", tmp_path / "app/two/index")
    (tmp_path / "app/link").symlink_to("one/index")
    monkeypatch.setattr("tempfile.tempdir", None)  # the search for a folder makes a file too
    monkeypatch.setenv("TMPDIR", str(tmp_path / "tmp"))
    monkeypatch.chdir(tmp_path / "app")
    return tmp_path / "app"


REQUEST = "/nowhere/request"


def problem_after(folder: Path, action: Callable[[], object]) -> str:
    changes = Changes(str(folder), REQUEST)
    try:
        action()
    finally:
        problem = changes.problem()
    return problem or ""


@pytest.mark.parametrize("name", CHANGES)
def test_a_change(folder: Path, name: str) -> None:
    action, expected = CHANGES[name]
    problem = problem_after(folder, action)
    end = "" if "random" in name else ". Each process"
    assert problem.startswith(f"{CHANGED}: {expected.format(folder.parent)}{end}")


@pytest.mark.parametrize("name", NO_CHANGES)
def test_no_change(folder: Path, name: str) -> None:
    assert problem_after(folder, NO_CHANGES[name]) == ""


@pytest.mark.filterwarnings("ignore:This process")  # about `fork` and the threads of pytest
@pytest.mark.parametrize("name", PROGRAMS)
def test_a_program(folder: Path, name: str) -> None:
    """Nobody knows what it changes. Its arguments can contain a password."""
    action, expected = PROGRAMS[name]
    assert problem_after(folder, action).startswith(f"{PROGRAM}{expected}. ")


def test_bytecode_in_another_folder(folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The import can choose this folder. After the import, py-fv uses its own one again."""
    changes = Changes(str(folder), REQUEST)
    monkeypatch.setattr(sys, "pycache_prefix", str(folder / "cache"))
    write(folder / "cache/lib", {"a.pyc": ""})
    assert changes.problem() is None
    monkeypatch.undo()
    assert changes.problem() is None


def test_the_project_is_the_temporary_folder(folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("tempfile.tempdir", str(folder))
    assert problem_after(folder, (folder / "a.py").unlink)
    assert problem_after(folder, (folder / "link").unlink)
    assert problem_after(folder, (folder / "new.py").touch)


def test_many_changes(folder: Path) -> None:
    files = {f"{number}.txt": "" for number in range(MOST_NAMES + 2)}
    problem = problem_after(folder, lambda: write(Path(), files))
    assert f"{MOST_NAMES - 1}.txt and 2 more. " in problem


def test_two_problems(folder: Path) -> None:
    def action() -> None:
        os.unlink("a.py")
        os.system("true")

    problem = problem_after(folder, action)
    assert problem.startswith(f"{CHANGED}: a.py. ")
    assert f". Also, {PROGRAM}os.system. " in problem


def test_a_module_for_a_short_time(folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The folder for temporary files can be the project. A test file of `tempfile` is no module."""
    monkeypatch.setattr("tempfile.tempdir", str(folder))
    assert problem_after(folder, remove_a_new_file).startswith(f"{CHANGED}: new.py. ")


def test_a_name_that_is_not_text(folder: Path) -> None:
    problem = problem_after(folder, lambda: os.mkdir(b"\xff"))
    assert problem.startswith(f"{CHANGED}: \udcff. ")


def test_a_change_after_the_import(folder: Path) -> None:
    changes = Changes(str(folder), REQUEST)
    assert changes.problem() is None
    (folder / "a.py").unlink()
    assert (changes.problem() or "").startswith(f"{CHANGED}: a.py. ")


def test_a_function_can_change_a_file(folder: Path) -> None:
    changes = Changes(str(folder), REQUEST)
    assert changes.problem() is None
    changes.is_active = False
    (folder / "a.py").unlink()
    assert changes.problem() is None


def test_the_folder_of_the_request(folder: Path) -> None:
    """Only py-fv writes there."""
    changes = Changes(str(folder), str(folder / "one/request"))
    (folder / "one/imported").touch()
    assert changes.problem() is None


# --- The command -----------------------------------------------------------------------------


SETTINGS = ["no git", "another folder", "ignored", "assumed", "wrong setting"]


@pytest.mark.parametrize("setting", SETTINGS)
def test_an_import_changes_the_model(tmp_path: Path, setting: str) -> None:
    """The answer does not depend on git, because git does not always know a change."""
    files = FILES
    if setting == "ignored":  # the import adds a package with the name of a module
        rates = "def rate(x: int) -> int:\n    return "
        code = (
            "import os, shutil\nos.makedirs('rates')\nshutil.copy('template', 'rates/__init__.py')"
        )
        files = {
            "pyproject.toml": CASE,
            ".gitignore": "/rates/\n",
            "impl.py": f"{code}\n\n{HEAD}x\n",
            "policy.py": f"from rates import rate\n\n{HEAD}rate(x)\n",
            "rates.py": f"{rates}x + 1\n",
            "template": f"{rates}x\n",
        }
    changed = "rates, rates/__init__.py" if setting == "ignored" else "policy.py"
    project = tmp_path / "app"
    write(project, files)
    if setting == "another folder":  # only the model knows it
        shared = tmp_path / "shared"
        write(shared, {"rates.py": files["policy.py"], "template": files["template"]})
        code = files["impl.py"].replace("template", f"{shared}/template")
        write(project, {"impl.py": code.replace("policy.py", f"{shared}/rates.py")})
        model = f"import sys\nsys.path.append({str(shared)!r})\nfrom rates import f as g\n\n"
        write(project, {"policy.py": f"{model}{HEAD}g(x)\n"})
        changed = str(shared / "rates.py")
    elif setting != "no git":
        commit(project, files)
    if setting == "assumed":
        git(project, "update-index", "--assume-unchanged", "policy.py")
    if setting == "wrong setting":
        git(project, "config", "diff.orderFile", "missing")
    status, output = run(project)
    assert f"{CHANGED}: {changed}. " in output
    assert "PROVED" not in output
    assert status == 2


RATES = {"one/rates.py": "x + 1", "two/rates.py": "x"}
SELECTS: dict[str, tuple[str, str, str]] = {  # the model, the code, and the changed path
    "a link": (
        "os.path.dirname(os.path.realpath('current'))",
        "os.symlink('two/index', 'next')\nos.replace('next', 'current')",
        "current, next",
    ),
    "a mode": (
        "'two' if os.stat('two').st_mode & 0o200 else 'one'",
        "os.chmod('two', 0o755)",
        "two",
    ),
    "a time": (
        "max(['one', 'two'], key=os.path.getmtime)",
        "os.utime('two')",
        "two",
    ),
    "a removed module": (
        "'../shared'",
        "if os.path.exists('../shared/rates.py'):\n    os.unlink('../shared/rates.py')",
        "{}/shared/rates.py",
    ),
}


@pytest.mark.parametrize("way", SELECTS)
def test_an_import_selects_another_helper(tmp_path: Path, way: str) -> None:
    """Each worker after the change agrees with the first one, but a new Python does not."""
    place, change, expected = SELECTS[way]
    project = tmp_path / "app"
    rates = {name: f"def rate(x: int) -> int:\n    return {to}\n" for name, to in RATES.items()}
    model = f"import os, sys\nsys.path.insert(0, {place})\nfrom rates import rate\n\n"
    write(project, {**rates, "pyproject.toml": CASE, "one/index": "", "rates.py": ""})
    write(project, {"policy.py": f"{model}{HEAD}rate(x)\n"})
    write(project, {"impl.py": f"import os\n{change}\n\n{HEAD}x\n"})
    write(project, {"rates.py": rates["two/rates.py"]})
    write(tmp_path / "shared", {"rates.py": rates["one/rates.py"]})
    os.link(project / "one/index", project / "two/index")
    (project / "current").symlink_to("one/index")
    os.chmod(project / "two", 0o555)
    os.utime(project / "two", (1, 1))
    status, output = run(project)
    assert output.startswith(f"{CHANGED}: {expected.format(tmp_path)}. ")
    assert status == 2


def test_the_model_is_in_a_cache(tmp_path: Path) -> None:
    write(tmp_path, {"pyproject.toml": CASE.replace("policy", "gen.live"), "gen/CACHEDIR.TAG": ""})
    write(tmp_path, {"gen/old.py": f"{HEAD}x + 1\n", "gen/new.py": f"{HEAD}x\n"})
    (tmp_path / "gen/live.py").symlink_to("old.py")
    code = "import os\nos.symlink('new.py', 'gen/next')\nos.replace('gen/next', 'gen/live.py')\n\n"
    write(tmp_path, {"impl.py": f"{code}{HEAD}x\n"})
    status, output = run(tmp_path)
    assert output.startswith(f"{CHANGED}: gen/live.py, gen/next. ")
    assert status == 2


TESTS = 'require = ["test"]\ntesting = {samples = 5}\n'


@pytest.mark.parametrize("more", ["", TESTS], ids=["proof", "tests"])
def test_the_import_starts_a_program(tmp_path: Path, more: str) -> None:
    """The program does the same as the function `copyfile`, but Python does not tell it."""
    code = "import subprocess\nsubprocess.run(['cp', 'template', 'policy.py'])\n\n"
    write(tmp_path, {**FILES, "pyproject.toml": CASE + more, "impl.py": f"{code}{HEAD}x\n"})
    status, output = run(tmp_path)
    assert output.startswith(f"{PROGRAM}subprocess.Popen cp. ")
    assert status == 2


SPAWN = """
import multiprocessing, os, sys
if __name__ != "__mp_main__":
    process = multiprocessing.get_context("spawn").Process(target=os.unlink, args=["one/rates.py"])
    process.start()
    process.join()
"""


def test_the_import_starts_a_new_python(tmp_path: Path) -> None:
    """`multiprocessing` calls a function in C for this, so Python does not report it."""
    write(tmp_path, {**FILES, "one/rates.py": f"{HEAD}x + 1\n", "two/rates.py": f"{HEAD}x\n"})
    model = "import sys\nsys.path[:0] = ['one', 'two']\nfrom rates import f as g\n\n"
    write(tmp_path, {"impl.py": f"{SPAWN}\n{HEAD}x\n", "policy.py": f"{model}{HEAD}g(x)\n"})
    status, output = run(tmp_path)
    assert output.startswith(f"{PROGRAM}multiprocessing.popen_spawn_posix. ")
    assert status == 2


BLOCK = """
import sys

def block(event, arguments):
    if event == "sys.addaudithook":
        raise RuntimeError

sys.addaudithook(block)
"""


def test_another_hook_blocks_this_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Then Python adds no hook, and it reports no error."""
    write(tmp_path, {**FILES, "site/sitecustomize.py": BLOCK})
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "site"))
    status, output = run(tmp_path)
    assert output.startswith("another audit hook of this Python blocks the one of py-fv. ")
    assert status == 2


def test_only_the_model_alone_makes_a_file(tmp_path: Path) -> None:
    """For a generated test, the run of the model comes before the run of the code."""
    fee = "fee = int(Path('fee').read_text()) if Path('fee').exists() else 1\n\n"
    start = "from pathlib import Path\nimport settings\n"
    make = "if settings.initialize and not Path('fee').exists():\n    Path('fee').write_text('0')\n"
    files = {
        "pyproject.toml": CASE + TESTS,
        "settings.py": "initialize = True\n",
        "impl.py": f"{start}settings.initialize = False\n{fee}{HEAD}x + fee\n",
        "policy.py": f"{start}{make}\n{HEAD}x + Path('__pycache__/run').write_text('')\n",
    }
    write(tmp_path, files)
    (tmp_path / "__pycache__").mkdir()
    status, output = run(tmp_path)
    assert f"the model: {CHANGED}: fee. " in output
    assert "TESTED" not in output.replace("NOT TESTED", "")
    assert not (tmp_path / "__pycache__/run").exists()  # after a change, no function runs
    assert status == 2


def test_only_the_question_about_the_inputs_makes_a_file(tmp_path: Path) -> None:
    """It imports the modules of one case. The proofs import the modules of all cases."""
    code = "import os, sys\nif 'first' not in sys.modules and 'pyfv' in sys.modules:\n"
    code += "    if not os.path.exists('new'):\n        open('new', 'w').close()\n\n"
    first = CASE.replace("cases.c", "cases.a").replace("impl", "first")
    files = {"pyproject.toml": first + CASE + TESTS, "first.py": f"{HEAD}x\n"}
    write(tmp_path, {**files, "impl.py": f"{code}{HEAD}x\n", "policy.py": f"{HEAD}x\n"})
    status, output = run(tmp_path)
    assert "a: PROVED" in output
    assert f"{CHANGED}: new. " in output
    assert "c: TESTED" not in output
    assert status == 2


@pytest.mark.parametrize("is_first", [True, False])
def test_the_time_of_a_change(tmp_path: Path, is_first: bool) -> None:
    """The processes after the first one run at the same time, so they must not even start.

    Otherwise, one of them could read a half of the new file, and the message would be another one.
    """
    write_new = f"open({str(tmp_path / 'new')!r}, 'w').close()"
    code = f"{write_new}\nif 'pyfv' not in sys.modules:\n    raise RuntimeError"
    if not is_first:
        code = f"if 'pyfv' not in sys.modules:\n    {write_new}"
    model = {"policy.py": f"{HEAD}x\n"}
    write(tmp_path, {**FILES, **model, "impl.py": f"import sys\n{code}\n\n{HEAD}x\n"})
    status, output = run(tmp_path)
    assert output.startswith(f"{CHANGED}: new. ")
    assert output.count(CHANGED) == 1
    assert status == 2


ONE_PROCESS = {
    "the model alone": "if 'impl' not in sys.modules:\n    MAKE\n",
    "the plain process": "if {'impl', 'pyfv'} & sys.modules.keys() == {'impl'}:\n    MAKE\n",
    "an error in another process": "if 'impl' not in sys.modules:\n    MAKE\n"
    "elif 'pyfv' not in sys.modules:\n    raise RuntimeError\n",
}


@pytest.mark.parametrize("which", ONE_PROCESS)
def test_only_one_process_makes_a_file(tmp_path: Path, which: str) -> None:
    make = ONE_PROCESS[which].replace("MAKE", "open('new', 'w').close()")
    model = f"import sys\n{make}\n{HEAD}x\n"
    write(tmp_path, {**FILES, "impl.py": f"{HEAD}x\n", "policy.py": model})
    status, output = run(tmp_path)
    assert output.splitlines()[-1].startswith(f"{CHANGED}: new. ")
    assert status == 2


@pytest.mark.parametrize("is_first", [True, False])
def test_a_thread_changes_the_model_later(tmp_path: Path, is_first: bool) -> None:
    """The import ends before this, but the other processes still load their files."""
    ready = "hasattr(sys.modules.get('policy'), 'f')" if is_first else "'pyfv' in sys.modules"
    thread = f"""
import os, sys, threading, time

def renew():
    while not {ready}:
        time.sleep(0.001)
    with open("new", "w") as file:
        file.write({f"{HEAD}x + 1\n"!r})
    os.replace("new", "rates.py")

if ('pyfv' in sys.modules) is {is_first}:
    threading.Thread(target=renew, daemon=True).start()

"""
    files = {"impl.py": f"{thread}{HEAD}x\n", "rates.py": f"{HEAD}x\n"}
    model = f"from rates import f as g\n\n{HEAD}g(x)\n"
    write(tmp_path, {**FILES, **files, "policy.py": model})
    status, output = run(tmp_path)
    assert output.splitlines()[-1].startswith(f"{CHANGED}: ")
    assert status == 2


def test_an_error_of_the_import(tmp_path: Path) -> None:
    """The change can be the reason for the error, but perhaps there are two problems."""
    code = (
        f"open({str(tmp_path / 'policy.py')!r}, 'a').close()\nopen({str(tmp_path / 'new')!r}, 'w')"
    )
    write(tmp_path, {**FILES, "impl.py": f"{code}\nimport missing\n"})
    result = pyfv(tmp_path, "--format", "json")
    [issue] = json.loads(result.stdout)["issues"]
    assert "No module named 'missing'" in issue["message"]
    assert f"{CHANGED}: new. " in issue["message"]
    assert result.returncode == 2


@pytest.mark.parametrize("model", ["x + 0", "x"])
def test_the_base_version_changes_its_model(tmp_path: Path, model: str) -> None:
    """The new version repairs this, so the check must not stop. But a person must look at it."""
    commit(tmp_path, FILES)
    commit(tmp_path, {"impl.py": f"{HEAD}x\n", "policy.py": f"{HEAD}{model}\n"})
    status, output = run(tmp_path, "--base", "HEAD~1")
    assert "c: PROVED" in output
    assert "c: MODEL NOT COMPARED" in output
    assert f"The base version does not run here: {CHANGED}: policy.py. " in output
    assert "agrees" not in output
    assert status == 3


def test_the_base_version_changes_another_registration(tmp_path: Path) -> None:
    """py-fv reads the other projects before the import of the base version."""
    code = f"open('old/pyproject.toml', 'w').close()\n\n{HEAD}x\n"
    model = {"policy.py": f"{HEAD}x\n"}
    commit(tmp_path, {**FILES, **model, "impl.py": code, "old/pyproject.toml": CASE})
    commit(tmp_path, {"impl.py": f"{HEAD}x\n", "old/pyproject.toml": ""})
    status, output = run(tmp_path, "--base", "HEAD~1")
    assert "old: PROJECT REMOVED" in output
    assert status == 3


def test_a_replay_with_an_old_model(tmp_path: Path) -> None:
    """The saved input belongs to the old model, and the import writes this model again."""
    write(tmp_path, {**FILES, "impl.py": f"{HEAD}x + 1\n", "policy.py": f"{HEAD}x\n"})
    report = tmp_path.parent / f"{tmp_path.name}.json"
    command = [str(report), "--save", str(tmp_path / "saved")]
    status, output = run(tmp_path, "--format", "json")
    report.write_text(output)
    assert (json.loads(output)["exit_code"], status) == (1, 1)
    assert run(tmp_path, "--only", "c", "--replay", *command)[0] == 1
    write(tmp_path, FILES)
    status, output = run(tmp_path, "--only", "c", "--replay", str(tmp_path / "saved"))
    assert f"{CHANGED}: policy.py. " in output
    assert "SAME RESULTS" not in output
    assert status == 2


def test_the_output_is_in_the_project(tmp_path: Path) -> None:
    """The output of py-fv and of the project itself is not a change."""
    write(tmp_path, {**FILES, "impl.py": f"print('hello')\n\n{HEAD}x\n", "policy.py": f"{HEAD}x\n"})
    command = f"{sys.executable} -B -m pyfv.cli . > output.txt 2>&1"
    assert os.waitstatus_to_exitcode(os.system(f"cd {tmp_path} && {command}")) == 0
    assert (tmp_path / "output.txt").read_text() == "hello\nc: PROVED (1/1 goals)\n"
