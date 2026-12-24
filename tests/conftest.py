import importlib
import itertools
from collections.abc import Callable
from pathlib import Path
from types import ModuleType

import pytest

EXAMPLES = Path(__file__).parent.parent / "examples"
type MakeModule = Callable[[str], ModuleType]
_numbers = itertools.count()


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
