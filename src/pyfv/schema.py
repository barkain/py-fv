"""Check JSON data against the published schemas.

A reader that knows only some fields accepts a report that py-fv never writes. So the schemas are a
part of the program. This knows only the keywords that they use, and the tests compare it with
`jsonschema`. It is more exact in one point: `1.0` is not an integer, and `True` is not `1`.
"""

import json
import re
from functools import cache
from pathlib import Path
from types import NoneType
from typing import Any

from pyfv.strict_json import FormError

type Place = tuple[str | int, ...]

REPORT, INPUT = "report.schema.json", "input.schema.json"
ONLY_TEXT = {"$schema", "$id", "$defs", "title", "description"}
TYPES: dict[str, type] = {
    "object": dict,
    "array": list,
    "string": str,
    "integer": int,
    "boolean": bool,
    "null": NoneType,
}


class PlaceError(FormError):
    """One part of the data does not have the form of the schema."""

    def __init__(self, place: Place, reason: str, *, is_choice: bool = False) -> None:
        names = (f"[{part}]" if type(part) is int else f".{part}" for part in place)
        super().__init__(f"{''.join(names).removeprefix('.') or 'the file'} {reason}")
        # A constant often says which form it is, so a wrong constant can belong to another choice.
        self.weight = (not is_choice, len(place))


def check_form(data: Any, file: str) -> None:
    """Raise a FormError if the data does not have the form of a schema."""
    try:
        check(data, schema_in(file), file, ())
    except RecursionError as error:
        raise FormError("it has too many levels") from error


@cache
def schema_in(file: str) -> Any:
    return json.loads(Path(__file__).with_name(file).read_text(encoding="utf-8"))


def check(data: Any, schema: dict[str, Any], file: str, place: Place) -> None:
    for keyword, content in schema.items():
        match keyword:
            case "type":
                names = [content] if type(content) is str else content
                is_correct = any(type(data) is TYPES[name] for name in names)
                need(is_correct, place, f"must have the type {' or '.join(names)}")
            case "const" | "enum":
                values = [content] if keyword == "const" else content
                texts = [json.dumps(value) for value in values]  # `True` and `1` are equal
                if json.dumps(data) not in texts:
                    reason = f"must be {' or '.join(texts)}"
                    raise PlaceError(place, reason, is_choice=keyword == "const")
            case "pattern" if type(data) is str:
                # `$` also accepts a new line at the end.
                is_correct = re.search(content.replace("$", r"\Z"), data) is not None
                need(is_correct, place, f"must have the form {content}")
            case "minLength" if type(data) is str:
                need(len(data) >= content, place, "is too short")
            case "minItems" if type(data) is list:
                need(len(data) >= content, place, "is too short")
            case "minimum" if type(data) is int:
                need(data >= content, place, "is too small")
            case "required" if type(data) is dict:
                for name in content:
                    need(name in data, (*place, name), "is missing")
            case "properties" if type(data) is dict:
                for name, part in content.items():
                    if name in data:
                        check(data[name], part, file, (*place, name))
            case "additionalProperties" if type(data) is dict:
                for name in sorted(data.keys() - schema.get("properties", {}).keys()):
                    need(content is not False, (*place, name), "is not a known field")
                    check(data[name], content, file, (*place, name))
            case "items" if type(data) is list:
                for number, item in enumerate(data):
                    check(item, content, file, (*place, number))
            case "$ref":
                other, _, path = content.partition("#/")
                target = schema_in(other or file)
                for name in path.split("/"):
                    target = target[name]
                check(data, target, other or file, place)
            case "oneOf" | "anyOf":
                check_choice(data, content, file, place, is_exact=keyword == "oneOf")
            case "pattern" | "minLength" | "minItems" | "minimum" | "required" | "properties":
                pass  # the data has another type
            case "additionalProperties" | "items":
                pass
            case _ if keyword not in ONLY_TEXT:
                raise ValueError(f"py-fv does not know the keyword {keyword} of a schema")


def check_choice(
    data: Any, choices: list[dict[str, Any]], file: str, place: Place, *, is_exact: bool
) -> None:
    errors = []
    for choice in choices:
        try:
            check(data, choice, file, place)
        except PlaceError as error:
            errors.append(error)
    found = len(choices) - len(errors)
    if found == 0:  # the deepest error belongs to the form that agrees best
        raise max(errors, key=lambda error: error.weight)
    need(found == 1 or not is_exact, place, "has more than one form")


def need(is_correct: bool, place: Place, reason: str) -> None:
    if not is_correct:
        raise PlaceError(place, reason)
