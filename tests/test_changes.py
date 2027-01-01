"""The import of a project must not change anything outside of its process.

The import of the code can write a file, for example the model from an old template. Then the next
process perhaps loads another model than a new Python that starts with the files of the user.
"""

import ctypes
import json
import logging
import multiprocessing
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from concurrent.futures import Future
from importlib.machinery import SourceFileLoader
from pathlib import Path

import pytest
from projects import git, log_line, pyfv
from test_process import run, write

from pyfv.config import ProgramError
from pyfv.plain import CHANGED, MOST_NAMES, Changes, Entries, entries_of
from pyfv.worker import ImportChanges, reject_errors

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


def use_link_in_temporary_folder() -> None:
    with tempfile.TemporaryDirectory() as folder:
        os.symlink(os.getcwd(), f"{folder}/project")
        Path(folder, "project/a.py").write_text("b = 2")


def import_with_bytecode() -> None:
    SourceFileLoader("a", os.path.abspath("a.py")).get_code("a")


def use_second_name_in_temporary_folder() -> None:
    with tempfile.TemporaryDirectory() as folder:
        os.link("a.py", f"{folder}/second")
        Path(folder, "second").write_text("b = 2")


def write_with_a_loader() -> None:
    SourceFileLoader("a", "a.py").set_data("a.py", b"b = 2")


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
    "a second name": (lambda: os.link("a.py", "b.py"), "a.py, b.py"),
    "another target with the same file": (turn_link, "link, next"),
    "a file behind a link": (lambda: Path("link").write_text("new"), "one/index"),
    "a path with two dots": (
        lambda: Path("__pycache__/../a.py").write_text("b = 2"),
        "a.py",
    ),
    "a link in a temporary folder": (use_link_in_temporary_folder, "a.py"),
    "a second name in a temporary folder": (use_second_name_in_temporary_folder, "a.py"),
    "a loader with a random name": (write_with_a_loader, "a.py"),
    "no bytecode": (lambda: Path("__pycache__/a.pyc").write_text(""), "__pycache__/a.pyc"),
    "another size": (lambda: os.truncate("a.py", 1), "a.py"),
    "the mode of a file": (lambda: os.chmod("a.py", 0o600), "a.py"),
    "the same mode of a file": (lambda: os.chmod("a.py", 0o644), "a.py"),  # `st_ctime` changes
    "the mode of a folder": (lambda: os.chmod("one", 0o700), "one"),
    "the same mode of a folder": (lambda: os.chmod("one", 0o755), "one"),
    "the time of a folder": (lambda: os.utime("one"), "one"),
    "the access time of a folder": (lambda: os.utime("one", ns=(2, 1)), "one"),
    "an attribute of a folder": (lambda: os.setxattr("one", "user.ready", b"1"), "one"),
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
    "a text for a pipe": (write_into_a_pipe, "pipe"),
    "the time of a pipe": (lambda: os.utime("pipe", (1, 1)), "pipe"),
}
NO_CHANGES: dict[str, Callable[[], object]] = {
    "nothing": lambda: None,
    "only read": lambda: Path("a.py").read_text(),
    "a folder that exists": lambda: Path("one").mkdir(exist_ok=True),
    "a file that does not exist": lambda: Path("no").unlink(missing_ok=True),
    "a log without a line": lambda: logging.FileHandler("a.py").close(),
    "bytecode": import_with_bytecode,
    "no output": lambda: Path(os.devnull).write_text("nothing"),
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
    (tmp_path / "app/__pycache__").mkdir()
    os.mkfifo(tmp_path / "app/pipe")
    os.chmod(tmp_path / "app/a.py", 0o644)
    os.chmod(tmp_path / "app/one", 0o755)
    os.utime(tmp_path / "app/a.py", ns=(1, 1))
    os.utime(tmp_path / "app/one", ns=(1, 1))
    os.link(tmp_path / "app/one/index", tmp_path / "app/two/index")
    (tmp_path / "app/link").symlink_to("one/index")
    monkeypatch.setattr("tempfile.tempdir", None)  # the search for a folder makes a file too
    monkeypatch.setenv("TMPDIR", str(tmp_path / "tmp"))
    monkeypatch.setattr(sys, "dont_write_bytecode", False)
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
    """This can be a folder above the project. Only Python itself writes bytecode there."""
    monkeypatch.setattr(sys, "pycache_prefix", str(folder.parent))
    assert problem_after(folder, import_with_bytecode) == ""
    assert [*folder.parent.rglob("a.*.pyc")]
    assert problem_after(folder, (folder / "a.py").unlink).startswith(f"{CHANGED}: a.py. ")


def test_the_temporary_folder_is_a_link(folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (folder.parent / "link").symlink_to("tmp")
    monkeypatch.setenv("TMPDIR", str(folder.parent / "link"))
    assert problem_after(folder, keep_temporary_files) == ""


def test_the_project_is_the_temporary_folder(folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("tempfile.tempdir", str(folder))
    assert problem_after(folder, (folder / "a.py").unlink)
    assert problem_after(folder, (folder / "link").unlink)
    assert problem_after(folder, (folder / "new.py").touch)


def test_the_text_in_a_stream(folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Python writes it later into the file, for example at the end of the process."""
    changes = Changes(str(folder), REQUEST)
    with open("a.py", "a") as file:
        monkeypatch.setattr(sys, "stdout", file)
        print("ready")
        assert (changes.problem() or "").startswith(f"{CHANGED}: a.py. ")
        monkeypatch.undo()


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


def test_the_time_of_a_device(folder: Path) -> None:
    """Other programs use a device too, so its state does not tell who changed it."""
    _, number = os.openpty()
    place = os.ttyname(number)

    def write_while_another_program_uses_it() -> None:
        Path(place).write_text("")
        time.sleep(0.05)  # the clock of the file system is not exact
        ctypes.CDLL(None).utimes(os.fsencode(place), None)  # Python does not report this

    assert problem_after(folder, write_while_another_program_uses_it) == ""
    problem = problem_after(folder, lambda: os.utime(place, (1, 1)))
    assert problem.startswith(f"{CHANGED}: {place}. ")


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


# --- The files of the project ----------------------------------------------------------------


def test_the_files_of_the_project(folder: Path) -> None:
    """Each of them can decide what an import does, also without an event of Python."""
    entries = Entries(str(folder))
    Path("../new").touch()
    os.replace("../new", "a.py")
    os.unlink("link")
    os.mkfifo("one/new")
    assert (entries.problem() or "").startswith(f"{CHANGED}: a.py, link, one/new. ")


def test_files_that_the_project_does_not_import(folder: Path) -> None:
    """Git and Python can write them at any time."""
    write(folder, {".git/index": "", "__pycache__/a.pyc": "1"})
    entries = Entries(str(folder))
    for name in (".git/index", "__pycache__/a.pyc"):
        write(folder, {"new": "1"})
        os.replace("new", name)
    write(folder, {"cache/lib/b.pyc": "1"})
    assert entries.problem() is None
    os.mkfifo("c.pyc")
    assert entries.problem() is not None


@pytest.mark.parametrize(("mode", "is_hidden"), [(0o300, True), (0o400, False), (0o000, False)])
def test_a_folder_without_a_list(folder: Path, mode: int, is_hidden: bool) -> None:
    """With the mode 0o300, a program can still use a name that it knows."""
    os.chmod("one", 0)
    if os.access("one", os.R_OK):
        os.chmod("one", 0o700)
        pytest.skip("root can list each folder")
    os.chmod("one", mode)
    try:
        entries = Entries(str(folder))
        if is_hidden:
            os.mkfifo("one/new")
        problem = entries.problem() or ""
        assert (
            problem.startswith("py-fv cannot list these folders of the project: one. ") is is_hidden
        )
        assert bool(problem) is is_hidden
    finally:
        os.chmod("one", 0o700)


@pytest.mark.skipif(sys.platform != "linux", reason="only Linux can read a folder in this way")
def test_the_list_does_not_change_a_folder(folder: Path) -> None:
    os.utime("one", ns=(0, 1))
    assert str(folder / "one/index") in entries_of(str(folder))[0]
    assert os.stat("one").st_atime_ns == 0


# --- The command -----------------------------------------------------------------------------


SETTINGS = ["no git", "another folder", "ignored", "assumed", "wrong setting"]


@pytest.mark.parametrize("setting", SETTINGS)
def test_an_import_changes_the_model(tmp_path: Path, setting: str) -> None:
    """The answer does not depend on git, because git does not always know a change."""
    files = FILES
    if setting == "ignored":  # the import adds a package with the name of a module
        rates = "def rate(x: int) -> int:\n    return "
        code = (
            "import os, shutil\nos.makedirs('rates', exist_ok=True)\n"
            "shutil.copy('template', 'rates/__init__.py')"
        )
        files = {
            "pyproject.toml": CASE,
            ".gitignore": "/rates/\n",
            "impl.py": f"{code}\n\n{HEAD}x\n",
            "policy.py": f"from rates import rate\n\n{HEAD}rate(x)\n",
            "rates.py": f"{rates}x + 1\n",
            "template": f"{rates}x\n",
        }
    changed = "rates/__init__.py" if setting == "ignored" else "policy.py"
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
    # Perhaps another process made the new folder first, because some run at the same time.
    assert f"{CHANGED}: " in output
    assert f"{changed}. " in output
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
    "an access time": (
        "'two' if os.path.getatime('two') > os.path.getmtime('two') else 'one'",
        "os.utime('two', (2, 1))",
        "two",
    ),
    "an attribute": (
        "'two' if 'user.ready' in os.listxattr('one') else 'one'",
        "os.setxattr('one', 'user.ready', b'1')",
        "one",
    ),
    "a stream": (
        "'two' if settings.ready else 'one'",
        "if not settings.ready:\n    settings.ready = True\n"
        "    sys.stdout = open('active', 'a')\n    print('ready')",
        "active",
    ),
    "a file that Python does not report": (
        "'two' if os.path.exists('marker') else 'one'",
        "if not os.path.exists('marker'):\n    os.mknod('marker')",
        "marker",
    ),
    "a named pipe": (
        "'two' if os.path.exists('marker') else 'one'",
        "if not os.path.exists('marker'):\n    os.mkfifo('marker')",
        "marker",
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
    model = f"import os, sys, settings\nsys.path.insert(0, {place})\nfrom rates import rate\n\n"
    write(project, {"settings.py": "import os\nready = bool(os.path.getsize('active'))\n"})
    write(project, {**rates, "active": "", "pyproject.toml": CASE, "one/index": "", "rates.py": ""})
    write(project, {"policy.py": f"{model}{HEAD}rate(x)\n"})
    write(project, {"impl.py": f"import os, sys, settings\n{change}\n\n{HEAD}x\n"})
    write(project, {"rates.py": rates["two/rates.py"]})
    write(tmp_path / "shared", {"rates.py": rates["one/rates.py"]})
    os.link(project / "one/index", project / "two/index")
    (project / "current").symlink_to("one/index")
    os.utime(project / "two", (0, 1))
    os.chmod(project / "two", 0o555)
    status, output = run(project)
    assert output.startswith(f"{CHANGED}: {expected.format(tmp_path)}. ")
    assert status == 2


def write_two_rates(folder: Path) -> None:
    write(folder, {"one/rates.py": f"{HEAD}x + 1\n", "two/rates.py": f"{HEAD}x\n"})


def text_with_rates(marker: Path) -> str:
    """Return a module that uses the second file if the marker exists."""
    place = f"'two' if os.path.exists({str(marker)!r}) else 'one'"
    return f"import os, sys\nsys.path.insert(0, {place})\nfrom rates import f as g\n\n{HEAD}g(x)\n"


@pytest.mark.parametrize("order", [1, -1])
def test_a_change_is_more_important_than_another_error(order: int) -> None:
    """Perhaps the other error only comes from the change."""
    jobs = [Future[None](), Future[None]()]
    jobs[0].set_exception(ProgramError("no module"))
    jobs[1].set_exception(ImportChanges("a change"))
    with pytest.raises(ImportChanges, match="a change"):
        reject_errors(jobs[::order])


def test_the_model_comes_first(tmp_path: Path) -> None:
    """Python does not report this change, and it is outside of the project."""
    project, marker = tmp_path / "app", tmp_path / "marker"
    write_two_rates(project)
    code = f"{log_line(marker, '1')}\n{HEAD}x\n"
    wait = "import sys, time\ntime.sleep('impl' not in sys.modules)\n"  # the code never does
    write(project, {**FILES, "impl.py": code, "policy.py": wait + text_with_rates(marker)})
    status, output = run(project)
    assert "c: NOT TRANSLATABLE" in output
    assert "only imports policy" in output
    assert status == 1


def test_the_code_of_another_case(tmp_path: Path) -> None:
    """The models come first. But the code of one case can change what another code finds."""
    marker = tmp_path / "marker"
    write_two_rates(tmp_path)
    make = "import os\nif not os.path.exists('marker'):\n    os.mkfifo('marker')\n\n"
    cases = CASE + CASE.replace("cases.c", "cases.d").replace("impl", "other")
    files = {"pyproject.toml": cases, "impl.py": f"{make}{HEAD}x\n", "policy.py": f"{HEAD}x\n"}
    write(tmp_path, {**files, "other.py": text_with_rates(marker)})
    status, output = run(tmp_path)
    assert output.startswith(f"{CHANGED}: marker. ")
    assert status == 2


@pytest.mark.parametrize("prefix", ["", "cache"], ids=["beside the source", "in the project"])
def test_python_writes_bytecode(tmp_path: Path, prefix: str) -> None:
    """Python makes new folders and files in the project, also for its own modules."""
    write(tmp_path, {**FILES, "impl.py": f"import colorsys\n\n{HEAD}x + 1\n"})
    variables = {**os.environ, "PYTHONPYCACHEPREFIX": prefix}
    variables.pop("PYTHONDONTWRITEBYTECODE", None)
    command = [sys.executable, "-m", "pyfv.cli"]
    for _ in range(2):
        result = subprocess.run(
            command, cwd=tmp_path, env=variables, capture_output=True, text=True
        )
        assert "c: PROVED" in result.stdout, result.stdout + result.stderr
    assert not prefix or [*tmp_path.glob("cache/**/colorsys.*.pyc")]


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
import multiprocessing, shutil
if __name__ != "__mp_main__":
    process = multiprocessing.get_context("spawn").Process(target=shutil.rmtree, args=["one", True])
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


@pytest.mark.parametrize("make", ["Path('fee').touch()", "os.mkfifo('fee')"])
def test_only_the_model_alone_makes_a_file(tmp_path: Path, make: str) -> None:
    """For a generated test, the run of the model comes before the run of the code."""
    fee = "fee = 0 if Path('fee').exists() else 1\n\n"
    start = "import os\nfrom pathlib import Path\nimport settings\n"
    make = f"if settings.initialize and not Path('fee').exists():\n    {make}\n"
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


@pytest.mark.parametrize(
    "make", ["open('new', 'w').close()", "os.mkfifo('new')", "os.utime('new')"]
)
def test_only_the_question_about_the_inputs_makes_a_file(tmp_path: Path, make: str) -> None:
    """It imports the modules of one case. The proofs import the modules of all cases."""
    code = "import os, sys\nif 'first' not in sys.modules and 'pyfv' in sys.modules:\n"
    code += f"    if os.path.exists('new') is {'utime' in make}:\n        {make}\n\n"
    first = CASE.replace("cases.c", "cases.a").replace("impl", "first")
    files = {"pyproject.toml": first + CASE + TESTS, "first.py": f"{HEAD}x\n"}
    write(tmp_path, {**files, "impl.py": f"{code}{HEAD}x\n", "policy.py": f"{HEAD}x\n"})
    write(tmp_path, {"new": ""} if "utime" in make else {})
    status, output = run(tmp_path)
    assert "a: PROVED" in output
    assert f" {CHANGED}: new. " in output
    assert "c: TESTED" not in output
    assert "the code: " not in output  # then only a later run notices it
    assert "the model: " not in output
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
    file = os.open(os.path.abspath("rates.py"), os.O_WRONLY)  # it stays the same file
    os.write(file, {f"{HEAD}x + 1\n".encode()!r})

if ('pyfv' in sys.modules) is {is_first}:
    threading.Thread(target=renew, daemon=True).start()

"""
    files = {"impl.py": f"{thread}{HEAD}x\n", "rates.py": f"{HEAD}x + 0\n"}
    model = f"from rates import f as g\n\n{HEAD}g(x)\n"
    write(tmp_path, {**FILES, **files, "policy.py": model})
    status, output = run(tmp_path)
    assert output.splitlines()[-1].startswith(f"{CHANGED}: rates.py. ")
    assert status == 2


@pytest.mark.parametrize(
    "make", ["open('new', 'w').close()", "os.path.exists('new') or os.mkfifo('new')"]
)
def test_an_error_of_the_import(tmp_path: Path, make: str) -> None:
    """The change can be the reason for the error, but perhaps there are two problems."""
    code = f"import os\nos.chdir({str(tmp_path)!r})\n{make}\nimport missing\n"
    write(tmp_path, {**FILES, "impl.py": code})
    result = pyfv(tmp_path, "--format", "json")
    [issue] = json.loads(result.stdout)["issues"]
    assert "No module named 'missing'" in issue["message"]
    assert f"{CHANGED}: new. " in issue["message"]
    assert result.returncode == 2


# --- The base version ------------------------------------------------------------------------


def make_versions(project: Path, base: dict[str, str], head: dict[str, str]) -> None:
    commit(project, base)
    git(project, "switch", "-qc", "head")
    commit(project, head)


@pytest.mark.parametrize("is_same", [True, False])
def test_the_old_code_never_runs(tmp_path: Path, is_same: bool) -> None:
    """It writes the model again, but only the old model is important for the comparison."""
    head = {"impl.py": f"{HEAD}x + 1\n"} | ({} if is_same else {"policy.py": f"{HEAD}1 + x\n"})
    make_versions(tmp_path, FILES, head)
    status, output = run(tmp_path, "--base", "main")
    assert "c: PROVED" in output
    assert ("c: MODEL UNCHANGED" if is_same else "c: MODEL CHANGED") in output
    assert ("The new code agrees with the old specification." in output) is not is_same
    assert status == (0 if is_same else 3)


MAKES = ["open({!r}, 'w').close()", "os.path.exists({0!r}) or os.mkfifo({0!r})"]


@pytest.mark.parametrize("make", MAKES)
@pytest.mark.parametrize("options", [[], ["--accept-model-changes"]])
def test_the_old_model_makes_a_file(tmp_path: Path, options: list[str], make: str) -> None:
    """The new version comes later, and it uses the same files outside of git."""
    write_two_rates(tmp_path)
    active = str(tmp_path / "active")
    start = f"import os\n{make.format(active)}\n\n"
    base = {"pyproject.toml": CASE, ".gitignore": "active\n", "impl.py": f"{HEAD}x\n"}
    head = {"impl.py": text_with_rates(tmp_path / "active"), "policy.py": f"{HEAD}x\n"}
    make_versions(tmp_path, {**base, "policy.py": f"{start}{HEAD}x\n"}, head)
    status, output = run(tmp_path, "--base", "main", *options)
    assert output.startswith(f"Cannot compare with main: {CHANGED}: ")
    assert "active. " in output
    assert "PROVED" not in output
    assert status == 2


SETTINGS_IN_A_DATABASE = "import sqlite3\nsettings = sqlite3.connect('state.db')\n"
IS_READY = "settings.execute('select ready from flags').fetchone()[0]"
MAKE_READY = "settings.execute('update flags set ready = 1')\nsettings.commit()\n\n"


def make_database(project: Path) -> None:
    with sqlite3.connect(project / "state.db") as database:
        database.executescript("create table flags(ready int); insert into flags values(0);")


def test_the_old_model_comes_after_the_new_one(tmp_path: Path) -> None:
    """The new model returns `x + 1`. Only after the import of the old one, it returns `x`."""
    write_two_rates(tmp_path)
    make_database(tmp_path)
    new = text_with_rates(Path("active")).replace("os.path.exists('active')", IS_READY)
    base = {"pyproject.toml": CASE, ".gitignore": "state.db*\n", "impl.py": f"{HEAD}x\n"}
    base["policy.py"] = f"{SETTINGS_IN_A_DATABASE}{MAKE_READY}{HEAD}x\n"
    make_versions(tmp_path, base, {"policy.py": SETTINGS_IN_A_DATABASE + new})
    status, output = run(tmp_path, "--base", "main")
    assert "c: NOT TRANSLATABLE" in output
    assert "only imports policy" in output
    assert status == 1


@pytest.mark.parametrize("is_new_model", [True, False])
@pytest.mark.parametrize("way", ["an import", "a call"])
def test_production_code_selects_the_old_model(
    tmp_path: Path, way: str, is_new_model: bool
) -> None:
    """py-fv cannot see a change in a database. And a generated call can write a file.

    Before the check, the old model returns `x + 1`, and after it `x`. The new code returns `x`. Its
    model is a new one, or the same text selects `x` because of a new file.
    """
    write_two_rates(tmp_path)
    make_database(tmp_path)
    warm = CASE.replace("cases.c", "cases.w").replace("impl", "warm").replace("policy", "same")
    condition = f"{IS_READY} or os.path.exists('active') or os.path.exists('new')"
    old = text_with_rates(Path("active")).replace("os.path.exists('active')", condition)
    same = f"{HEAD}x\n"
    base = {"pyproject.toml": CASE + warm + TESTS, ".gitignore": "state.db*\nactive\n"}
    base |= {"impl.py": f"{HEAD}x + 1\n", "policy.py": SETTINGS_IN_A_DATABASE + old}
    head = {"policy.py": same} if is_new_model else {"new": ""}
    if way == "an import":
        head |= {"impl.py": SETTINGS_IN_A_DATABASE + MAKE_READY + same}
    else:
        call = "open('active', 'w').close()\n    return"
        head |= {"impl.py": same, "warm.py": same.replace("return", call)}
    make_versions(tmp_path, {**base, "warm.py": same, "same.py": same}, head)
    status, output = run(tmp_path, "--base", "main")
    assert "c: PROVED" in output
    assert "c: MODEL CHANGED\n  one/rates.py\n" in output
    assert "The new code agrees" not in output
    assert status == 3


@pytest.mark.parametrize("make", MAKES)
def test_a_proof_with_an_old_model_makes_a_file(tmp_path: Path, make: str) -> None:
    """Then the next one starts in another state, and it cannot tell anything."""
    marker = tmp_path / "marker"
    write_two_rates(tmp_path)
    kind = "type Number = int\nVERSION = "
    use = "from kinds import Number\n\ndef f(x: Number) -> int:\n    return "
    make = f"import os, kinds\nif kinds.VERSION == 1:\n    {make.format(str(marker))}\n\n"
    cases = CASE + CASE.replace("cases.c", "cases.d").replace("impl", "other")
    code = {"impl.py": make + HEAD + "x + 1\n", "other.py": text_with_rates(marker)}
    base = {"pyproject.toml": cases, "kinds.py": f"{kind}1\n", "policy.py": f"{use}x\n"}
    head = {"kinds.py": f"{kind}2\n", "policy.py": f"{use}x + 1\n"}
    make_versions(tmp_path, {**base, **code}, head)
    status, output = run(tmp_path, "--base", "main")
    assert ("c: PROVED" in output, "d: PROVED" in output) == (True, True)
    assert f"The new code does not run with the old specification: {CHANGED}: " in output
    assert "old specification, because an earlier check changed something" in output
    assert "The new code agrees" not in output
    assert status == 3


def test_a_proof_with_an_old_model_does_not_run(tmp_path: Path) -> None:
    """It changes nothing, so the next one is still possible."""
    kind, use = "type Number = int\nVERSION = ", "from kinds import Number\n\n"
    model = f"{use}def f(x: Number) -> int:\n    return "
    stop = "import kinds\nif kinds.VERSION == 1:\n    raise ValueError\n\n"
    cases = CASE + CASE.replace("cases.c", "cases.d").replace("impl", "other").replace(
        "policy", "fee"
    )
    code = {"impl.py": f"{stop}{HEAD}x + 1\n", "other.py": f"{HEAD}x + 1\n"}
    base = {"pyproject.toml": cases, "kinds.py": f"{kind}1\n", "policy.py": f"{model}x\n"}
    base["fee.py"] = f"{HEAD}x\n"
    head = {"kinds.py": f"{kind}2\n", "policy.py": f"{model}x + 1\n"}
    head["fee.py"] = f"{HEAD}x + 1\n"
    make_versions(tmp_path, {**base, **code}, head)
    status, output = run(tmp_path, "--base", "main")
    assert output.count("The new code does not run with the old specification: ") == 1
    assert "The new code does not agree with the old specification:\n" in output
    assert status == 3


def test_a_registration_outside_of_git(tmp_path: Path) -> None:
    """There is no comparison, but the results of the checks stay."""
    write(tmp_path, {"pyproject.toml": CASE})
    files = {"impl.py": f"{HEAD}x\n", "policy.py": f"{HEAD}x\n"}
    write(tmp_path / "app", files)
    (tmp_path / "app/pyproject.toml").symlink_to("../pyproject.toml")
    commit(tmp_path / "app", {})
    status, output = run(tmp_path / "app", "--base", "main")
    assert "c: PROVED" in output
    assert "Cannot compare with main: pyproject.toml is not in this git repository\n" in output
    assert status == 2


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
