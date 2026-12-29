"""Generated tests: run both functions with many inputs. They are never a proof."""

import hashlib
import json
import random
import subprocess
import sys
import xml.etree.ElementTree
from collections.abc import Sequence
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from projects import BILLING, CASE, DEFECT, edit, pyfv, report_of, write_case

from pyfv import gate, testing
from pyfv.config import own_parts, read_cases, without
from pyfv.gate import Action, Evidence, Facts, Obligation, Reason
from pyfv.generator import (
    LONGEST,
    SPACES,
    GeneratorError,
    Plan,
    Row,
    edges_of,
    generate,
    is_possible,
    smaller,
    weight,
)
from pyfv.inputs import Input, read_inputs
from pyfv.replay import TrialError, run_trial
from pyfv.reporting import generated_as_json
from pyfv.snapshot import Tree
from pyfv.testing import GeneratedRun, run_tests
from pyfv.trial import Trial
from pyfv.witness import Argument, Parameter, arguments_in

WAY = "positional_or_keyword"
DIGEST = "0d2c45fe23827918ff4d210a214bdd2033d87fcca26209997566a136d7e9eefa"
SMALL = Plan(samples=50, max_attempts=500)
TYPES = """from dataclasses import dataclass
from typing import Annotated, Literal
from annotated_types import Ge, Gt, Le, Lt

type Points = Annotated[int, Ge(0), Le(100)]
"""

# A label without the spaces around it. The model does not use the text methods of Python.
LABEL = """def f(text: str) -> str:
    start, end = 0, len(text)
    while start < end and text[start] == " ":
        start += 1
    while end > start and text[end - 1] == " ":
        end -= 1
    return text[start:end]
"""
STRIP = "def f(text: str) -> str:\n    return text.strip({})\n"

# A score with a bonus and a maximum. The code uses `sorted`, which the proof does not support.
SCORE = """def f(base: Points, bonus: Points, is_member: bool) -> Points:
    total = base + bonus if is_member else base
    return total if total < 100 else 100
"""
SORTED = """def f(base: Points, bonus: Points, is_member: bool) -> Points:
    return sorted([0, base + bonus * is_member, 100])[1]
"""


def tree_of(project: Path) -> Tree:
    return Tree(project, project, frozenset(), (str(project), *sys.path), project)


def run_case(folder: Path, code: str, model: str, plan: Plan = SMALL, **saved: Any) -> GeneratedRun:
    return run_tests(tree_of(write_case(folder, code, model)), CASE, plan, **saved)


def number(name: str = "x", **limits: int) -> Parameter:
    return Parameter(name, "", WAY, "int", tuple(limits.items()))


def text(name: str = "text", *choices: str) -> Parameter:
    return Parameter(name, "", WAY, "str", choices=choices)


def values_in(rows: Sequence[Row]) -> list[tuple[object, ...]]:
    return [tuple(argument.value for argument in row) for row in rows]


def row_with(**values: Any) -> Row:
    return tuple(Argument(name, WAY, value) for name, value in values.items())


# --- The inputs ------------------------------------------------------------------------------


def test_the_same_seed_gives_the_same_inputs() -> None:
    """The versions of Python in CI must agree. A change here needs a new `VERSION`."""
    flag = Parameter("flag", "", WAY, "bool")
    parameters = (number(ge=0), number("y"), number("z", gt=-5, lt=5_000), flag, text())
    sample = generate(parameters, Plan())
    content = json.dumps(values_in(sample.rows)).encode()
    assert hashlib.sha256(content).hexdigest() == DIGEST
    assert sample == generate(parameters, Plan())
    assert sample.rows != generate(parameters, Plan(seed=43)).rows


def test_edges_come_first_and_change_one_value() -> None:
    parameters = (number(ge=3, lt=1_000_000), number("y"))
    sample = generate(parameters, Plan(samples=10))
    assert values_in(sample.rows)[: sample.edges] == [
        *[(3, 0), (4, 0), (999_998, 0), (999_999, 0)],
        *[(3, 1), (3, -1)],
    ]
    assert (len(sample.rows), sample.size, sample.has_all) == (10, None, False)
    alone = generate((number(ge=3),), Plan(samples=1, max_attempts=1))
    assert (values_in(alone.rows), alone.attempts) == ([(3,), (4,)], 0), "all edges always run"


@pytest.mark.parametrize(
    "parameters",
    [
        (number(), number("y", ge=10), number("z", le=-10), number("n", gt=5, le=2_000)),
        (text(), text("other")),
        (text("size", "S", "M"), number()),
        tuple(number(f"x{n}", ge=n) for n in range(12)),
        tuple(number(f"x{n}", ge=0, le=100) for n in range(12)),
    ],
)
def test_all_inputs_are_different_and_possible(parameters: tuple[Parameter, ...]) -> None:
    sample = generate(parameters, Plan())
    assert len({*sample.rows}) == len(sample.rows) == 1_000
    assert all(
        is_possible(a.value, p) for row in sample.rows for a, p in zip(row, parameters, strict=True)
    )
    new = 1_000 - sample.edges
    assert sample.attempts == new + sample.rejected + sample.duplicates < 10_000


def test_equal_and_near_values_of_two_parameters() -> None:
    """Many functions compare two of their values."""
    rows = values_in(generate((number(ge=0), number("y", ge=0)), Plan()).rows)
    large = [(x, y) for x, y in rows if isinstance(x, int) and isinstance(y, int) and x > 1_000]
    assert {-1, 0, 1} <= {x - y for x, y in large}
    rows = values_in(generate((text(), text("other")), Plan()).rows)
    assert any(x == y and x not in edges_of(text()) for x, y in rows)


def test_a_small_domain_runs_completely() -> None:
    parameters = (Parameter("x", "", WAY, "bool"), text("size", "S", "M"), number(gt=0, lt=3))
    sample = generate(parameters, Plan(samples=6))
    assert (len({*sample.rows}), sample.size, sample.has_all) == (8, 8, True)
    assert sample.attempts == 0
    sample = generate((number(ge=0, le=1_000),), Plan())  # only a little larger than the target
    assert (len(sample.rows), sample.has_all) == (1_001, True)
    sample = generate((), Plan())
    assert (sample.rows, sample.size) == (((),), 1), "a function without parameters has one input"


@pytest.mark.parametrize("limits", [{"ge": 5, "le": 3}, {"gt": 0, "lt": 1}, {"gt": 10**640 - 1}])
def test_an_impossible_domain(limits: dict[str, int]) -> None:
    with pytest.raises(GeneratorError, match="no value is possible for y"):
        generate((number(), number("y", **limits)), Plan())


def test_the_characters_of_a_text() -> None:
    """`docs/TESTS.md` describes them."""
    found = [argument.value for [argument] in generate((text(),), Plan()).rows]
    texts = [value for value in found if isinstance(value, str)]
    assert {len(value) for value in texts} == {*range(LONGEST + 1)}
    characters = {*"".join(texts)}
    assert {*SPACES} <= characters
    assert {*map(chr, range(0x20, 0x7F))} <= characters
    assert any(ord(character) > 0xFFFF for character in characters)
    assert "".join(texts).encode(), "no part of a character"
    assert {c for c in map(chr, range(0x110000)) if c.isspace()} <= {*SPACES}


@pytest.mark.parametrize(
    "wrong",
    [
        {"samples": 0},
        {"samples": True},
        {"samples": 1.0},
        {"seed": -1},
        {"seconds": 0},
        {"max_attempts": 999},
    ],
)
def test_a_wrong_plan(wrong: dict[str, Any]) -> None:
    with pytest.raises(GeneratorError):
        Plan(**wrong)


def test_a_simpler_input() -> None:
    parameters = (number(ge=5), text(), text("size", "S", "M"), Parameter("b", "", WAY, "bool"))
    row, source = row_with(x=123_456, text="x \u3000", size="M", b=True), random.Random(1)
    while rows := smaller(row, parameters):
        for new in rows:
            assert weight(new, parameters) < weight(row, parameters)
            assert all(is_possible(a.value, p) for a, p in zip(new, parameters, strict=True))
            assert sum(a != b for a, b in zip(new, row, strict=True)) == 1
        row = source.choice(rows)
    assert row == row_with(x=5, text="", size="S", b=False)


# --- The results -----------------------------------------------------------------------------


def test_the_billing_example(project: Path) -> None:
    """The regression, the complete plan and the proof must all pass after a repair."""
    DEFECT(project)
    (project.parent / "report.json").write_text(json.dumps(report_of(project, *BILLING)))
    report = report_of(project, *BILLING, "--replay", "report.json", "--save", "saved")
    cases = read_cases(project)
    saved = read_inputs(project.parent / "saved", "billing", cases).inputs
    specification = report["subjects"][0]["fingerprints"]["specification"]

    def run_billing() -> GeneratedRun:
        return run_tests(tree_of(project), cases["billing"], Plan(), saved, specification)

    failed = run_billing()
    assert (failed.outcomes, failed.replay, failed.regressions) == (("MISMATCH",), "confirmed", 1)
    assert failed.findings[0].arguments == row_with(price=2, paid=1)

    edit(project / "shop/billing.py", "price if", "price - paid if")
    passed = run_billing()
    assert (passed.outcomes, passed.replay, passed.regressions) == (("TESTED",), "none", 1)
    assert passed.sample is not None
    assert len(passed.sample.rows) == 1_000, "a regression does not count for the plan"
    assert "billing: PROVED" in pyfv(project, *BILLING).stdout


def test_code_that_the_proof_does_not_support(tmp_path: Path) -> None:
    project = write_case(tmp_path / "label", STRIP.format('" "'), LABEL)
    assert "f: NOT TRANSLATABLE" in pyfv(project).stdout
    assert run_tests(tree_of(project), CASE).outcomes == ("TESTED",)

    wrong = run_case(tmp_path / "label", STRIP.format(""), LABEL)  # it also removes a tabulator
    [finding] = wrong.findings
    assert (wrong.outcomes, wrong.replay) == (("MISMATCH",), "confirmed")
    [argument] = finding.arguments or ()
    assert isinstance(argument.value, str)
    assert (len(argument.value), argument.value in SPACES) == (1, True)
    assert finding.original == row_with(text="\ta\n")

    assert run_case(tmp_path / "score", TYPES + SORTED, TYPES + SCORE).outcomes == ("TESTED",)
    code = TYPES + SORTED.replace("100])", "101])")
    [finding] = run_case(tmp_path / "score", code, TYPES + SCORE).findings
    base, bonus, is_member = (argument.value for argument in finding.arguments or ())
    assert type(base) is int and type(bonus) is int
    assert (base + bonus, is_member) == (101, True)


def test_a_run_again_from_the_data_of_a_failure(tmp_path: Path) -> None:
    """The report has the exact input. The seed is not necessary, and not sufficient."""
    wrong = run_case(tmp_path / "project", STRIP.format(""), LABEL)
    [finding] = json.loads(json.dumps(generated_as_json(wrong)))["findings"]
    row = arguments_in(finding["arguments"])
    given = Input("saved.json", "f", None, None, CASE, row, expected=finding["model"])
    plan = Plan(samples=1, max_attempts=1, seed=7)
    again = run_case(tmp_path / "project", STRIP.format(""), LABEL, plan, saved=[given])
    assert (again.outcomes, again.findings[0].arguments) == (("MISMATCH",), row)
    again = run_case(tmp_path / "project", STRIP.format('" "'), LABEL, plan, saved=[given])
    assert (again.outcomes, again.regressions) == (("TESTED",), 1)


def test_a_difference_only_for_the_last_input(tmp_path: Path) -> None:
    model = "def f(x: int) -> int:\n    return x\n"
    rows = generate((number(),), SMALL).rows
    [last] = rows[-1]
    code = f"def f(x: int) -> int:\n    return x if x != {last.value} else 0\n"
    found = run_case(tmp_path / "project", code, model)
    assert (found.outcomes, found.replay) == (("MISMATCH",), "confirmed")
    assert found.findings[0].arguments == (last,)
    assert found.findings[0].original is None


def test_a_large_failing_number_becomes_small(tmp_path: Path) -> None:
    model = "def f(x: int, y: int) -> int:\n    return x\n"
    code = "def f(x: int, y: int) -> int:\n    return x if x < 123_457 or y > -9 else 0\n"
    [finding] = run_case(tmp_path / "project", code, model, Plan()).findings
    assert finding.arguments == row_with(x=123_457, y=-9)
    assert finding.original not in (None, finding.arguments)


NUMBER = "def f(x: int) -> int:\n    "
FLAG = "def f(x: bool) -> int:\n    "
COUNTER = "from itertools import count\nnext_one = count().__next__\n"


@pytest.mark.parametrize(
    ("code", "model", "outcome", "replay", "reason"),
    [
        (FLAG + "return x", FLAG + "return int(x)", "MISMATCH", "confirmed", "returns False"),
        (NUMBER + "return x", NUMBER + "return x / 1", "MODEL_ERROR", "none", "the type float"),
        (NUMBER + "return 1 // x", NUMBER + "return x", "MISMATCH", "confirmed", "raises Zero"),
        (NUMBER + "return x", NUMBER + "return x // x * x", "MODEL_ERROR", "none", "raises Zero"),
        # The same error on both sides is also not a normal result.
        (NUMBER + "return 1 // x", NUMBER + "return 1 // x", "MODEL_ERROR", "none", "raises"),
        # Only one run of the two is correct, because they have a different order.
        (
            COUNTER + NUMBER + "return x + (next_one() == 7)",
            NUMBER + "return x",
            "MISMATCH",
            "unstable",
            "the code returns",
        ),
        (
            NUMBER + "return x",
            COUNTER + NUMBER + "return x + (next_one() == 7)",
            "MISMATCH",
            "unstable",
            "the model returns",
        ),
        # Alone, the code returns the same wrong value as in the first run, but not in the second.
        (
            COUNTER + NUMBER + "n = next_one()\n    return x if x != 1 else 7 + (n > 9)",
            NUMBER + "return x",
            "MISMATCH",
            "unstable",
            "the code returns 7, and then it returns 8",
        ),
        # The first difference is always the same, but another result is not.
        (
            COUNTER + NUMBER + "n = next_one()\n    return x + (n == 7) if x else 5",
            NUMBER + "return x",
            "MISMATCH",
            "unstable",
            "and then it returns",
        ),
        # Alone, the code returns another wrong value than after many calls.
        (
            COUNTER + NUMBER + "n = next_one()\n    return x if x != 1 else 7 + (n > 0)",
            NUMBER + "return x",
            "MISMATCH",
            "unstable",
            "the code returns",
        ),
    ],
)
def test_what_the_functions_do(
    tmp_path: Path, code: str, model: str, outcome: str, replay: str, reason: str
) -> None:
    found = run_case(tmp_path / "project", code, model)
    assert (found.outcomes, found.replay) == ((outcome,), replay)
    assert reason in found.findings[0].reason
    assert found.findings[0].arguments is not None


def test_two_different_defects(tmp_path: Path) -> None:
    """A simpler input must show the first defect, and not another one."""
    code = 'def f(text: str) -> str:\n    assert text != " a "\n    return text.replace("\\0", "")'
    found = run_case(tmp_path / "project", code, "def f(text: str) -> str:\n    return text")
    assert (found.outcomes, found.replay) == (("MISMATCH",), "confirmed")
    assert found.findings[0].arguments == row_with(text=" a ")
    assert found.findings[0].reason.endswith("the code raises AssertionError")


def test_all_processes_have_one_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [100.0]
    monkeypatch.setattr("time.monotonic", lambda: now[0])
    left = testing.clock(30)
    now[0] += 28.5
    assert left() == 2
    now[0] += 1.5
    with pytest.raises(TrialError, match="the time of 30 seconds is over"):
        left()


def test_a_model_outside_of_its_own_type(tmp_path: Path) -> None:
    """The code agrees with it, but both results are wrong."""
    function = TYPES + "def f(x: Points) -> Points:\n    return x + 1\n"
    found = run_case(tmp_path / "project", function, function)
    assert found.outcomes == ("MODEL_ERROR",)
    assert "the result is outside of the limits" in found.findings[0].reason
    function = TYPES + 'def f(x: bool) -> Literal["a"]:\n    return "a" if x else "b"\n'
    found = run_case(tmp_path / "project", function, function)
    assert "the result is not one of the texts" in found.findings[0].reason


def test_each_reason_stays(tmp_path: Path) -> None:
    head = TYPES + "def f(x: Annotated[int, Ge(0), Lt(1_000)]) -> int:\n    "
    code, model = head + "return 0 if x == 1 else x", head + "return x // (x - 998) * 0 + x"
    found = run_case(tmp_path / "project", code, model, Plan(samples=99, max_attempts=99))
    assert {*found.outcomes} == {"MISMATCH", "MODEL_ERROR", "EXHAUSTED"}
    assert found.sample is not None
    assert len(found.sample.rows) < 99


# --- The modules that a function can use -----------------------------------------------------

TEXT = "def f(text: str) -> str:\n    return "
QUOTED = f"from urllib.parse import quote\n{TEXT}quote(text)"


@pytest.mark.parametrize(
    ("code", "outcome", "reason"),
    [
        (f"import urllib\n{TEXT}urllib.parse.quote(text)", "MISMATCH", "the code raises Attri"),
        (
            f"def g(text):\n    import urllib\n    return urllib.parse.quote(text)\n{TEXT}g(text)",
            "MISMATCH",
            "the code raises AttributeError",
        ),
        (
            f"import urllib\nquote = urllib.parse.quote\n{TEXT}quote(text)",
            "ERROR",
            "the code: Cannot import implementation without py-fv: AttributeError",
        ),
    ],
)
def test_a_missing_import(tmp_path: Path, code: str, outcome: str, reason: str) -> None:
    """py-fv itself loads `urllib.parse`, and the model does it too. The code must do it itself."""
    found = run_case(tmp_path / "project", code, QUOTED)
    assert found.outcomes == (outcome,)
    assert reason in found.findings[0].reason


@pytest.mark.parametrize(
    "start",
    [
        "import urllib.parse",
        "import urllib, urllib.request",  # it loads `urllib.parse` too
        "import typing, urllib.parse\nimport collections\ncollections.abc.Mapping",
        "import inspect, urllib.parse\nimport importlib\nimportlib.machinery.ModuleSpec",
    ],
)
def test_an_import_in_another_module(tmp_path: Path, start: str) -> None:
    """The module that the code needs is there, because another `import` loads it."""
    code = f"{start}\n{TEXT}urllib.parse.quote(text)"
    assert run_case(tmp_path / "project", code, QUOTED).outcomes == ("TESTED",)


def test_a_module_that_looks_for_a_part(tmp_path: Path) -> None:
    """In production, `urllib` has no attribute `parse` here. So the import finds nothing."""
    start = 'import urllib\nparse = getattr(urllib, "parse", None)\n'
    code = f"{start}{TEXT}'found' if parse else text"
    found = run_case(tmp_path / "project", code, f"{TEXT}text")
    assert found.outcomes == ("TESTED",)


def test_an_import_that_only_ends_with_pyfv(tmp_path: Path) -> None:
    code = "import sys, time\nif 'pyfv' not in sys.modules:\n    time.sleep(20)\n"
    found = run_case(tmp_path, f"{code}{TEXT}text", f"{TEXT}text", Plan(samples=5, seconds=3))
    assert found.outcomes == ("ERROR",)
    assert found.findings[0].reason.startswith("the code: no import after")


def test_a_file_that_hides_a_module_of_pyfv(tmp_path: Path) -> None:
    """Each process looks for such a file, because py-fv has already loaded its own module."""
    tree = tree_of(write_case(tmp_path, f"{TEXT}text", f"{TEXT}text"))
    (tmp_path / "tomllib.py").write_text("")
    reason = "These files hide an installed module: tomllib.py"
    [finding] = run_tests(tree, CASE, SMALL).findings
    assert finding.reason == reason
    with pytest.raises(TrialError, match=reason):
        run_trial(Trial("1", tree, CASE.code, (), {}, 20, frozenset()), show=False)


def printed(program: str) -> list[str]:
    command = [sys.executable, "-P", "-B", "-c", f"import sys\n{program}\nprint(*names)"]
    return subprocess.run(command, check=True, capture_output=True, text=True).stdout.split()


@pytest.mark.parametrize("package", ["collections", "email", "importlib", "json", "xml"])
def test_a_function_sees_the_same_parts_as_without_pyfv(package: str) -> None:
    clean = printed(f"import {package}\nnames = sys.modules")
    hide = "import pyfv.trial\nfrom pyfv.config import own_parts, without\n"
    hide += f"block = without(own_parts(frozenset({clean})))\nblock.__enter__()\n"
    parts = f"names = [n for n in dir({package}) if type(getattr({package}, n)) is type(sys)]\n"
    parts += f"names += [n for n in sys.modules if n.startswith('{package}.')]"
    parts = f"import {package}\n{parts}"
    assert sorted(printed(hide + parts)) == sorted(printed(parts))


def test_pyfv_gets_its_own_modules_back(monkeypatch: pytest.MonkeyPatch) -> None:
    """A new `import` for its next check could run a hook of the project."""
    first, second = xml.etree.ElementTree, xml.etree
    parts = own_parts(frozenset(sys.modules) - {"xml.etree", "xml.etree.ElementTree"})
    assert parts == {"xml.etree": second, "xml.etree.ElementTree": first}
    with pytest.raises(ZeroDivisionError), without(parts):
        assert not hasattr(xml, "etree")
        assert not parts.keys() & sys.modules.keys()
        raise ZeroDivisionError
    assert (xml.etree, xml.etree.ElementTree) == (second, first)
    assert sys.modules["xml.etree.ElementTree"] is first
    made = ModuleType("xml.etree")  # the project loads it in the block, and then it stays
    monkeypatch.setitem(sys.modules, "xml.etree", second)
    monkeypatch.setattr(xml, "etree", second)
    with without(parts):
        sys.modules["xml.etree"] = made
        setattr(xml, "etree", made)  # noqa: B010 (mypy knows the type of this module)
    assert (sys.modules["xml.etree"], vars(xml)["etree"]) == (made, made)
    with without(parts):
        assert (sys.modules["xml.etree"], vars(xml)["etree"]) == (made, made)


# --- A run that is not complete --------------------------------------------------------------


@pytest.mark.parametrize(
    ("code", "model", "reason"),
    [
        (NUMBER + "while x == 1: pass", NUMBER + "return x", "the code: no answer after"),
        (NUMBER + "__import__('os')._exit(0)", NUMBER + "return x", "the code: its process stops"),
        (NUMBER + "return x", NUMBER.replace("x", "y") + "return y", "different signatures"),
        # The code cannot make the domain smaller, because then nobody tests the other inputs.
        (
            TYPES + "def f(x: Points) -> int:\n    return x\n",
            NUMBER + "return x",
            "x has another type or another kind",
        ),
        (NUMBER.replace("int)", "float)") + "return x",) * 2 + ("this name is not supported",),
        (
            TYPES + "def f(x: Annotated[int, Ge(3), Lt(3)]) -> int:\n    return x\n",
            TYPES + "def f(x: Annotated[int, Ge(3), Lt(3)]) -> int:\n    return x\n",
            "no value is possible for x",
        ),
        (NUMBER + "return x", "import other\n" + NUMBER + "return x", "Cannot import reference"),
        # Nothing compares a function that both sides use. Here it also runs during the import.
        (
            "from reference import double\n" + NUMBER + "return double(x)",
            "def double(x: int) -> int:\n    return 3 * x\n\n\nTWO = double(1)\n"
            + NUMBER
            + "return double(x)",
            "both functions use double in reference.py",
        ),
        (
            NUMBER + "return x",
            "import implementation\n" + NUMBER + "return implementation.f(x)",
            "it uses the other function",
        ),
    ],
)
def test_a_run_without_a_conclusion(tmp_path: Path, code: str, model: str, reason: str) -> None:
    found = run_case(tmp_path / "project", code, model, Plan(samples=50, seconds=3))
    assert (found.outcomes, found.sample, found.regressions) == (("ERROR",), None, 0)
    assert reason in found.findings[0].reason


def test_types_that_both_sides_use(tmp_path: Path) -> None:
    """Shared types and constants are permitted, but no shared function."""
    head = "from dataclasses import dataclass\n\n\n@dataclass(frozen=True)\nclass Price:\n"
    shared = head + "    cents: int\n"
    check = "\n    def __post_init__(self) -> None:\n        assert self.cents >= 0\n"
    (tmp_path / "project").mkdir()
    (tmp_path / "project/tools.py").write_text("class Rate:\n    ONE = 1\n")
    function = "from shared import Price\n" + NUMBER
    function += "import tools\n    return Price(abs(x) + tools.Rate.ONE).cents\n"  # not at the top
    for text, outcome in ((shared, "TESTED"), (shared + check, "ERROR")):
        (tmp_path / "project/shared.py").write_text(text)
        assert run_case(tmp_path / "project", function, function).outcomes == (outcome,)
    # But the function itself can have only values that every process can compare exactly.
    function = "from shared import Price\ndef f(x: Price) -> int:\n    return x.cents\n"
    found = run_case(tmp_path / "project", function, function)
    assert "do not support the type of x yet" in found.findings[0].reason


def test_the_rules_of_a_case(project: Path) -> None:
    found = run_tests(tree_of(project), read_cases(project)["job"])
    assert (found.outcomes, "cannot check the rules" in found.findings[0].reason) == (
        ("ERROR",),
        True,
    )


def test_saved_inputs_that_cannot_run(tmp_path: Path) -> None:
    """py-fv never ignores a saved input."""
    function = TYPES + "def f(x: Points) -> int:\n    return x\n"
    one = {"returned": {"type": "int", "value": "1"}}
    for given, outcome, reason in (
        (Input("a", "f", "0" * 64, None, CASE, row_with(x=1)), "ERROR", "a: the model, a rule"),
        (Input("a", "f", None, None, CASE, None, "it is open"), "ERROR", "a: it is open"),
        (Input("a", "f", None, None, CASE, row_with(x=101)), "ERROR", "a: x is outside"),
        (Input("a", "f", None, None, CASE, row_with(x=True)), "ERROR", "a: x has another type"),
        (
            Input("a", "f", None, None, CASE, row_with(x=2), expected=one),
            "MODEL_ERROR",
            "the model returns 2, but in a it returns 1",
        ),
    ):
        found = run_case(tmp_path / "project", function, function, saved=[given])
        assert found.outcomes == (outcome,)
        assert found.findings[0].reason.startswith(reason)
    two = {"returned": {"type": "int", "value": "2"}}
    for first, second in ((one, two), (two, one)):  # two files about the same input
        same = [
            Input(name, "f", None, None, CASE, row_with(x=2), expected=result)
            for name, result in (("a", first), ("b", second))
        ]
        found = run_case(tmp_path / "project", function, function, saved=same)
        assert found.outcomes == ("MODEL_ERROR",)


def test_a_smaller_input_that_never_ends(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Then the original input stays."""
    monkeypatch.setattr(testing, "SEARCH_SECONDS", 1)
    rows = generate((number(),), SMALL).rows
    known = {argument.value for [argument] in rows}
    code = f"{NUMBER}while x not in {known}: pass\n    return x if x < 1_000_000 else 0"
    found = run_case(tmp_path / "project", code, NUMBER + "return x")
    assert (found.outcomes, found.replay) == (("MISMATCH",), "confirmed")
    [argument] = found.findings[0].arguments or ()
    assert argument.value == min(x for x in known if isinstance(x, int) and x >= 1_000_000)


# --- The gate --------------------------------------------------------------------------------


def decision(found: GeneratedRun, proof: str | None = None) -> gate.Decision:
    here = Obligation(".", "case", "f", "test")
    evidence = [Evidence(here, found.outcomes)]
    if proof:
        evidence.append(Evidence(Obligation(".", "case", "f", "prove"), (proof,)))
    plan = [item.obligation for item in evidence]
    return gate.decide(Facts(plan, evidence, "valid", "unchanged", "none", found.replay))


def test_a_difference_against_a_proof(tmp_path: Path) -> None:
    """One of the two results is wrong. So nobody may repair the code now."""
    model = NUMBER + "return x"
    found = run_case(tmp_path / "project", NUMBER + "return x if x < 9 else 0", model)
    assert decision(found).action is Action.REPAIR
    against = decision(found, "PROVED")
    assert (against.exit_code, against.action) == (1, Action.INVESTIGATE)
    assert against.findings[0].reason is Reason.CONTRADICTION
    passed = run_case(tmp_path / "project", model, model)
    assert decision(passed, "PROVED").action is Action.ELIGIBLE
    assert decision(passed, "REFUTED").action is not Action.ELIGIBLE, "a test is not a proof"


@pytest.mark.parametrize("outcome", ["MISMATCH", "MODEL_ERROR", "EXHAUSTED", "ERROR"])
@pytest.mark.parametrize("replay", ["none", "confirmed", "unstable"])
def test_only_a_complete_run_can_pass(outcome: str, replay: str) -> None:
    found = GeneratedRun(Plan(), (testing.Finding(outcome, ""),), replay=replay)
    assert found.outcomes == (outcome,)
    assert decision(found).action is not Action.ELIGIBLE
    assert GeneratedRun(Plan(), ()).outcomes == ("ERROR",), "nothing ran"
