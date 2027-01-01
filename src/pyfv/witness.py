"""The input that breaks a goal, as exact values.

`Check.example` is text for a person. A witness is for a program that runs the code and the model
with the same input. Nothing here runs a function, and nothing reads a text as Python code.

The process of the project describes the parameters. The process of the checker takes the values
from z3 and checks them.
"""

import operator
import re
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from enum import StrEnum
from types import NoneType
from typing import Any

import z3

from pyfv.plain import is_text

type Exact = int | bool | str | None

# Python can always read a number of this length. `sys.set_int_max_str_digits` allows no less.
MOST_DIGITS = 640
TOO_BIG: int = 10**MOST_DIGITS
# Exactly one text for each number.
NUMBER = re.compile(rf"0|-?[1-9][0-9]{{0,{MOST_DIGITS - 1}}}")
TYPES: dict[str, type] = {"int": int, "bool": bool, "str": str, "None": NoneType}
NO_VALUE = object()  # z3 or a file gave nothing that is an exact value
LIMITS: dict[str, Callable[[int, int], bool]] = {
    "ge": operator.ge,
    "gt": operator.gt,
    "le": operator.le,
    "lt": operator.lt,
}


class WitnessError(ValueError):
    """The data is not a complete input for the parameters."""


@dataclass(frozen=True, slots=True)
class Parameter:
    """A parameter of the model. It has no object of the project, so another process can use it."""

    name: str
    symbol: str  # its name in the problems
    kind: str  # how a caller passes it: the name in `inspect.Parameter`, in lower case
    # "int", "bool", or None if py-fv has no exact values for its type yet. Only the generated tests
    # also have "str".
    type: str | None
    limits: tuple[tuple[str, int], ...] = ()  # for example `("ge", 0)`
    choices: tuple[str, ...] = ()  # the texts of a `Literal`
    # For `X | None`: the name of the condition that it is None. All other fields are about X.
    none_symbol: str | None = None


@dataclass(frozen=True, slots=True)
class Argument:
    """An exact value for a parameter. `True == 1` in Python, but here the type counts too."""

    name: str
    kind: str
    value: Exact

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Argument) and self.exact == other.exact

    def __hash__(self) -> int:
        return hash(self.exact)

    @property
    def exact(self) -> tuple[object, ...]:
        return self.name, self.kind, type(self.value), self.value


class WitnessStatus(StrEnum):
    CANDIDATE = "candidate"  # a complete input with correct types, and the goal fails for it
    INTERMEDIATE = "intermediate"  # the values start in the middle of a loop
    INCOMPLETE = "incomplete"  # a parameter has no exact value
    UNAVAILABLE = "unavailable"  # a solver refuted the goal, but there are no usable values


@dataclass(frozen=True, slots=True)
class Witness:
    """Only a candidate has arguments. Nobody ran it yet, so it does not confirm a difference."""

    status: WitnessStatus
    reason: str | None = None  # why it is not a candidate
    arguments: tuple[Argument, ...] = ()


# --- From z3 ---------------------------------------------------------------------------------


def witness_of(
    claims: Any,
    found: Any | None,
    parameters: Sequence[Parameter] | None,
    *,
    is_inside_loop: bool,
) -> Witness:
    """Return the input for which all claims of a refuted problem are true.

    `found` is the z3 model, or None if z3 gave none. This raises the errors of z3.
    """
    if is_inside_loop:
        reason = "the goal starts from any loop totals and any loop item"
        return Witness(WitnessStatus.INTERMEDIATE, reason)
    if found is None:
        return Witness(WitnessStatus.UNAVAILABLE, "z3 gave no values")
    if parameters is None:
        return Witness(WitnessStatus.INCOMPLETE, "the parameters are not known")
    arguments, problems = [], []
    for parameter in parameters:
        value = value_in(found, parameter)
        if problem := problem_with(value, parameter):
            problems.append(problem)
        else:
            arguments.append(Argument(parameter.name, parameter.kind, value))
    if problems:
        return Witness(WitnessStatus.INCOMPLETE, ", ".join(problems))
    # z3 gives no value for a parameter that does not change the failure, and `value_in` then takes
    # a default. So do not trust the source of a value: evaluate the claims with the exact input.
    if not breaks(claims, arguments, parameters):
        return Witness(WitnessStatus.UNAVAILABLE, "the goal does not fail for the values of z3")
    return Witness(WitnessStatus.CANDIDATE, arguments=tuple(arguments))


def breaks(claims: Any, arguments: Sequence[Argument], parameters: Sequence[Parameter]) -> bool:
    """Return True if the goal of a problem is false for this input."""
    return holds(claims, arguments, parameters) is False


def holds(
    claims: Any, arguments: Sequence[Argument], parameters: Sequence[Parameter]
) -> bool | None:
    """Return the answer for one goal, or None if the input does not decide it.

    The goal is false if all claims are true. It is true if one claim is false. For example, the
    middle of a loop has other values too. This is a calculation and not a search.
    """
    values = [
        pair
        for parameter, argument in zip(parameters, arguments, strict=True)
        for pair in replacements(parameter, argument.value, claims.ctx)
    ]
    is_certain = True
    for claim in reversed(claims):  # the last claim is the opposite of the goal
        found = z3.simplify(z3.substitute(claim, *values))
        if z3.is_false(found):
            return True
        is_certain = is_certain and z3.is_true(found)
    return False if is_certain else None


def replacements(parameter: Parameter, value: Exact, state: Any) -> Iterator[tuple[Any, Any]]:
    """Return each constant of the problem that belongs to a parameter, with its exact value."""
    if parameter.none_symbol is not None:
        yield z3.Bool(parameter.none_symbol, state), z3.BoolVal(value is None, state)
    if value is not None:  # else the other constant has no meaning
        yield constant(parameter, state), literal(value, state)


def constant(parameter: Parameter, state: Any) -> Any:
    sort = z3.BoolSort(state) if parameter.type == "bool" else z3.IntSort(state)
    return z3.Const(parameter.symbol, sort)


def literal(value: Exact, state: Any) -> Any:
    return z3.BoolVal(value, state) if type(value) is bool else z3.IntVal(value, state)


def value_in(found: Any, parameter: Parameter) -> Any:
    """Return the value of a parameter in a z3 model, or NO_VALUE. This can add to the model."""
    if parameter.none_symbol is not None:
        is_none = found.eval(z3.Bool(parameter.none_symbol, found.ctx), model_completion=True)
        if z3.is_true(is_none):
            return None
    value = found.eval(constant(parameter, found.ctx), model_completion=True)
    if z3.is_int_value(value):
        number = number_from(value.as_string())
        return NO_VALUE if number is None else number
    return z3.is_true(value) if z3.is_true(value) or z3.is_false(value) else NO_VALUE


# --- Checks for both directions --------------------------------------------------------------


def problem_with(value: Any, parameter: Parameter) -> str | None:
    """Return the reason why a parameter cannot have this value."""
    name = parameter.name
    if parameter.type is None:
        return f"{name} has a type without exact values"
    if value is NO_VALUE:
        return f"{name} has no exact value"
    if value is None and parameter.none_symbol is not None:
        return None
    kind = type(value)  # `True` is also an `int` for `isinstance`
    if kind is not TYPES[parameter.type]:
        return f"{name} has another type than {parameter.type}"
    if not all(LIMITS[limit](value, bound) for limit, bound in parameter.limits):
        return f"{name} is outside of the limits of its type"
    if parameter.choices and value not in parameter.choices:
        return f"{name} is not one of the texts of its type"
    return None


def is_short(number: int) -> bool:
    return abs(number) < TOO_BIG


def number_from(text: Any) -> int | None:
    """Read the text of a number. Python accepts more forms, for example `1_0` and ` 1 `."""
    return int(text) if type(text) is str and NUMBER.fullmatch(text) else None


# --- Data ------------------------------------------------------------------------------------


def as_data(witness: Witness) -> dict[str, Any]:
    """Return a form for JSON. A number is a text, because other programs can round it."""
    return {
        "status": witness.status,
        "reason": witness.reason,
        "arguments": arguments_as_data(witness.arguments),
    }


def arguments_as_data(arguments: Iterable[Argument]) -> list[dict[str, Any]]:
    return [
        {
            "name": argument.name,
            "kind": argument.kind,
            "type": "None" if argument.value is None else type(argument.value).__name__,
            "value": str(argument.value) if type(argument.value) is int else argument.value,
        }
        for argument in arguments
    ]


def arguments_from(data: Any, parameters: Sequence[Parameter]) -> tuple[Argument, ...]:
    """Read the `arguments` of a report again.

    The parameters must come from the approved model. A report cannot say what is allowed.
    """
    return check_arguments(arguments_in(data), parameters)


def arguments_in(data: Any) -> tuple[Argument, ...]:
    """Read arguments without the parameters. So the names, types and limits can be wrong."""
    if type(data) is not list:
        raise WitnessError("expected a list of arguments")
    found = tuple(map(argument_in, data))
    if len({argument.name for argument in found}) != len(found):
        raise WitnessError("two arguments have the same name")
    return found


def argument_in(data: Any) -> Argument:
    if type(data) is not dict or data.keys() != {"name", "kind", "type", "value"}:
        raise WitnessError("an argument must have exactly a name, a kind, a type and a value")
    if not all(type(data[key]) is str for key in ("name", "kind", "type")):
        raise WitnessError("the name, the kind and the type of an argument must be texts")
    name, kind = data["name"], data["type"]
    if kind not in TYPES:
        raise WitnessError(f"{name} has another type than int, bool, str and None")
    value: Exact = number_from(data["value"]) if kind == "int" else data["value"]
    if type(value) is not TYPES[kind] or (type(value) is str and not is_text(value)):
        raise WitnessError(f"{name} has no exact value")
    return Argument(name, data["kind"], value)


def check_arguments(
    arguments: tuple[Argument, ...], parameters: Sequence[Parameter]
) -> tuple[Argument, ...]:
    """Return the arguments, if the parameters permit them."""
    if len(arguments) != len(parameters):
        raise WitnessError(f"expected {len(parameters)} arguments")
    for argument, parameter in zip(arguments, parameters, strict=True):
        if argument.name != parameter.name:
            raise WitnessError(f"{parameter.name}: another name than in the model")
        if argument.kind != parameter.kind:
            raise WitnessError(f"{parameter.name}: another kind than in the model")
        if problem := problem_with(argument.value, parameter):
            raise WitnessError(problem)
    return arguments


def as_call(arguments: Iterable[Argument]) -> tuple[list[Exact], dict[str, Exact]]:
    """Return the arguments by position and by name, for `function(*positions, **names)`."""
    positions, names = [], {}
    for argument in arguments:
        if argument.kind == "keyword_only":
            names[argument.name] = argument.value
        else:
            positions.append(argument.value)
    return positions, names
