"""Each test is a finding of the third review of `--replay`, or another form of the mistake."""

import copy
import importlib
import json
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator
from projects import (
    DOCS,
    SAVED,
    SAVED_SCHEMA,
    SCHEMA,
    Json,
    edit,
    failed_report,
    outcomes,
    pyfv,
    replayed,
    report_of,
    write_case,
)
from test_replay import CODE, HASH, MODEL, ONE, saved_input
from test_replay_review import F, replay, save
from test_replay_review_2 import PAIR, RETURNS_PAIR, goals_of, write

from pyfv import checker, evaluation, inputs
from pyfv.config import Case, read_cases
from pyfv.evaluation import EvaluationError, evaluate
from pyfv.inputs import InputError, check_reports, read_inputs
from pyfv.proving import NO_GOALS, Translation
from pyfv.schema import INPUT, REPORT, check_form
from pyfv.solve import Problem
from pyfv.strict_json import FormError
from pyfv.trial import is_from_source
from pyfv.witness import Argument, Parameter
from pyfv.worker import Identity, digest_of

type Place = tuple[str | int, ...]


# --- One change in a file ----------------------------------------------------------------------


RECORD = "from dataclasses import dataclass\n\n\n@dataclass(frozen=True)\n"
EMPTY = f'{RECORD}class Empty:\n    """The result."""\n'
CASES = """[tool.pyfv.cases]
f = { code = "implementation:f", model = "reference:f" }
g = { code = "implementation:g", model = "reference:f" }
other = { code = "implementation:f", model = "reference:f", rules = "reference:rules" }
empty = { code = "implementation:empty", model = "reference:empty" }
unknown = { code = "implementation:unknown", model = "reference:f" }
shared = { code = "implementation:shared", model = "reference:f" }
loop = { code = "implementation:loop", model = "reference:loop" }
"""
TRIVIAL = "from implementation import g\n\n\ndef model(x: int) -> int:\n    return g(x)\n"
REFERENCE = """from empty import Empty


def f(x: int) -> int:
    return helper(x)


def helper(x: int) -> int:
    return x


def rules(result: int) -> bool:
    return True


def empty(x: int) -> Empty:
    return Empty()


def loop(items: tuple[int, ...]) -> int:
    total = 0
    for item in items:
        total = total + item
    return total
"""
IMPLEMENTATION = """from empty import Empty
from reference import helper


def f(x: int) -> int:
    return helper(x) + 1 if x == 0 else x


def g(x: int) -> int:
    return x


def empty(x: int) -> Empty:
    return Empty()


def unknown(x: int) -> int:
    print(x)
    return x


def shared(x: int) -> int:
    return x


def loop(items: tuple[int, ...]) -> int:
    total = 0
    for item in items:
        total = total + item + item
    return total
"""


def project_with_all_verdicts(folder: Path) -> Path:
    """Make a project with each kind of verdict that a proof can give."""
    project = write_case(folder / "project", IMPLEMENTATION, REFERENCE)
    (project / "empty.py").write_text(EMPTY)
    (project / "pyproject.toml").write_text(CASES)
    (project / "trivial.py").write_text(TRIVIAL)
    return project


@pytest.fixture(scope="module")
def project(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return project_with_all_verdicts(tmp_path_factory.mktemp("all"))


@pytest.fixture(scope="module")
def reports(project: Path) -> dict[str, Json]:
    """Genuine reports: about all cases, about one case, and about a run with an issue."""
    found = {"all": report_of(project), "one": report_of(project, *F)}
    text = 't = { code = "implementation:g", model = "trivial:model" }\n'
    text += '[tool.pyfv.systems]\ns = { spec = "s.tla", operators = { F = "reference:f" } }\n'
    (project / "pyproject.toml").write_text(CASES + text)
    found["issue"] = report_of(project)
    (project / "pyproject.toml").write_text(CASES)
    assert [report["exit_code"] for report in found.values()] == [1, 1, 2]
    return found


def places_in(data: Any, place: Place = ()) -> Iterator[Place]:
    yield place
    if isinstance(data, dict | list):
        pairs = data.items() if isinstance(data, dict) else enumerate(data)
        for name, part in pairs:
            yield from places_in(part, (*place, name))


def values_in(schema: Any) -> Iterator[Any]:
    """Return each fixed value of a schema."""
    if isinstance(schema, list):
        for item in schema:
            yield from values_in(item)
    elif isinstance(schema, dict):
        yield from schema.get("enum", [])
        yield from [schema["const"]] if "const" in schema else []
        for item in schema.values():
            yield from values_in(item)


FIXED = {json.dumps(value) for value in [*values_in(SCHEMA), *values_in(SAVED_SCHEMA)]}
OTHERS: list[Any] = [None, True, False, 0, 1, 2, -1, [], {}]
OTHERS += ["", "x", "0", "g", "f", "a:b", HASH, "1" * 64]
OTHERS += [["x"], [1], [[]], {"x": "y"}, {"x": 1}, *map(json.loads, sorted(FIXED))]


def changes_of(data: Json) -> Iterator[tuple[Place, Json]]:
    """Return a copy of the data for each change of one part: another value, or no part."""
    for place in places_in(data):
        if not place:
            continue
        *path, name = place
        for value in [..., *OTHERS]:
            changed = copy.deepcopy(data)
            owner: Any = changed
            for part in path:
                owner = owner[part]
            if value is ...:
                del owner[name]
            elif json.dumps(owner[name]) == json.dumps(value):
                continue
            else:
                owner[name] = value
            yield place, changed


def is_valid(data: Any, file: str) -> bool:
    try:
        check_form(data, file)
    except FormError:
        return False
    return True


SMALL = ["proved", "failed", "replay", "review", "error", "input"]


@pytest.mark.parametrize("name", SMALL)
def test_the_form_checker_agrees_with_jsonschema(name: str) -> None:
    """The checker of the forms is small. So compare it with the complete one."""
    data = json.loads((DOCS / f"reports/{name}.json").read_text())
    file = INPUT if name == "input" else REPORT
    known = SAVED if name == "input" else Draft202012Validator(SCHEMA)
    assert is_valid(data, file)
    results = set()
    for number, (place, changed) in enumerate(changes_of(data)):
        if number % 5 == 0 or name == "input":  # a part of them, because `jsonschema` is slow
            result = is_valid(changed, file)
            assert known.is_valid(changed) is result, place
            results.add(result)
    assert results == {True, False}


@pytest.mark.parametrize("value", [1.0, True, "1", 2])
def test_the_exact_version(value: Any) -> None:
    """For the schema, `1.0` is the number 1. But py-fv never writes it."""
    assert is_valid(saved_input(), INPUT)
    assert not is_valid(saved_input(schema_version=value), INPUT)


def test_a_hash_with_a_new_line() -> None:
    """In Python, `$` in a pattern also accepts a new line at the end."""
    assert not is_valid(saved_input(specification=HASH + "\n"), INPUT)


def test_a_result_with_many_levels() -> None:
    value: Json = {"type": "int", "value": "1"}
    for _ in range(500):
        value = {"type": "record", "class": "a.B", "fields": {"x": value}}
    assert not is_valid(saved_input(expected={"returned": value}), INPUT)


def test_a_keyword_that_py_fv_does_not_know(monkeypatch: pytest.MonkeyPatch) -> None:
    """Then the program is wrong, and not the file."""
    monkeypatch.setattr("pyfv.schema.schema_in", lambda _: {"maxItems": 1})
    with pytest.raises(ValueError, match="maxItems") as error:
        check_form([], REPORT)
    assert not isinstance(error.value, FormError)


# A single change of these parts agrees with the rest of the report. None of them hides a goal. This
# is the complete list for the three reports. The test uses only a sample of all changes.
RUN = "dirty head options.accept_model_changes options.tla"
RUN += " versions.cvc5 versions.pyfv versions.python versions.tlc versions.z3"
PROOF = "not_compared not_compared.* reason"
GOAL = "answers.cvc5 display_values display_values.* is_inside_loop name result_path where"
WITNESS = "status reason arguments arguments.* arguments.*.kind arguments.*.name"
SUBJECT = "references.code references.model references.rules"
SUBJECT += " fingerprints.program fingerprints.specification"
FREE = {
    "scope",
    "issues.*.message",
    "subjects.*",  # another case than the selected one
    "subjects.*.name",  # only of a system
    "subjects.*.references.spec",
    "subjects.*.references.operators",
    "subjects.*.references.operators.F",
    *(f"run.{name}" for name in RUN.split()),
    *(f"subjects.*.{name}" for name in SUBJECT.split()),
    *(f"subjects.*.methods.prove.{name}" for name in PROOF.split()),
    *(f"subjects.*.methods.prove.goals.*.{name}" for name in GOAL.split()),
    *(f"subjects.*.methods.prove.goals.*.witness.{name}" for name in WITNESS.split()),
}


def identity_in(report: Json, name: str = "f") -> Identity:
    [subject] = [subject for subject in report["subjects"] if subject["name"] == name]
    parameters = (Parameter("x", "x", "positional_or_keyword", "int"),)
    return Identity(**subject["fingerprints"], parameters=parameters)


@pytest.mark.parametrize(("name", "step"), [("one", 1), ("all", 6), ("issue", 7)])
def test_one_change_never_hides_a_failed_goal(
    project: Path,
    reports: dict[str, Json],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    step: int,
) -> None:
    """Change each part alone. py-fv rejects the file, or it finds the same number of inputs."""
    monkeypatch.setattr(inputs, "check_proofs", lambda *_: None)  # so also for another program
    cases = read_cases(project) | {"t": Case("implementation:g", "trivial:model")}
    identity, file = identity_in(reports[name]), tmp_path / "a.json"
    accepted = set()
    for number, (place, changed) in enumerate(changes_of(reports[name])):
        if number % step:
            continue
        file.write_text(json.dumps(changed))
        try:
            found = read_inputs(file, "f", cases)
            check_reports(found, "f", cases, identity, Translation())
        except InputError:
            continue
        assert [given.goal is None for given in found.inputs] == [False], place
        parts = ["*" if type(part) is int else str(part) for part in place]
        if "display_values" in parts[:-1]:  # its names come from the parameters
            parts[-1] = "*"
        if parts[-1] == "name" and len(parts) == 3:
            assert changed["subjects"][place[1]]["kind"] == "system"
        accepted.add(".".join(parts))
    assert accepted <= FREE
    assert len(accepted) > 15


# --- A file with another name for its case -----------------------------------------------------


OTHER = 'g = {{ code = "implementation:{0}", model = "{1}:{0}" }}'


def with_case(project: Path, model: str = "reference", function: str = "f") -> None:
    """Register a second case, `g`."""
    edit(project / "pyproject.toml", "f = {", f"{OTHER.format(function, model)}\nf = {{")


@pytest.fixture
def folder(tmp_path: Path) -> tuple[Path, Json]:
    """A project with a failed goal, its report, and a saved input that gives equal results."""
    project = write_case(tmp_path / "project", CODE.format("x"), MODEL)
    save(project, 1, ONE)
    (project / "implementation.py").write_text(CODE.format("1 if x == 0 else x"))
    report = failed_report(project, *F)
    write(tmp_path / "saved", report)
    assert replay(project, "saved")[0] == 1
    return project, report


def rejected(project: Path, message: str) -> bool:
    exit_code, found, report = replay(project, "saved")
    codes = [issue["code"] for issue in report["issues"]]
    return (exit_code, codes) == (2, ["invalid_input"]) and message in found


def test_another_name_in_a_report_about_one_case(folder: tuple[Path, Json]) -> None:
    project, report = folder
    with_case(project)
    report["subjects"][0]["name"] = "g"
    write(project.parent / "saved", report)
    assert rejected(project, "report.json: g: the run was only about f")


@pytest.mark.parametrize("name", ["x", "g"])
def test_another_name_in_a_report_about_all_cases(folder: tuple[Path, Json], name: str) -> None:
    """The name is not registered, or it belongs to other functions."""
    project, _ = folder
    report = report_of(project)
    if name == "g":
        with_case(project, "another")
    report["subjects"][0]["name"] = name
    report["run"]["options"]["only"] = name  # so all parts of the report agree
    write(project.parent / "saved", report)
    assert rejected(
        project, "not registered" if name == "x" else "g is the wrong name for the case f"
    )


@pytest.mark.parametrize(
    ("part", "message"),
    [
        ("functions", "g is the wrong name for the case f"),
        ("program", "its functions do not belong to its hashes"),
    ],
)
def test_each_sign_of_a_wrong_name(folder: tuple[Path, Json], part: str, message: str) -> None:
    """After a repair, only the functions are the same. The person can also change them."""
    project, report = folder
    edit(
        project / "pyproject.toml",
        "f = {",
        'g = { code = "other:f", model = "reference:f" }\nf = {',
    )
    report["subjects"][0]["name"] = report["run"]["options"]["only"] = "g"
    if part == "functions":
        (project / "implementation.py").write_text(CODE.format("x"))
    else:
        report["subjects"][0]["references"]["code"] = "other:f"
    write(project.parent / "saved", report)
    assert rejected(project, message)


def test_a_complete_report_without_the_case(folder: tuple[Path, Json]) -> None:
    project, _ = folder
    with_case(project)
    report = report_of(project)
    assert [subject["name"] for subject in report["subjects"]] == ["g", "f"]
    del report["subjects"][1]
    write(project.parent / "saved", report)
    assert rejected(project, "it has no result for f")


@pytest.mark.parametrize(
    ("name", "message"), [("x", "x is not registered"), ("g", "g is the wrong name for the case f")]
)
def test_another_name_in_a_saved_input(tmp_path: Path, name: str, message: str) -> None:
    project = write_case(tmp_path / "project", CODE.format("x"), MODEL)
    save(project, 1, ONE)
    save(project, 2, {"returned": {"type": "int", "value": "2"}})
    if name == "g":
        with_case(project, "another")
    first, _ = sorted((tmp_path / "saved").iterdir())
    edit(first, '"case": "f"', f'"case": "{name}"')
    assert rejected(project, message)


def test_another_name_with_other_rules(tmp_path: Path) -> None:
    """Both cases have the same model. The rules are a part of the specification too."""
    model = f"{MODEL}\n\ndef rules(result: int, x: int) -> bool:\n    return result == x\n"
    project = write_case(tmp_path / "project", CODE.format("x"), model)
    edit(project / "pyproject.toml", '"reference:f"', '"reference:f", rules = "reference:rules"')
    save(project, 1, ONE)
    save(project, 2, {"returned": {"type": "int", "value": "2"}})
    with_case(project)
    assert replay(project, "saved")[0] == 0
    first, _ = sorted((tmp_path / "saved").iterdir())
    edit(first, '"case": "f"', '"case": "g"')
    assert rejected(project, "g is the wrong name for the case f")


@pytest.mark.parametrize("is_same", [True, False])
def test_two_cases_with_the_same_model(folder: tuple[Path, Json], is_same: bool) -> None:
    """This is normal. A run for one case does not use the inputs of the other one."""
    project, _ = folder
    code = "implementation" if is_same else "other"
    (project / "other.py").write_text((project / "implementation.py").read_text())
    text = f'g = {{ code = "{code}:f", model = "reference:f" }}\nf = {{'
    edit(project / "pyproject.toml", "f = {", text)
    write(project.parent / "saved", report_of(project))
    exit_code, _, report = replay(project, "saved")
    found = replayed(report)
    assert (exit_code, sorted(outcomes(report))) == (1, ["different", "equal"])
    assert (found["confirmation"], len(found["unused_inputs"])) == ("unavailable", 1)


@pytest.mark.parametrize(
    "change",
    [
        lambda run: run["versions"].pop("z3"),
        lambda run: run["options"].update(tla=10),
        lambda run: run.pop("dirty"),
    ],
)
def test_the_form_of_the_run(folder: tuple[Path, Json], change: Any) -> None:
    project, report = folder
    change(report["run"])
    write(project.parent / "saved", report)
    assert rejected(project, "report.json: run.")


def test_the_report_of_a_replay_is_not_an_input(folder: tuple[Path, Json]) -> None:
    """It can contain a difference. So py-fv must not ignore it."""
    project, _ = folder
    report = report_of(project, *F, "--replay", "report.json")
    assert outcomes(report) == ["different"]
    write(project.parent / "saved", report)
    assert rejected(project, "it is the report of a replay. Use the report of the proof")


# --- A proof without goals ---------------------------------------------------------------------


def test_a_genuine_report_with_a_case_without_goals(
    project: Path, reports: dict[str, Json], tmp_path: Path
) -> None:
    report = reports["all"]
    [empty] = [subject for subject in report["subjects"] if subject["name"] == "empty"]
    proof = {"summary": "FAILED", "reason": NO_GOALS, "goal_count": 0, "goals": []}
    assert empty["methods"]["prove"] == proof | {"not_compared": []}
    file = tmp_path / write(tmp_path / "folder", report)
    found = replayed(replay(project, str(file))[2])
    assert (found["confirmation"], len(found["unused_inputs"])) == (
        "confirmed",
        4,
    )  # g, empty, unknown and loop
    run = pyfv(project, "--only", "empty")
    assert (run.returncode, run.stdout) == (1, f"empty: FAILED\n  {NO_GOALS}\n")
    run = pyfv(project, "--only", "empty", "--replay", str(file))
    reason = f"the proof has no goals: {NO_GOALS}"
    assert (run.returncode, reason in run.stdout) == (1, True)


def test_lost_goals_with_the_correct_reason(folder: tuple[Path, Json]) -> None:
    """All parts of the report agree. But the present program has a goal."""
    project, report = folder
    report["subjects"][0]["methods"]["prove"] |= {"reason": NO_GOALS, "goal_count": 0, "goals": []}
    write(project.parent / "saved", report)
    assert rejected(project, "its goals are not the goals of this program")


# --- Two classes with one name -----------------------------------------------------------------


RELOADED = """import importlib

import pairs
from pairs import Pair

importlib.reload(pairs)


def f(x: int) -> Pair:
    return Pair(x, x)
"""
PATCHED = """from pairs import Pair


def f(x: int) -> Pair:
    Pair.__eq__ = lambda first, second: False
    return Pair(x, x)
"""
REPLACED = """from dataclasses import make_dataclass

import pairs


def f(x: int) -> pairs.Pair:
    fields = [("a", int), ("b", int), ("c", int)]
    pairs.Pair = make_dataclass("Pair", fields, frozen=True, module="pairs")
    return pairs.Pair(x, x, x)
"""
LATER = """import importlib

import pairs
from pairs import Pair


def f(x: int) -> Pair:
    importlib.reload(pairs)
    return Pair(x, x)
"""
DURING = """import importlib

import pairs


def f(x: int) -> pairs.Pair:
    importlib.reload(pairs)
    return pairs.Pair(x, x)
"""
AGAIN = """import importlib
import sys

import pairs


def f(x: int) -> pairs.Pair:
    del sys.modules["pairs"]
    return importlib.import_module("pairs").Pair(x, x)
"""
FIRST = """import importlib


def f(x: int) -> "Pair":
    return importlib.import_module("pairs").Pair(x, x)
"""
INSIDE = """import importlib

import pairs
from pairs import Pair

importlib.reload(pairs)
from outer import Outer


def f(x: int) -> Outer:
    return Outer(x, Pair(x, x))
"""
OUTER = """from dataclasses import dataclass

from pairs import Pair


@dataclass(frozen=True)
class Outer:
    first: int
    pair: Pair
"""
OUTER_MODEL = """from outer import Outer
from pairs import Pair


def f(x: int) -> Outer:
    return Outer(x, Pair(x, x))
"""
SAME_NAME = "it is not certain that both functions use the same pairs.Pair"


def with_pairs(folder: Path, model: str = RETURNS_PAIR.format("x", "x")) -> Path:
    """Make a project with a saved input for the model."""
    project = write_case(folder / "project", model.replace("x)", "x + 1)", 1), model)
    (project / "pairs.py").write_text(PAIR)
    (project / "outer.py").write_text(OUTER)
    failed_report(project)
    report_of(project, *F, "--replay", "report.json", "--save", "saved")
    return project


FIRST_AND_AGAIN = """import importlib


def f(x: int) -> "Pair":
    import pairs
    return importlib.reload(pairs).Pair(x, x)
"""
FIRST_AND_REPLACED = """import dataclasses


def f(x: int) -> "Pair":
    import pairs
    first = pairs.Pair
    pairs.Pair = type("Pair", (), {"__annotations__": {"a": int, "b": int}, "__module__": "pairs"})
    dataclasses.dataclass(frozen=True)(pairs.Pair)
    return pairs.Pair(x, x)
"""
CLASSES = [RELOADED, PATCHED, REPLACED, LATER, DURING, AGAIN, INSIDE]
CLASSES += [FIRST, FIRST_AND_AGAIN, FIRST_AND_REPLACED]


@pytest.mark.parametrize("code", CLASSES, ids=range(10))
def test_two_classes_with_the_same_name(tmp_path: Path, code: str) -> None:
    """The fields are equal, but the values are not equal in Python."""
    project = with_pairs(tmp_path, *([OUTER_MODEL] if code is INSIDE else []))
    (project / "implementation.py").write_text(code)
    exit_code, _, report = replay(project, "saved")
    assert (exit_code, outcomes(report)) == (2, ["failed"])
    assert SAME_NAME in replayed(report)["inputs"][0]["reason"]


def test_the_model_with_another_class(tmp_path: Path) -> None:
    project = with_pairs(tmp_path)
    (project / "implementation.py").write_text(RETURNS_PAIR.format("x", "x"))
    text = "import pairs as other\nother.Pair.__eq__ = None\n" + RETURNS_PAIR.format("x", "x")
    (project / "reference.py").write_text(text)
    assert replay(project, "saved")[0] == 2


def test_a_class_that_the_proof_does_not_know(tmp_path: Path) -> None:
    """The class has another name, so the difference is certain."""
    project = with_pairs(tmp_path)
    code = PAIR.replace("(frozen=True)", "") + "\n\ndef f(x: int) -> Pair:\n    return Pair(x, x)\n"
    (project / "implementation.py").write_text(code)
    exit_code, _, report = replay(project, "saved")
    assert (exit_code, outcomes(report)) == (1, ["different"])
    returned = {"type": "other", "class": "implementation.Pair"}
    assert replayed(report)["inputs"][0]["code"] == {"returned": returned}


def test_the_same_class(tmp_path: Path) -> None:
    """The module loads the class again before the call. The proof uses this class too."""
    project = with_pairs(tmp_path)
    code = "import pairs, importlib\nimportlib.reload(pairs)\n" + RETURNS_PAIR.format("x", "x")
    (project / "implementation.py").write_text(code)
    exit_code, _, report = replay(project, "saved")
    assert (exit_code, outcomes(report)) == (0, ["equal"])


def test_a_function_that_changes_the_file_of_a_class(tmp_path: Path) -> None:
    project = with_pairs(tmp_path)
    text = "    with open(pairs.__file__, 'a') as file:\n        file.write('x = 1\\n')\n    return"
    code = "import pairs\n" + RETURNS_PAIR.format("x", "x").replace("    return", text)
    (project / "implementation.py").write_text(code)
    exit_code, _, report = replay(project, "saved")
    assert exit_code == 2
    assert outcomes(report) == ["failed"]


def test_a_class_needs_the_file_that_the_checker_knows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "pairs_of_a_test.py").write_text(PAIR)
    monkeypatch.syspath_prepend(tmp_path)
    module = importlib.import_module("pairs_of_a_test")
    files = {module.__name__: digest_of(module.__name__)}
    before = {module.__name__: {"Pair": module.Pair}}
    assert is_from_source(module.Pair, files, before)
    assert not is_from_source(module.Pair, files, {})
    assert not is_from_source(module.Pair, files, {module.__name__: {}})
    assert not is_from_source(module.Pair, {}, before)
    assert not is_from_source(module.Pair, {module.__name__: (str(tmp_path), "0" * 64)}, before)


# --- The memory of z3 --------------------------------------------------------------------------


PROBLEM = "(declare-const x Int)\n(assert (= x {}))"
NUMBERS = (Parameter("x", "x", "positional_or_keyword", "int"),)


def argument(value: int) -> tuple[Argument, ...]:
    return (Argument("x", "positional_or_keyword", value),)


def test_the_goals_that_an_input_breaks() -> None:
    problems = [Problem(f"goal {number}", "", PROBLEM.format(number)) for number in range(3)]
    questions = [(number, argument(value)) for value in range(4) for number in (2, 0)]
    answers = evaluate(problems, NUMBERS, questions)
    assert answers.keys() == {*questions}
    broken = {question for question, is_true in answers.items() if not is_true}
    assert broken == {(0, argument(0)), (2, argument(2))}
    assert evaluate(problems, NUMBERS, []) == {}


@pytest.mark.parametrize(
    ("claims", "expected"),
    [
        ("(= x 1)", [True, False]),
        ("(= x y)", [None, None]),  # the input does not say what `y` is
        ("(= x 1)) (assert (= x y)", [True, None]),
        ("(= x y)) (assert (= x 1)", [True, None]),
        ("(= x y)) (assert (= x x)", [None, None]),
        ("(= x x)) (assert (= x y)", [None, None]),
    ],
)
def test_an_input_that_does_not_decide_a_goal(claims: str, expected: list[bool | None]) -> None:
    text = f"(declare-const x Int)\n(declare-const y Int)\n(assert {claims})"
    questions = [(0, argument(value)) for value in (0, 1)]
    answers = evaluate([Problem("a", "", text)], NUMBERS, questions)
    assert [answers[question] for question in questions] == expected


@pytest.mark.parametrize(
    ("program", "message"),
    [
        ("import os; os.abort()", "z3 stops with the exit code -6"),
        ("raise MemoryError('no memory')", "exit code 1: MemoryError: no memory"),
        ("print([])", "z3 gave no complete answer"),
        ("print([1])", "z3 gave no complete answer"),
        ("print('[true, true]')", "z3 gave no complete answer"),
        ("print('{}')", "z3 gave no complete answer"),
        ("print('[true')", "z3 gave no complete answer"),
    ],
)
def test_z3_stops(
    folder: tuple[Path, Json],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    program: str,
    message: str,
) -> None:
    """The checker still gives a complete answer."""
    project, _ = folder
    with pytest.raises(EvaluationError):
        monkeypatch.setattr(evaluation, "program", lambda _: program)
        evaluate([Problem("a", "", PROBLEM)], NUMBERS, [(0, argument(1))])
    path = str(project.parent / "report.json")
    options = [str(project), *F, "--replay", path, "--format", "json"]
    assert checker.main(options, sys.path, []) == 2
    [issue] = json.loads(capsys.readouterr().out)["issues"]
    assert (issue["code"], message in issue["message"]) == ("tool_error", True)


LIMITED = """import resource, sys
from pyfv.cli import main
resource.setrlimit(resource.RLIMIT_AS, (2**30, 2**30))
raise SystemExit(main(sys.argv[1:]))
"""


@pytest.mark.skipif(sys.platform != "linux", reason="only Linux enforces this limit")
def test_a_report_with_many_goals(tmp_path: Path) -> None:
    """With one state of z3 for each goal, 100 goals need more than 1 GiB."""
    fields = "".join(f"    a{number}: int\n" for number in range(100))
    record = f"{RECORD}class R:\n{fields}"
    text = "from record import R\n\n\ndef f(x: int) -> R:\n    return R({})\n"
    values = [f"x + {number} - {number}" for number in range(99)]
    project = write_case(
        tmp_path / "project",
        text.format(", ".join([*values, "x + 1"])),
        text.format(", ".join(["x"] * 100)),
    )
    (project / "record.py").write_text(record)

    def limited(*options: str) -> tuple[int, Json]:
        command = [sys.executable, "-c", LIMITED, "project", *F, *options, "--format", "json"]
        run = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True)
        return run.returncode, json.loads(run.stdout)

    exit_code, report = limited()
    assert (exit_code, len(goals_of(report))) == (1, 100)
    (tmp_path / "report.json").write_text(json.dumps(report))
    exit_code, report = limited("--replay", "report.json")
    assert (exit_code, replayed(report)["confirmation"]) == (1, "confirmed")
