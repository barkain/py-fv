"""Run one function of the project without py-fv, as a program in production does.

For its own work, py-fv loads many modules of Python. So an `import` that is missing in the project
can work in a process of py-fv. Here it cannot. This file only uses modules that Python always
loads at its start, and other parts of py-fv can import this file.
"""

import marshal
import os
import sys

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import Any

type Data = dict[str, Any]

RETURNED, RAISED = "returned", "raised"
OTHER = "other"  # a value that py-fv cannot compare
DEEPEST = 20  # records inside of records


class OutcomeError(ValueError):
    """The data does not describe an outcome."""


def returned(value: object, is_known: "Callable[[type], bool]") -> Data:
    """Describe a returned value.

    `is_known` tells if a class is exactly the one in its source file. Two processes can only
    compare the names of their classes, and one name can belong to two classes. For example, after
    `importlib.reload`, two records with equal fields are not equal.
    """
    return {RETURNED: value_as_data(value, is_known)}


def raised(error: BaseException) -> Data:
    """Describe an error by its exact class. Its text can be different each time."""
    return {RAISED: name_of(type(error))}


def value_as_data(value: object, is_known: "Callable[[type], bool]", depth: int = 0) -> Data:
    """Describe a value. This does not call a method of the project."""
    kind = type(value)
    if isinstance(value, str) and kind is str and not is_text(value):
        return {"type": OTHER, "class": "builtins.str with a surrogate"}
    if kind is bool or kind is str:
        return {"type": kind.__name__, "value": value}
    if kind is int:
        return {"type": "int", "value": str(value)}
    fields = vars(kind).get("__dataclass_fields__")
    if type(fields) is not dict or depth == DEEPEST or not is_known(kind):
        return {"type": OTHER, "class": name_of(kind)}
    try:
        parts = {name: object.__getattribute__(value, name) for name in fields}
    except AttributeError as error:  # for example, from `object.__new__`
        raise OutcomeError(f"a field of {name_of(kind)} has no value") from error
    return {
        "type": "record",
        "class": name_of(kind),
        "fields": {name: value_as_data(part, is_known, depth + 1) for name, part in parts.items()},
    }


def is_text(value: str) -> bool:
    """Return True for a real text. A file with a part of a character can change its meaning."""
    try:
        value.encode()
    except UnicodeEncodeError:
        return False
    return True


def name_of(cls: type) -> str:
    return f"{cls.__module__}.{cls.__qualname__}"


def set_limits(limits: dict[int, int]) -> None:
    """Set limits that the project cannot remove."""
    import resource  # Windows does not have it, and the checker reads this file too

    for kind, limit in limits.items():
        _, most = resource.getrlimit(kind)
        limit = limit if most == resource.RLIM_INFINITY else min(limit, most)
        resource.setrlimit(kind, (limit, limit))
    del sys.modules["resource"]  # the project must import it itself


def main(request: str, answer: str) -> None:
    with open(request, "rb") as file:
        number, path, limits, module, name, calls = marshal.load(file)
    set_limits(limits)
    sys.argv[:] = ["pyfv"]
    sys.path[:] = path
    sys.pycache_prefix = f"{request}.cache"  # an old file with bytecode can be wrong
    process = os.getpid()
    __import__(module)
    function = getattr(sys.modules[module], name)
    outcomes = [outcome_of(function, *call) for call in calls]
    if os.getpid() != process:  # `os.fork` made a second process
        os._exit(1)
    import json  # from here, the project does not run any more

    with open(f"{answer}.part", "w", encoding="ascii") as file:
        json.dump({"trial": number, "outcomes": outcomes, "used": {}}, file)
    os.replace(f"{answer}.part", answer)
    os._exit(0)  # do not wait for the threads of the project


def outcome_of(function: "Any", positions: "list[Any]", names: "dict[str, Any]") -> Data:
    try:
        value = function(*positions, **names)
    except BaseException as error:
        return raised(error)
    return returned(value, lambda _: True)  # another process has checked the classes


if __name__ == "__main__":
    main(*sys.argv[1:])
