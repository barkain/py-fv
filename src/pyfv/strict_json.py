"""Read JSON without a loss.

The reader of Python accepts two equal names in one object, and it forgets the first one. It also
makes one character from two escaped surrogates. So two different texts could become equal.
"""

import json
from typing import Any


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
