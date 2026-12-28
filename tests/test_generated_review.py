"""Examples from the review of the generated tests. Each one gave a wrong result."""

import json
import sys
import time
from pathlib import Path

import pytest
from projects import CASE
from test_generated import NUMBER, TYPES, decision, row_with, run_case

from pyfv import replay, testing
from pyfv.gate import Action
from pyfv.generator import Plan
from pyfv.inputs import Input
from pyfv.replay import Calls, TrialError
from pyfv.testing import as_data

ONE = Plan(samples=1)
SHARED = "def twice(x):\n    return 2 * x\n\n\ncalc = None\n"


# --- Both functions must be independent ------------------------------------------------------


@pytest.mark.parametrize("name", ["twice", "__post_init__", "__annotate__"])
def test_a_shared_function_with_two_names(tmp_path: Path, name: str) -> None:
    (tmp_path / "shared.py").write_text(SHARED.replace("twice", name))
    (tmp_path / "alias.py").symlink_to("shared.py")
    model = f"import shared\n{NUMBER}return shared.{name}(x)"
    for code in (model, model.replace("shared", "alias")):
        found = run_case(tmp_path, code, model, ONE)
        assert found.outcomes == ("ERROR",)
        assert found.findings[0].reason.startswith(f"both functions use {name} in shared.py")


def test_two_functions_in_one_line(tmp_path: Path) -> None:
    """They have the same name and the same line, but they are different."""
    (tmp_path / "tools.py").write_text("left, right = (lambda n: n + n), (lambda n: 2 * n)\n")
    function = "import tools\n" + NUMBER + "return tools.{}(x)"
    found = run_case(tmp_path, function.format("left"), function.format("right"), ONE)
    assert found.outcomes == ("TESTED",)


@pytest.mark.parametrize("condition", ["shared.calc", "not shared.calc"])
def test_a_shared_function_only_in_one_run(tmp_path: Path, condition: str) -> None:
    """In the second one, the import of the code changes which function the model calls."""
    (tmp_path / "shared.py").write_text(SHARED)
    code = "import shared\nshared.calc = shared.twice\n" + NUMBER + "return shared.twice(x)"
    model = "import shared\n" + NUMBER + f"return shared.twice(x) if {condition} else x + x"
    found = run_case(tmp_path, code, model, ONE)
    assert (found.outcomes, found.sample) == (("ERROR",), None)


def test_each_side_uses_the_function_in_another_run() -> None:
    known, nothing = {"1:2:3": "g in a.py"}, dict[str, str]()
    for first, second in (
        ((known, nothing), (nothing, known)),
        ((nothing, known), (known, nothing)),
    ):
        calls = Calls()
        calls.add(*first)
        with pytest.raises(TrialError, match="both functions use g in a.py"):
            calls.add(*second)


@pytest.mark.parametrize("is_saved", [False, True])
def test_a_shared_function_only_for_a_smaller_input(tmp_path: Path, is_saved: bool) -> None:
    (tmp_path / "shared.py").write_text(SHARED)
    head = "from shared import twice\n" + NUMBER
    code = head + "return twice(x) + 1 if x == 3 else x + (x >= 3)"
    model = head + "return twice(x) if x == 3 else x"
    saved = [Input("a", "f", None, None, CASE, row_with(x=3))] if is_saved else []
    found = run_case(tmp_path, code, model, Plan(samples=4), saved=saved)
    assert found.outcomes == (("ERROR",) if is_saved else ("ERROR", "MISMATCH"))
    assert decision(found).action is Action.HOLD


def test_a_shared_function_that_also_runs_during_the_import(tmp_path: Path) -> None:
    """For the smaller input 2, the results are equal. So only the search sees the function."""
    (tmp_path / "shared.py").write_text(SHARED)
    head = "from shared import twice\nTWO = twice(1)\n" + NUMBER
    code = head + "return twice(x) if x == 2 else x + (x >= 3)"
    model = head + "return twice(x) if x == 2 else x"
    found = run_case(tmp_path, code, model, Plan(samples=4))
    assert found.outcomes == ("ERROR", "MISMATCH")


# --- Each run is evidence --------------------------------------------------------------------


@pytest.mark.parametrize("is_saved", [False, True])
def test_a_model_error_only_for_a_smaller_input(tmp_path: Path, is_saved: bool) -> None:
    model = NUMBER + "return x if x != 2 else 1 // 0"
    saved = [Input("a", "f", None, None, CASE, row_with(x=2))] if is_saved else []
    plan = Plan(samples=4)
    found = run_case(tmp_path, NUMBER + "return x + (x >= 3)", model, plan, saved=saved)
    results = {finding.outcome: finding for finding in found.findings}
    assert results.keys() == {"MISMATCH", "MODEL_ERROR"}
    assert results["MISMATCH"].arguments == row_with(x=3)
    assert results["MODEL_ERROR"].arguments == row_with(x=2)
    assert decision(found).action is Action.INVESTIGATE


def test_a_smaller_input_that_stops_the_process(tmp_path: Path) -> None:
    code = "import os\n" + NUMBER + "return x + (x >= 3) if x != 2 else os._exit(1)"
    found = run_case(tmp_path, code, NUMBER + "return x", Plan(samples=4))
    assert found.outcomes == ("ERROR", "MISMATCH")
    assert decision(found).action is Action.HOLD


def test_an_input_that_stops_the_process_only_alone(tmp_path: Path) -> None:
    code = "import os\n\nknown = []\n\n\n" + NUMBER + "known.append(x)\n"
    code += "    return x + (x >= 3) if known != [3] else os._exit(1)"
    found = run_case(tmp_path, code, NUMBER + "return x", Plan(samples=4))
    assert (found.outcomes, found.replay) == (("ERROR", "MISMATCH"), "unavailable")
    results = {finding.outcome: finding for finding in found.findings}
    assert results["ERROR"].arguments == row_with(x=3)
    assert results["MISMATCH"].arguments != row_with(x=3)


def test_an_answer_after_the_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A process gets complete seconds, so the last one can end too late."""
    now, late, run = time.monotonic, [0], replay.run_twice

    def run_too_long(*arguments: object) -> object:
        found = run(*arguments)  # type: ignore[arg-type]
        late[0] = 30
        return found

    monkeypatch.setattr("time.monotonic", lambda: now() + late[0])
    monkeypatch.setattr(testing, "run_twice", run_too_long)
    found = run_case(tmp_path, NUMBER + "return x", NUMBER + "return x", ONE)
    assert found.outcomes == ("ERROR",)
    assert found.findings[0].reason == "the time of 30 seconds is over"


# --- Values ----------------------------------------------------------------------------------


@pytest.mark.parametrize("types", ["(x: Literal[()]) -> int", "(x: bool) -> Literal[()]"])
def test_a_literal_without_a_value(tmp_path: Path, types: str) -> None:
    function = f"from typing import Literal\ndef f{types}:\n    return 1\n"
    found = run_case(tmp_path, function, function, ONE)
    assert found.outcomes == ("ERROR",)
    assert "`Literal[()]`: this type is not supported" in found.findings[0].reason


def test_a_literal_with_a_part_of_a_character(tmp_path: Path) -> None:
    """JSON would make another text from the two parts."""
    head = "from typing import Literal\ndef f(x: Literal['\\ud83d\\ude00']) -> int:\n    "
    found = run_case(tmp_path, head + "return len(x)", head + "return 1", ONE)
    assert found.outcomes == ("ERROR",)
    assert found.findings[0].reason == "the type of x contains a part of a character"


@pytest.mark.parametrize(
    ("result", "value", "outcome"),
    [
        ("int", "10**650", "TESTED"),
        ("int", "-(10**650)", "TESTED"),
        ("Points", "10**650", "MODEL_ERROR"),
        ("Annotated[int, Le(0)]", "-(10**650)", "TESTED"),
        ("Annotated[int, Ge(0)]", "-(10**650)", "MODEL_ERROR"),
    ],
)
def test_a_very_long_result(tmp_path: Path, result: str, value: str, outcome: str) -> None:
    """The checker cannot read it with this setting of Python."""
    function = f"{TYPES}def f(x: bool) -> {result}:\n    return {value}\n"
    before = sys.get_int_max_str_digits()
    sys.set_int_max_str_digits(640)
    try:
        found = run_case(tmp_path, function, function, ONE)
    finally:
        sys.set_int_max_str_digits(before)
    assert found.outcomes == (outcome,)


def test_a_very_large_domain(tmp_path: Path) -> None:
    """Python cannot write the number of its values."""
    names = ", ".join(f"x{n}: N" for n in range(8))
    function = f"{TYPES}type N = Annotated[int, Ge(0), Le(10**550)]\ndef f({names}) -> int:\n"
    found = run_case(tmp_path, function + "    return 0", function + "    return 0", ONE)
    assert found.outcomes == ("TESTED",)
    assert json.loads(json.dumps(as_data(found)))["sample"]["domain_size"] is None


def test_the_function_itself_has_limits(tmp_path: Path) -> None:
    """`docs/TESTS.md` has the complete list. A function that it calls has no such limits."""
    code = "from math import isqrt\n    return isqrt(abs(x))\n"
    model = "import math\n" + NUMBER + "return math.isqrt(abs(x))"
    found = run_case(tmp_path, NUMBER + code, model, ONE)
    assert found.findings[0].reason.endswith("this calls a local name")
    code = f"def helper(x):\n    {code}\n\n{NUMBER}return helper(x)"
    assert run_case(tmp_path, code, model, ONE).outcomes == ("TESTED",)
