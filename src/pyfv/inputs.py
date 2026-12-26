"""Read the inputs for `--replay`, and save an input as a regression.

A file is a JSON report with a failed proof, or one saved input. Nothing in a file is trusted. The
model decides which arguments are possible, and no text becomes Python code.
"""

import hashlib
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pyfv.outcome import Data, OutcomeError, check_outcome, is_comparable

VERSION = 1
LARGEST = 100 * 2**20  # bytes of one file
HASH = re.compile(r"[0-9a-f]{64}")
KEYS = {"schema_version", "case", "specification", "arguments", "expected", "origin"}


class InputError(ValueError):
    """A file does not have the correct form."""


@dataclass(frozen=True, slots=True)
class Input:
    """One failed goal of a report, or one saved input."""

    file: str
    specification: str | None  # the hash for which the input was found
    program: str | None  # the hash of the program that failed
    arguments: Any = None  # not checked, because this needs the parameters of the model
    problem: str | None = None  # why there are no arguments
    goal: str | None = None  # None for a saved input
    path: tuple[str, ...] = ()  # the field of the result that the goal compares
    expected: Data | None = None  # what the model did, for a saved input


@dataclass(frozen=True, slots=True)
class Found:
    inputs: tuple[Input, ...]
    others: int  # saved inputs of other cases


def read_inputs(place: Path, case: str) -> Found:
    """Return each input of a case, from one file or from all `.json` files of a folder."""
    files = sorted(place.rglob("*.json")) if place.is_dir() else [place]
    inputs, others, known = list[Input](), 0, dict[str, Path]()
    for file in files:
        try:
            data = read(file)
            if "subjects" in data:
                inputs += from_report(str(file), data, case)
                continue
            saved = from_saved(str(file), data)
            key = key_of(data["case"], data["specification"], data["arguments"])
            require(key not in known, f"the same input as in {known.get(key)}")
        except (InputError, OSError) as error:
            raise InputError(f"{file}: {error}") from error
        known[key] = file
        if data["case"] == case:
            inputs.append(saved)
        else:
            others += 1
    return Found(tuple(inputs), others)


def read(file: Path) -> dict[str, Any]:
    require(file.stat().st_size <= LARGEST, "the file is too large")
    try:
        data = json.loads(file.read_bytes().decode(), object_pairs_hook=without_duplicates)
    except (ValueError, RecursionError) as error:
        raise InputError(f"not a correct JSON file: {error}") from error
    require(type(data) is dict, "expected a JSON object")
    is_known = type(data.get("schema_version")) is int and data["schema_version"] == VERSION
    require(is_known, f"schema_version must be {VERSION}")
    found: dict[str, Any] = data
    return found


def without_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    found = dict(pairs)
    require(len(found) == len(pairs), "a name appears two times in one object")
    return found


def require(is_correct: bool, reason: str) -> None:
    if not is_correct:
        raise InputError(reason)


# --- A report --------------------------------------------------------------------------------


def from_report(file: str, report: dict[str, Any], case: str) -> list[Input]:
    """Return one input for each goal that a solver refuted.

    Each goal stays in the list, also without arguments. So a confirmed goal never hides another
    one that nobody can confirm.
    """
    subjects = [
        subject
        for subject in part(report, "subjects", list)
        if (part(subject, "kind", str), part(subject, "name", str)) == ("case", case)
    ]
    require(len(subjects) < 2, f"it contains {case} two times")
    found = []
    for subject in subjects:
        proof = part(part(subject, "methods", dict), "prove", dict)
        hashes = subject.get("fingerprints") or {"specification": None, "program": None}
        specification, program = (hash_in(hashes, name) for name in ("specification", "program"))
        for goal in part(proof, "goals", list) if "goals" in proof else []:
            if part(goal, "status", str) not in ("refuted", "conflict"):
                continue
            arguments, problem = arguments_of(goal, knows_model=specification is not None)
            path = tuple(goal.get("result_path") or ())
            require(all(type(name) is str for name in path), "result_path must contain texts")
            name = part(goal, "name", str)
            found.append(Input(file, specification, program, arguments, problem, name, path))
    return found


def arguments_of(goal: dict[str, Any], *, knows_model: bool) -> tuple[Any, str | None]:
    """Return the arguments, or the reason why a comparison of results cannot confirm the goal."""
    if not knows_model or goal.get("witness") is None or "result_path" not in goal:
        return None, "the report has no witness for this goal, or does not name the model"
    witness = part(goal, "witness", dict)
    if goal["result_path"] is None:
        return None, "the goal is not about the results"
    if part(witness, "status", str) != "candidate":
        return None, f"the goal has no exact input: {witness.get('reason')}"
    return part(witness, "arguments", list), None


def part(data: Any, name: str, kind: type) -> Any:
    require(type(data) is dict and type(data.get(name)) is kind, f"{name} is missing or not valid")
    return data[name]


def hash_in(data: Any, name: str) -> str | None:
    require(type(data) is dict and name in data, f"{name} is missing")
    value = data[name]
    is_hash = value is None or (type(value) is str and HASH.fullmatch(value) is not None)
    require(is_hash, f"{name} is not a hash")
    found: str | None = value
    return found


# --- A saved input ---------------------------------------------------------------------------


def from_saved(file: str, data: dict[str, Any]) -> Input:
    require(data.keys() == KEYS, f"expected exactly the fields {', '.join(sorted(KEYS))}")
    part(data, "case", str)
    specification = hash_in(data, "specification")
    require(specification is not None, "specification is not a hash")
    try:
        expected = check_outcome(data["expected"])
    except OutcomeError as error:
        raise InputError(f"expected: {error}") from error
    require(is_comparable(expected), "expected: the model must return a value")
    program = hash_in(part(data, "origin", dict), "program")
    arguments = part(data, "arguments", list)
    return Input(file, specification, program, arguments, expected=expected)


def key_of(case: str, specification: str, arguments: Any) -> str:
    """The same input for the same model is one regression."""
    text = json.dumps([case, specification, arguments], sort_keys=True)
    return hashlib.sha256(text.encode()).hexdigest()


def save(
    folder: Path,
    case: str,
    specification: str,
    arguments: Sequence[dict[str, Any]],
    expected: Data,
    origin: dict[str, Any],
) -> Path:
    """Write a regression, and return its file. The same input is not written again."""
    key = key_of(case, specification, arguments)
    name = re.sub(r"[^A-Za-z0-9_-]", "_", case)[:40]
    file = folder / f"{name}-{key[:16]}.json"
    if file.exists():
        return file
    content = {
        "schema_version": VERSION,
        "case": case,
        "specification": specification,
        "arguments": arguments,
        "expected": expected,
        "origin": origin,
    }
    folder.mkdir(parents=True, exist_ok=True)
    unfinished = folder / f".{file.name}.part"  # nobody must read a part of the file
    unfinished.write_text(json.dumps(content, indent=2) + "\n")
    unfinished.replace(file)
    return file
