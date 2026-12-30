import importlib
import itertools
import shutil
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from projects import BILLING, DEFECT, failed_report, git

from pyfv import Report, Untranslatable
from pyfv.proving import decide, translation_of

EXAMPLES = Path(__file__).parent.parent / "examples"
type MakeModule = Callable[[str], ModuleType]
_numbers = itertools.count()


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption("--part", default="1/1", help="run a part of the tests, for example 2/3")


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Each test is in exactly one part."""
    part, count = map(int, config.getoption("part").split("/"))
    assert 1 <= part <= count
    items[:] = items[part - 1 :: count]


@pytest.fixture(autouse=True)
def no_shared_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test and no proof may use the z3 state that all threads share."""
    monkeypatch.setattr("z3.z3.main_ctx", lambda: pytest.fail("a term is in the shared state"))


@pytest.fixture
def make_module(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> MakeModule:
    """Import source text as a new module."""
    monkeypatch.syspath_prepend(str(tmp_path))

    def make(source: str) -> ModuleType:
        name = f"generated_{next(_numbers)}"
        (tmp_path / f"{name}.py").write_text(source, encoding="utf-8")
        importlib.invalidate_caches()
        return importlib.import_module(name)

    return make


@pytest.fixture
def project(tmp_path: Path) -> Path:
    folder = tmp_path / "repository/examples"
    shutil.copytree(EXAMPLES, folder, ignore=shutil.ignore_patterns("__pycache__"))
    for command in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "base"]):
        git(folder, *command)
    return folder


@pytest.fixture
def failed(project: Path) -> Path:
    """The project with the billing defect. Next to it is the report."""
    DEFECT(project)
    failed_report(project, *BILLING)
    return project


def prove_alone(function: Callable[..., Any], rules: Callable[..., bool] | None = None) -> Report:
    """Prove the goals of one function: its types, its asserts and its rules.

    `prove` rejects a function that is its own model.
    """
    try:
        translation = translation_of(function, function, rules)
    except Untranslatable as error:
        return Report((), str(error))
    return decide(replace(translation, depends_on_code=None))
