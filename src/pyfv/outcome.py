"""What a function did: the value that it returned, or the error that it raised.

One process runs the function, and another one compares. So an outcome is data for JSON, and each
value has the name of its exact type. `True` and `1` are equal in Python, but not here.
"""

import re
from collections.abc import Sequence
from typing import Any

type Data = dict[str, Any]

RETURNED, RAISED = "returned", "raised"
OTHER = "other"  # a value of a type that py-fv cannot compare
DEEPEST = 20  # records inside of records
# Python writes and reads a number of this length without a change of its settings.
NUMBER = re.compile(r"0|-?[1-9][0-9]{0,4299}")


class OutcomeError(ValueError):
    """The data does not describe an outcome."""


# --- In the process of the project -----------------------------------------------------------


def returned(value: Any) -> Data:
    return {RETURNED: value_as_data(value)}


def raised(error: BaseException) -> Data:
    """Describe an error by its exact class. Its text can be different each time."""
    return {RAISED: name_of(type(error))}


def value_as_data(value: Any, depth: int = 0) -> Data:
    """Describe a value. This does not call a method of the project."""
    kind = type(value)
    if kind is bool or kind is str:
        return {"type": kind.__name__, "value": value}
    if kind is int:
        return {"type": "int", "value": str(value)}
    fields = vars(kind).get("__dataclass_fields__")
    if type(fields) is not dict or depth == DEEPEST:
        return {"type": OTHER, "class": name_of(kind)}
    parts = {name: object.__getattribute__(value, name) for name in fields}
    return {
        "type": "record",
        "class": name_of(kind),
        "fields": {name: value_as_data(part, depth + 1) for name, part in parts.items()},
    }


def name_of(cls: type) -> str:
    return f"{cls.__module__}.{cls.__qualname__}"


# --- In the process of the checker -----------------------------------------------------------


def check_outcome(data: Any) -> Data:
    """Return the data if it has exactly the form that this module writes."""
    if type(data) is not dict or len(data) != 1:
        raise OutcomeError("expected a returned value or a raised error")
    [(kind, content)] = data.items()
    if kind == RETURNED:
        check_value(content)
    elif kind != RAISED or type(content) is not str or not content:
        raise OutcomeError("expected a returned value or a raised error")
    found: Data = data
    return found


def check_value(data: Any, depth: int = 0) -> None:
    kind = data.get("type") if type(data) is dict else None
    match kind:
        case "bool" | "str" | "int":
            value = data.get("value")
            is_correct = type(value) is (bool if kind == "bool" else str)
            if kind == "int":
                is_correct = is_correct and NUMBER.fullmatch(value) is not None
            keys = {"type", "value"}
        case "other":
            is_correct, keys = is_name(data.get("class")), {"type", "class"}
        case "record" if depth < DEEPEST:
            fields = data.get("fields")
            is_correct = is_name(data.get("class")) and type(fields) is dict
            for part in fields.values() if type(fields) is dict else ():
                check_value(part, depth + 1)
            keys = {"type", "class", "fields"}
        case _:
            is_correct, keys = False, set()
    if not is_correct or data.keys() != keys:
        raise OutcomeError("a value does not have the form of its type")


def is_name(value: Any) -> bool:
    return type(value) is str and value != ""


def is_comparable(outcome: Data) -> bool:
    """Return True if each part of the returned value has a type that py-fv can compare."""

    def is_known(value: Data) -> bool:
        return value["type"] != OTHER and all(map(is_known, value.get("fields", {}).values()))

    return RETURNED in outcome and is_known(outcome[RETURNED])


def is_different(first: Data, second: Data, path: Sequence[str] = ()) -> bool:
    """Compare two outcomes, or only one field of the results.

    If a result does not have the field, then the difference comes before it.
    """
    if RAISED in first or RAISED in second:
        return first != second
    ours, theirs = first[RETURNED], second[RETURNED]
    for name in path:
        is_same_class = ours["type"] == theirs["type"] and ours.get("class") == theirs.get("class")
        if not is_same_class or not (name in ours.get("fields", {}) and name in theirs["fields"]):
            break
        ours, theirs = ours["fields"][name], theirs["fields"][name]
    return bool(ours != theirs)


def shown(outcome: Data) -> str:
    """Describe an outcome for a person."""
    if RAISED in outcome:
        return f"raises {outcome[RAISED].removeprefix('builtins.')}"
    return f"returns {value_shown(outcome[RETURNED])}"


def value_shown(value: Data) -> str:
    match value["type"]:
        case "record":
            parts = (f"{name}={value_shown(part)}" for name, part in value["fields"].items())
            return f"{value['class'].rpartition('.')[2]}({', '.join(parts)})"
        case "other":
            return f"a value of the type {value['class'].removeprefix('builtins.')}"
        case "str":
            return ascii(value["value"])
    return str(value["value"])
