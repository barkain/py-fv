"""Each process of a check must find the same files.

The import of the code can write a file, for example the model from an old template. Then the first
process perhaps loads another model than a new Python that starts with the files of the user.
"""

import json
import os
import shutil
import sys
import time
from collections.abc import Callable
from pathlib import Path

import pytest
from projects import git, pyfv
from test_process import run, write

from pyfv.watch import MOST_NAMES, Watch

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
CHANGED = "files changed during the import of the project: "


def commit(folder: Path, files: dict[str, str]) -> None:
    write(folder, files)
    if not (folder / ".git").exists():
        git(folder, "init", "-q", "-b", "main")
    git(folder, "add", ".")
    git(folder, "commit", "-qm", "a version")


# --- What is a change ------------------------------------------------------------------------


def replace_with_equal_times(folder: Path) -> None:
    (folder / "new").write_text("b = 1")
    os.utime(folder / "new", ns=(1, 1))
    shutil.copy2(folder / "new", folder / "app/a.py")
    (folder / "new").unlink()


def turn_link(folder: Path) -> None:
    (folder / "app/link").unlink()
    (folder / "app/link").symlink_to("../two")


CHANGES: dict[str, tuple[Callable[[Path], object], str]] = {
    "the same size and times": (replace_with_equal_times, "a.py"),
    "a new file": (lambda f: (f / "app/new.json").touch(), "new.json"),
    "a new folder": (lambda f: (f / "app/new").mkdir(), "new"),
    "no file any more": (lambda f: (f / "app/a.py").unlink(), "a.py"),
    "another name": (lambda f: (f / "app/a.py").rename(f / "app/b.py"), "a.py, b.py"),
    "a link to another folder": (turn_link, "link, link/two.txt"),
    "a file behind a link": (lambda f: (f / "one/data").write_text("new"), "link/data"),
    "a module in the search path": (lambda f: (f / "path/m.py").touch(), "{}/path/m.py"),
    "a package in the search path": (lambda f: (f / "path/m").mkdir(), "{}/path/m"),
    "a new folder of the search path": (lambda f: (f / "later").mkdir(), "{}/later"),
    "a ZIP file": (lambda f: (f / "modules.zip").write_bytes(b"PK"), "{}/modules.zip"),
}
NO_CHANGES: dict[str, Callable[[Path], object]] = {
    "nothing": lambda f: None,
    "only read": lambda f: (f / "app/a.py").read_text(),
    "bytecode": lambda f: write(f / "app/__pycache__", {"a.pyc": ""}),
    "git": lambda f: write(f / "app/.git", {"index": "new"}),
    "a cache": lambda f: write(f / "app/.cache", {"x.py": "new"}),
    "no module in the search path": lambda f: write(f / "path", {"data": "", "no-name/m.py": ""}),
    "a temporary file": lambda f: write(f / "app/tmp", {"pyfv-1/ask": ""}),
    "a virtual environment": lambda f: write(f / "app/.venv", {"m.py": ""}),
    "a folder that is not in use": lambda f: write(f / "two", {"m.py": ""}),
}


@pytest.fixture
def folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    write(
        tmp_path / "app", {"a.py": "a = 1", ".cache/CACHEDIR.TAG": "", "tmp/x": "", ".venv/x": ""}
    )
    write(tmp_path, {"one/data": "", "two/two.txt": "", "path/x": "", "modules.zip": ""})
    os.utime(tmp_path / "app/a.py", ns=(1, 1))
    (tmp_path / "app/link").symlink_to("../one")
    (tmp_path / "app/circle").symlink_to(".")
    (tmp_path / "app/nothing").symlink_to("nothing")
    os.mkfifo(tmp_path / "app/pipe")
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path / "app/tmp"))
    monkeypatch.setattr(sys, "prefix", str(tmp_path / "app/.venv"))
    return tmp_path


def watch(folder: Path) -> Watch:
    path = [str(folder / name) for name in ("app", "path", "later", "modules.zip")]
    return Watch(folder / "app", folder / "app", path)


@pytest.mark.parametrize("name", CHANGES)
def test_a_change(folder: Path, name: str) -> None:
    change, expected = CHANGES[name]
    watched = watch(folder)
    change(folder)
    problem = watched.problem() or ""
    if name == "a link to another folder":  # the old file is not there any more
        expected = "link, link/data, link/two.txt"
    assert problem.startswith(f"{CHANGED}{expected.format(folder)}. ")


@pytest.mark.parametrize("name", NO_CHANGES)
def test_no_change(folder: Path, name: str) -> None:
    watched = watch(folder)
    NO_CHANGES[name](folder)
    assert watched.problem() is None


def test_the_project_is_the_temporary_folder(folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("tempfile.tempdir", str(folder / "app"))
    watched = watch(folder)
    (folder / "app/a.py").unlink()
    assert watched.problem()


def test_many_changes(folder: Path) -> None:
    watched = watch(folder)
    write(folder / "app", {f"{number}.txt": "" for number in range(MOST_NAMES + 2)})
    assert f"{MOST_NAMES - 1}.txt and 2 more. " in (watched.problem() or "")


def test_a_loaded_module_from_another_folder(folder: Path) -> None:
    """Only the import tells its folder, for example with `sys.path.append`."""
    old, new = str(folder / "one/data"), folder / "two/new.py"
    watched = watch(folder)
    time.sleep(0.02)  # the clock of a file system is not exact, and a process needs more time
    new.touch()
    assert watched.problem([old]) is None
    assert str(new) in (watched.problem([old, str(new)]) or "")


def test_the_repository_of_the_project(folder: Path) -> None:
    """The project can also load modules from the other folders of its repository."""
    (folder / ".git").mkdir()
    watched = watch(folder)
    (folder / "two/new.txt").touch()
    assert f"{CHANGED}../two/new.txt. " in (watched.problem() or "")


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
    assert f"{CHANGED}{changed}. " in output
    assert "PROVED" not in output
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
    assert output.startswith(f"{CHANGED}new. ")
    assert output.count(CHANGED) == 1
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
    assert f"{CHANGED}new. " in issue["message"]
    assert result.returncode == 2


@pytest.mark.parametrize("model", ["x + 0", "x"])
def test_the_base_version_changes_its_model(tmp_path: Path, model: str) -> None:
    """The new version repairs this, so the check must not stop. But a person must look at it."""
    commit(tmp_path, FILES)
    commit(tmp_path, {"impl.py": f"{HEAD}x\n", "policy.py": f"{HEAD}{model}\n"})
    status, output = run(tmp_path, "--base", "HEAD~1")
    assert "c: PROVED" in output
    assert "c: MODEL NOT COMPARED" in output
    assert f"The base version does not run here: {CHANGED}policy.py. " in output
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
    assert f"{CHANGED}policy.py. " in output
    assert "SAME RESULTS" not in output
    assert status == 2


def test_the_output_is_in_the_project(tmp_path: Path) -> None:
    """The output of py-fv and of the project itself is not a change."""
    write(tmp_path, {**FILES, "impl.py": f"print('hello')\n\n{HEAD}x\n", "policy.py": f"{HEAD}x\n"})
    command = f"{sys.executable} -B -m pyfv.cli . > output.txt 2>&1"
    assert os.waitstatus_to_exitcode(os.system(f"cd {tmp_path} && {command}")) == 0
    assert (tmp_path / "output.txt").read_text() == "hello\nc: PROVED (1/1 goals)\n"
