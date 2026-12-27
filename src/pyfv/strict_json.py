"""Read JSON without a loss, and make objects from it.

The reader of Python accepts two equal names in one object, and it forgets the first one. It accepts
`NaN`, which is not JSON. It also makes one character from two escaped surrogates. So two different
texts could become equal.
"""

import json
from contextlib import suppress
from dataclasses import is_dataclass
from functools import cache
from types import UnionType
from typing import Any, NoReturn, TypeAliasType, Union, get_args, get_origin, get_type_hints


class FormError(ValueError):
    """The data is JSON, but it does not have the correct form."""


def encode(content: Any) -> bytes:
    """Write data for another process of py-fv. Only `decode` can read each text."""
    return json.dumps(content, ensure_ascii=False).encode("utf-8", "surrogatepass")


def decode(data: bytes) -> Any:
    """Read the data of `encode`. Raise a ValueError if it is not valid."""
    return parse(data.decode("utf-8", "surrogatepass"))


def parse(text: str) -> Any:
    """Read one JSON text. Raise a ValueError if it is not valid."""
    try:
        return json.loads(text, object_pairs_hook=without_duplicates, parse_constant=no_constant)
    except RecursionError as error:
        raise ValueError("it has too many levels") from error


def no_constant(name: str) -> NoReturn:
    raise ValueError(f"{name} is not a value of JSON")


def without_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    found = dict(pairs)
    if len(found) != len(pairs):
        raise ValueError("a name appears two times in one object")
    return found


# --- The form of an object -------------------------------------------------------------------


def require(is_correct: bool, reason: str) -> None:
    if not is_correct:
        raise FormError(reason)


@cache
def hints_of(kind: Any) -> dict[str, Any]:
    return get_type_hints(kind)


def read_as(kind: Any, data: Any, place: str = "the data") -> Any:
    """Return an object of exactly this type. This is the opposite of `asdict` and JSON.

    A dataclass needs each of its fields, and no other one. `kind` can also be a tuple, a dictionary
    with texts as names, a union, `int`, `bool`, `str` and None.
    """
    if isinstance(kind, TypeAliasType):
        return read_as(kind.__value__, data, place)
    origin, parts = get_origin(kind), get_args(kind)
    if origin in (Union, UnionType):
        for part in parts[1:]:
            with suppress(FormError):
                return read_as(part, data, place)
        return read_as(parts[0], data, place)  # the first type is the usual one
    if type(data) is dict and is_dataclass(kind):
        make: Any = kind
        hints = hints_of(make)
        names = ", ".join(sorted(hints.keys() ^ data.keys(), key=str))
        require(not names, f"{place} has wrong or missing fields: {names}")
        return make(**{n: read_as(tp, data[n], f"{place}.{n}") for n, tp in hints.items()})
    if origin is dict and type(data) is dict:
        return {name: read_as(parts[1], part, f"{place}.{name}") for name, part in data.items()}
    if origin is tuple and type(data) is list:
        items = [parts[0]] * len(data) if parts[-1] is Ellipsis else parts
        require(len(items) == len(data), f"{place} must have {len(items)} parts")
        return tuple(read_as(tp, part, place) for tp, part in zip(items, data, strict=True))
    require(type(data) is kind, f"{place} has a wrong type")
    return data
