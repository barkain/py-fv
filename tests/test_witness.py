"""An exact input for a refuted goal: Python can use it, or the witness says why there is none."""

import json
import sys
import typing
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import z3
from conftest import MakeModule
from models.billing import additional_charge
from projects import DEFECT, VALIDATOR, Json
from random_programs import exact_pair
from test_reporting import prove, report_of

import pyfv
from pyfv import second
from pyfv.isolation import new_state
from pyfv.proving import parameters_of
from pyfv.solve import Answer, Check, Problem, Status, solve, solve_all
from pyfv.translate import limit_rule
from pyfv.witness import (
    MOST_DIGITS,
    Argument,
    Exact,
    Parameter,
    Witness,
    WitnessError,
    WitnessStatus,
    arguments_as_data,
    arguments_from,
    as_call,
    as_data,
    problem_with,
    witness_of,
)

HEAD = "from typing import Annotated, Literal\nfrom annotated_types import Ge, Gt, Le, Lt\n"
HEAD += "from dataclasses import dataclass\n"


def rebuilt(witness: Witness, model: Any) -> tuple[list[Exact], dict[str, Exact]]:
    """Send the arguments through JSON, as another process does."""
    data = json.loads(json.dumps(as_data(witness)))
    arguments = arguments_from(data["arguments"], parameters_of(model))
    assert arguments == witness.arguments
    assert [type(a.value) for a in arguments] == [type(a.value) for a in witness.arguments]
    return as_call(arguments)


def refuted(module: Any) -> Check:
    [check] = [c for c in pyfv.prove(module.code, module.model).checks if c.witness]
    assert check.status is Status.REFUTED
    return check


def witness_for(make_module: MakeModule, parameters: str, code: str, model: str) -> Any:
    source = f"def {{}}({parameters}) -> int:\n    return {{}}\n"
    module = make_module(HEAD + source.format("code", code) + source.format("model", model))
    return module, refuted(module).witness


# --- Candidates ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("parameters", "code", "model", "positions", "names"),
    [
        ("a: int", "1 if a == 0 else 0", "0", [0], {}),
        ("a: int", "1 if a == -7 else 0", "0", [-7], {}),
        ("a: Annotated[int, Ge(-3)]", "1 if a < -2 else 0", "0", [-3], {}),
        ("a: Annotated[int, Gt(-3), Le(9)]", "1 if a > 8 else 0", "0", [9], {}),
        ("a: Annotated[int, Lt(-8)]", "1 if a > -10 else 0", "0", [-9], {}),
        ("a: int", f"1 if a == {10**99} else 0", "0", [10**99], {}),
        ("a: bool", "1 if a else 0", "0", [True], {}),
        ("a: bool", "0 if a else 1", "0", [False], {}),
        ("a: int, /, *, b: int", "1 if a == 4 and b == 5 else 0", "0", [4], {"b": 5}),
        ("*, b: bool, a: int", "1 if a == 1 and b else 0", "0", [], {"b": True, "a": 1}),
        ("b: int, a: int", "1 if a == 1 and b == 2 else 0", "0", [2, 1], {}),
        ("store: int, prix_é: int", "1 if store == 2 and prix_é == 3 else 0", "0", [2, 3], {}),
        ("", "1", "0", [], {}),
    ],
)
def test_an_exact_input(
    make_module: MakeModule,
    parameters: str,
    code: str,
    model: str,
    positions: list[Any],
    names: dict[str, Any],
) -> None:
    module, witness = witness_for(make_module, parameters, code, model)
    assert (witness.status, witness.reason) == (WitnessStatus.CANDIDATE, None)
    found = rebuilt(witness, module.model)
    assert found == (positions, names)
    assert [type(v) for v in found[0]] == [type(v) for v in positions]  # `True == 1`
    assert [type(v) for v in found[1].values()] == [type(v) for v in names.values()]
    assert module.code(*found[0], **found[1]) != module.model(*found[0], **found[1])


@pytest.mark.parametrize("parameters", ["a: int, b: bool", "a: int, /, *, b: bool"])
def test_a_parameter_that_does_not_change_the_failure(
    make_module: MakeModule, parameters: str
) -> None:
    """z3 gives no value for it. The complete input must still break the goal."""
    module, witness = witness_for(make_module, parameters, "a + 1 if b else a + 1", "a")
    assert refuted(module).example == {}
    assert witness.status is WitnessStatus.CANDIDATE
    positions, names = rebuilt(witness, module.model)
    assert module.code(*positions, **names) == module.model(*positions, **names) + 1


@pytest.mark.parametrize("group", range(6))
def test_python_gives_another_result_for_each_candidate(
    make_module: MakeModule, group: int
) -> None:
    """The solvers and the evaluation use z3 terms. Here, Python runs both functions."""
    different = 0
    for seed in range(group * 25, (group + 1) * 25):
        source = exact_pair(seed)
        module = make_module(source)
        types = typing.get_type_hints(module.model, include_extras=True)
        for check in pyfv.prove(module.code, module.model, timeout_ms=1_000).checks:
            if check.witness is None:
                continue
            assert check.witness.status is WitnessStatus.CANDIDATE, source
            positions, names = rebuilt(check.witness, module.model)
            for argument in check.witness.arguments:
                tp = types[argument.name]
                tp = getattr(tp, "__value__", tp)
                assert type(argument.value) is getattr(tp, "__origin__", tp), source
                limits = getattr(tp, "__metadata__", ())
                assert all(limit_rule(limit, argument.value) for limit in limits), source
            if check.is_result:  # another goal can fail although the results are equal
                code, model = (f(*positions, **names) for f in (module.code, module.model))
                assert code != model, f"seed {seed}, {check.witness}\n{source}"
                different += 1
    assert different > 5, "too few programs with another result, so this test checked nothing"


def test_the_billing_failure(project: Path) -> None:  # noqa: F811
    DEFECT(project)
    report = report_of(project, "--only", "billing")
    failed = [goal for goal in prove(report)["goals"] if goal["witness"]]
    assert [goal["name"] for goal in failed] == ["result equals the model"]
    witness, shown = failed[0]["witness"], failed[0]["display_values"]
    assert witness["status"] == "candidate"
    assert {a["name"]: a["value"] for a in witness["arguments"]} == shown
    arguments = arguments_from(witness["arguments"], parameters_of(additional_charge))
    positions, names = as_call(arguments)
    price, paid = positions
    assert names == {} and type(price) is int and type(paid) is int
    assert additional_charge(price, paid) == price - paid != price  # the defect returns `price`


# --- No candidate ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("tp", "test"),
    [
        ('Literal["a", "b"]', 'a == "b"'),
        ("Box", "a.n == 1"),
    ],
)
def test_a_type_without_exact_values(make_module: MakeModule, tp: str, test: str) -> None:
    source = f"def {{}}(b: int, a: {tp}) -> int:\n    return {{}}\n"
    box = "@dataclass(frozen=True)\nclass Box:\n    n: int\n"
    code, model = source.format("code", f"1 if {test} else 0"), source.format("model", "0")
    check = refuted(make_module(HEAD + box + code + model))
    assert check.example  # a person still sees the values
    reason = "a has a type without exact values"
    assert check.witness == Witness(WitnessStatus.INCOMPLETE, reason)


LOOP = """
def {}(xs: tuple[int, ...], y: int) -> int:
    n = {}
    for x in xs:
        n = n + {}
    return n + {}
"""


@pytest.mark.parametrize(
    ("changed", "name", "status"),
    [
        ((1, "x", 0), "before the loop: n equals the model", WitnessStatus.INCOMPLETE),
        ((0, "x + 1", 0), "each item: n equals the model", WitnessStatus.INTERMEDIATE),
        ((0, "x", 1), "result equals the model", WitnessStatus.INTERMEDIATE),
        ((0, "x", "(1 if y == 3 else 0)"), "result equals the model", WitnessStatus.INTERMEDIATE),
    ],
)
def test_the_values_of_a_loop_are_not_an_input(
    make_module: MakeModule, changed: tuple[Any, ...], name: str, status: WitnessStatus
) -> None:
    module = make_module(LOOP.format("code", *changed) + LOOP.format("model", 0, "x", 0))
    check = refuted(module)
    assert check.witness
    assert (check.name, check.witness.status, check.witness.arguments) == (name, status, ())
    assert check.witness.reason


NUMBER = Parameter("x", "x", "positional_or_keyword", "int")
SMALLER = Problem("claim", "", "(declare-fun x () Int)(assert (not (> x 5)))(check-sat)")
TRUE = Problem("claim", "", "(declare-fun x () Int)(assert (not (= x x)))(check-sat)")


@pytest.mark.parametrize(
    ("problem", "status"), [(SMALLER, Status.REFUTED), (TRUE, Status.CONFLICT)]
)
def test_only_the_other_solver_refutes_the_goal(
    monkeypatch: pytest.MonkeyPatch, problem: Problem, status: Status
) -> None:
    if status is Status.REFUTED:
        monkeypatch.setattr(z3.Solver, "check", lambda self: z3.unknown)
    check = solve(problem, (), 5_000, Answer.REFUTED, [NUMBER])
    assert (check.status, check.example) == (status, {})
    assert check.witness == Witness(WitnessStatus.UNAVAILABLE, "z3 gave no values")


@pytest.mark.parametrize("other", [Answer.PROVED, Answer.UNKNOWN])
def test_no_solver_refutes_the_goal(other: Answer) -> None:
    check = solve(TRUE, (), 5_000, other, [NUMBER])
    assert (check.status is Status.PROVED) is (other is Answer.PROVED)
    assert check.witness is None


def test_the_solvers_contradict_each_other() -> None:
    """The evaluation needs no solver, so the input shows which one is wrong."""
    check = solve(SMALLER, (), 5_000, Answer.PROVED, [NUMBER])
    assert check.status is Status.CONFLICT
    assert check.witness and check.witness.status is WitnessStatus.CANDIDATE


def model_of(text: str) -> tuple[Any, Any]:
    solver = z3.Solver(ctx=new_state())
    solver.from_string(text)
    assert solver.check() == z3.sat
    return solver.assertions(), solver.model()


TWO = "(declare-fun x () Int)(declare-fun y () Int)"


@pytest.mark.parametrize(
    ("text", "parameters", "status", "reason"),
    [
        ("(assert (= x 3))", [NUMBER], WitnessStatus.CANDIDATE, None),
        ("(assert (= x 3))", None, WitnessStatus.INCOMPLETE, "the parameters are not known"),
        # The goal needs a value that belongs to no parameter.
        ("(assert (= x y 3))", [NUMBER], WitnessStatus.UNAVAILABLE, "does not fail"),
        ("(assert (= x y 3))", [], WitnessStatus.UNAVAILABLE, "does not fail"),
        ("(assert (= x 3))(assert (= y 3))", [NUMBER], WitnessStatus.UNAVAILABLE, "does not fail"),
        ("(assert (= y 3))(assert (= x 3))", [NUMBER], WitnessStatus.UNAVAILABLE, "does not fail"),
        # The symbol has another type.
        ("(assert b)", [replace(NUMBER, symbol="b")], WitnessStatus.UNAVAILABLE, "does not fail"),
        ("(assert (= x 3))", [replace(NUMBER, type="bool")], WitnessStatus.UNAVAILABLE, "not fail"),
        # z3 gives a value that the model does not allow.
        (
            "(assert (= x (- 3)))",
            [replace(NUMBER, limits=(("ge", 0),))],
            WitnessStatus.INCOMPLETE,
            "x is outside of the limits of its type",
        ),
        (
            f"(assert (= x {'9' * MOST_DIGITS}))",
            [NUMBER],
            WitnessStatus.CANDIDATE,
            None,
        ),
        (
            f"(assert (= x 1{'0' * MOST_DIGITS}))",
            [NUMBER],
            WitnessStatus.INCOMPLETE,
            "x has no exact value",
        ),
    ],
)
def test_the_values_of_z3_are_checked(
    text: str, parameters: list[Parameter] | None, status: WitnessStatus, reason: str | None
) -> None:
    claims, found = model_of(f"{TWO}(declare-fun b () Bool){text}")
    witness = witness_of(claims, found, parameters, is_inside_loop=False)
    assert witness.status is status
    assert (witness.reason is None) is (reason is None) and (reason or "") in (witness.reason or "")
    assert bool(witness.arguments) is (status is WitnessStatus.CANDIDATE)


def test_a_wrong_model_of_z3() -> None:
    """The values come from another problem, as if z3 made an error."""
    _, wrong = model_of("(declare-fun x () Int)(assert (= x 4))")
    solver = z3.Solver(ctx=wrong.ctx)
    solver.from_string("(declare-fun x () Int)(assert (= x 3))")
    expected = Witness(WitnessStatus.UNAVAILABLE, "the goal does not fail for the values of z3")
    assert witness_of(solver.assertions(), wrong, [NUMBER], is_inside_loop=False) == expected


@pytest.mark.parametrize(
    ("owner", "name"),
    [
        (z3.Solver, "model"),
        (z3.Solver, "assertions"),
        (z3.ModelRef, "decls"),
        (z3.ModelRef, "eval"),
        (z3, "IntVal"),
        (z3, "substitute"),
        (z3, "simplify"),
    ],
)
@pytest.mark.parametrize("other", Answer)
def test_an_error_of_z3_does_not_change_the_status(
    monkeypatch: pytest.MonkeyPatch, owner: Any, name: str, other: Answer
) -> None:
    """The values only explain a verdict. The verdict and the next goals must not need them."""
    normal = solve(SMALLER, (), 5_000, other, [NUMBER])
    work, errors = getattr(owner, name), [z3.Z3Exception("out of memory")]

    def stop_once(*arguments: Any, **options: Any) -> Any:
        if errors:
            raise errors.pop()
        return work(*arguments, **options)

    monkeypatch.setattr(owner, name, stop_once)
    text = {Answer.PROVED: "unsat", Answer.REFUTED: "sat", Answer.UNKNOWN: ""}[other]
    monkeypatch.setattr(second, "ask", lambda *_: [text] * 2)
    failed, following = solve_all([SMALLER, SMALLER], (), 5_000, [NUMBER])
    assert not errors, "z3 never came to this place"
    assert (failed.status, failed.answers) == (normal.status, normal.answers)
    assert failed.witness
    if name == "decls":  # the values for a person and for a program are independent
        assert failed == replace(normal, example={})
    else:
        assert (failed.witness.status, failed.witness.arguments) == ("unavailable", ())
        assert failed.example == ({} if name == "model" else normal.example)
    assert following == normal
    assert following.witness and following.witness.status is WitnessStatus.CANDIDATE


# --- Parameters ------------------------------------------------------------------------------


def test_the_description_of_the_parameters(make_module: MakeModule) -> None:
    module = make_module(
        f"{HEAD}type Nat = Annotated[int, Ge(0)]\ntype Day = Annotated[Nat, Lt(7)]\n"
        f"BIG = Annotated[int, Lt(10**{MOST_DIGITS})]\n"
        "def f(a: Day, /, b: bool, c: tuple[int, ...], *, d: BIG) -> int:\n    return a\n"
    )
    assert parameters_of(module.f) == (
        Parameter("a", "a ", "positional_only", "int", (("ge", 0), ("lt", 7))),
        Parameter("b", "b ", "positional_or_keyword", "bool"),
        Parameter("c", "c ", "positional_or_keyword", None),
        Parameter("d", "d ", "keyword_only", None),  # Python cannot always read the limit
    )


# --- Data ------------------------------------------------------------------------------------


PARAMETERS = [
    Parameter("a", "a ", "positional_only", "int", (("ge", -5), ("lt", 10))),
    Parameter("b", "b ", "keyword_only", "bool"),
]
GOOD: list[Json] = [
    {"name": "a", "kind": "positional_only", "type": "int", "value": "-5"},
    {"name": "b", "kind": "keyword_only", "type": "bool", "value": True},
]


def test_correct_data() -> None:
    arguments = arguments_from(GOOD, PARAMETERS)
    assert arguments == (Argument("a", "positional_only", -5), Argument("b", "keyword_only", True))
    assert as_data(Witness(WitnessStatus.CANDIDATE, None, arguments))["arguments"] == GOOD


def changed(index: int, **change: Any) -> list[Json]:
    return [item | change if i == index else item for i, item in enumerate(GOOD)]


class Text(str):
    """Equal to the expected text, but not a text from JSON."""


NOT_BOOL: list[Any] = [None, 0, 1, "True", "true", "", []]
STRANGE_NUMBERS: list[Any] = [
    # another type
    *(None, 5, 5.0, True, False, ["5"], {"int": "5"}, Text("5")),
    # another form of a number
    *("", " 5", "5 ", "5\n", "+5", "05", "-0", "00", "0x5", "5.0", "5e0", "1_0"),
    *("٥", "５", "-", "--5", "\N{MINUS SIGN}5", "True", "None", "int(5)", "__import__('os')"),
    # outside of the limits
    *("-6", "10", "-100000", "9" * MOST_DIGITS, "9" * 5_000, "-" + "9" * 5_000),
]


@pytest.mark.parametrize(
    "data",
    [
        None,
        {},
        "",
        [],
        tuple(GOOD),
        GOOD[:1],
        [*GOOD, GOOD[1]],
        [GOOD[0], GOOD[0]],
        GOOD[::-1],
        [GOOD[0], None],
        [GOOD[0], []],
        [GOOD[0], {}],
        [{key: item[key] for key in item if key != "kind"} for item in GOOD],
        changed(0, extra=1),
        changed(0, name="b"),
        changed(0, name=None),
        changed(0, name=Text("a")),
        changed(0, kind="keyword_only"),
        changed(0, type="bool"),
        changed(0, type="float"),
        changed(0, type=["int"]),
        *[changed(0, value=value) for value in STRANGE_NUMBERS],
        *[changed(1, value=value) for value in NOT_BOOL],
        changed(1, type="int", value="1"),
    ],
)
def test_incorrect_data(data: Any) -> None:
    with pytest.raises(WitnessError):
        arguments_from(data, PARAMETERS)


def test_a_bool_is_not_a_number() -> None:
    """For Python, `True` is also an `int`."""
    number, truth = PARAMETERS
    assert problem_with(1, number) is problem_with(True, truth) is None
    assert problem_with(True, number) == "a has another type than int"
    assert problem_with(1, truth) == "b has another type than bool"


def test_a_parameter_without_exact_values_accepts_no_data() -> None:
    parameter = replace(PARAMETERS[0], type=None)
    for tp in (None, "int", "None"):
        with pytest.raises(WitnessError):
            arguments_from(changed(0, type=tp)[:1], [parameter])


@pytest.mark.parametrize("limit", ["ge", "gt", "le", "lt"])
def test_each_limit(limit: str) -> None:
    compare: dict[str, Callable[[int], bool]] = {
        "ge": lambda n: n >= 2,
        "gt": lambda n: n > 2,
        "le": lambda n: n <= 2,
        "lt": lambda n: n < 2,
    }
    parameter = replace(PARAMETERS[0], limits=((limit, 2),))
    for number in range(5):
        data = changed(0, value=str(number))[:1]
        if compare[limit](number):
            assert arguments_from(data, [parameter])[0].value == number
        else:
            with pytest.raises(WitnessError, match="outside of the limits"):
                arguments_from(data, [parameter])


@pytest.mark.parametrize("sign", ["", "-"])
def test_the_longest_number(sign: str) -> None:
    """A user can give Python a smaller limit than the normal one."""
    normal = sys.get_int_max_str_digits()
    parameter = replace(PARAMETERS[0], limits=())
    try:
        sys.set_int_max_str_digits(MOST_DIGITS)  # Python allows no smaller one
        data = changed(0, value=sign + "9" * MOST_DIGITS)[:1]
        arguments = arguments_from(data, [parameter])
        assert as_data(Witness(WitnessStatus.CANDIDATE, None, arguments))["arguments"] == data
        with pytest.raises(WitnessError):
            arguments_from(changed(0, value=sign + "9" * (MOST_DIGITS + 1))[:1], [parameter])
        with pytest.raises(ValueError, match="640"):
            sys.set_int_max_str_digits(MOST_DIGITS - 1)
    finally:
        sys.set_int_max_str_digits(normal)


def test_the_schema_describes_each_witness() -> None:
    schema = VALIDATOR.schema["$defs"]["witness"]["properties"]
    assert schema["status"]["enum"] == [*WitnessStatus]


# --- Texts -----------------------------------------------------------------------------------


@pytest.mark.parametrize("value", ["", "a\0b", "é\U0001f600", "\u2028"])
def test_a_text_stays_equal(value: str) -> None:
    """A proof has no texts, but a generated test does."""
    parameters = (Parameter("x", "x", "positional_or_keyword", "str"),)
    data = arguments_as_data((Argument("x", "positional_or_keyword", value),))
    [argument] = arguments_from(json.loads(json.dumps(data)), parameters)
    assert argument.value == value


def test_a_part_of_a_character() -> None:
    """Such a text can change its meaning in a file."""
    parameters = (Parameter("x", "x", "positional_or_keyword", "str"),)
    data = arguments_as_data((Argument("x", "positional_or_keyword", "\ud800"),))
    with pytest.raises(WitnessError, match="x has no exact value"):
        arguments_from(data, parameters)
