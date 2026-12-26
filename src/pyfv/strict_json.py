"""Read JSON without a loss.

The reader of Python accepts two equal names in one object, and it forgets the first one. It also
makes one character from two escaped surrogates. So two different texts could become equal.
"""

import json
import re
from typing import Any

HASH = re.compile(r"[0-9a-f]{64}")


class FormError(ValueError):
    """The data is JSON, but it does not have the correct form."""


def encode(content: Any) -> bytes:
    """Write data for another process of py-fv. Only `decode` can read each text."""
    return json.dumps(content, ensure_ascii=False).encode("utf-8", "surrogatepass")


def decode(data: bytes) -> Any:
    """Read the data of `encode`, or a JSON file. Raise a ValueError if it is not valid."""
    try:
        return json.loads(
            data.decode("utf-8", "surrogatepass"), object_pairs_hook=without_duplicates
        )
    except RecursionError as error:
        raise ValueError("it has too many levels") from error


def without_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    found = dict(pairs)
    if len(found) != len(pairs):
        raise ValueError("a name appears two times in one object")
    return found


# --- The form of an object -------------------------------------------------------------------


def require(is_correct: bool, reason: str) -> None:
    if not is_correct:
        raise FormError(reason)


def part(data: Any, name: str, *kinds: type) -> Any:
    """Return a field. Its type must be exactly one of `kinds`, because `True` is also an `int`."""
    is_correct = type(data) is dict and name in data and type(data[name]) in kinds
    require(is_correct, f"{name} is missing or not valid")
    return data[name]


def texts_in(data: Any, name: str) -> tuple[str, ...]:
    texts = part(data, name, list)
    require(all(type(text) is str for text in texts), f"{name} must contain texts")
    return tuple(texts)


def hash_in(data: Any, name: str) -> str | None:
    value: str | None = part(data, name, str, type(None))
    require(value is None or HASH.fullmatch(value) is not None, f"{name} is not a hash")
    return value
