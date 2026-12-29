"""What a function did: the value that it returned, or the error that it raised.

One process runs the function, and another one compares. So an outcome is data for JSON, and each
value has the name of its exact type. `True` and `1` are equal in Python, but not here.
"""

import re
from collections.abc import Sequence
from typing import Any

from pyfv.plain import DEEPEST, OTHER, RAISED, RETURNED, Data, OutcomeError, is_text

# Python writes and reads a number of this length without a change of its settings.
NUMBER = re.compile(r"0|-?[1-9][0-9]{0,4299}")


def check_outcome(data: Any) -> Data:
    """Return the data if it has exactly the form that this module writes."""
    if type(data) is not dict or len(data) != 1:
        raise OutcomeError("expected a returned value or a raised error")
    [(kind, content)] = data.items()
    if kind == RETURNED:
        check_value(content)
    elif kind != RAISED or not is_name(content):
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
            if kind == "str":
                is_correct = is_correct and is_text(value)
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
    return type(value) is str and value != "" and is_text(value)


def is_comparable(outcome: Data) -> bool:
    """Return True if each part of the returned value has a type that py-fv can compare."""

    def is_known(value: Data) -> bool:
        return value["type"] != OTHER and all(map(is_known, value.get("fields", {}).values()))

    return RETURNED in outcome and is_known(outcome[RETURNED])


def check_classes(model: Data, code: Data) -> None:
    """Stop if both results have a class with the same name, but py-fv knows only one of them."""

    def check(expected: Data, found: Data) -> None:
        name = expected.get("class")
        if name is None or name != found.get("class"):
            return
        if expected["type"] != found["type"]:
            raise OutcomeError(f"it is not certain that both functions use the same {name}")
        for field, value in expected.get("fields", {}).items():
            check(value, found["fields"].get(field, {}))

    if RETURNED in model and RETURNED in code:
        check(model[RETURNED], code[RETURNED])


def is_same(checked: Data, plain: Data) -> bool:
    """Return True if a process without py-fv had the same outcome.

    Such a process does not know if a class is exactly the one in its source file. So for a class
    that the checked process does not know, only the names can be equal.
    """

    def same(first: Data, second: Data) -> bool:
        if first["type"] == OTHER:
            return bool(first["class"] == second.get("class"))
        if first["type"] != "record" or second["type"] != "record":
            return first == second
        old, new = first["fields"], second["fields"]
        is_class = first["class"] == second["class"] and old.keys() == new.keys()
        return is_class and all(same(old[name], new[name]) for name in old)

    if RETURNED in checked and RETURNED in plain:
        return same(checked[RETURNED], plain[RETURNED])
    return checked == plain


def is_different(model: Data, code: Data, path: Sequence[str] = ()) -> bool:
    """Compare two outcomes, or only one field of the results.

    The model decides which fields exist. If the code returns something without the field, then
    this is a difference too.
    """
    if not path:
        return model != code
    expected, found = model.get(RETURNED), code.get(RETURNED)
    for name in path:
        if expected is None or name not in expected.get("fields", {}):
            raise OutcomeError(f"the result of the model has no field {'.'.join(path)}")
        is_same_class = found is not None and found.get("class") == expected["class"]
        found = found.get("fields", {}).get(name) if found and is_same_class else None
        expected = expected["fields"][name]
    return bool(expected != found)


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
