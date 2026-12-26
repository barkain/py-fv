"""Read the inputs for `--replay`, and save an input as a regression.

A file is a JSON report with a failed proof, or one saved input. Nothing in a file is trusted. The
model decides which arguments are possible, and no text becomes Python code.
"""

import hashlib
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NoReturn

from pyfv.outcome import Data, OutcomeError, check_outcome, is_comparable, is_different
from pyfv.solve import Answer, Problem, Status, combine
from pyfv.strict_json import decode

VERSION = 1
LARGEST = 100 * 2**20  # bytes of one file
HASH = re.compile(r"[0-9a-f]{64}")
FAILURES = (Status.REFUTED, Status.CONFLICT)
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


# The name of a goal, if it is inside a loop, and the field of the result that it compares.
type Goal = tuple[str, bool, tuple[str, ...] | None]


@dataclass(frozen=True, slots=True)
class Source:
    """The result of one case in a report."""

    file: str
    digest: str  # the hash of the file
    program: str | None
    goals: tuple[Goal, ...]


@dataclass(frozen=True, slots=True)
class Found:
    inputs: tuple[Input, ...]
    others: int  # saved inputs of other cases
    reports: tuple[Source, ...] = ()
    saved: dict[str, Input] = field(default_factory=dict)  # key -> a saved input of any case


def read_inputs(place: Path, case: str) -> Found:
    """Return each input of a case, from one file or from all `.json` files of a folder."""
    inputs, others, reports, known = list[Input](), 0, list[Source](), dict[str, Input]()
    for file in files_in(place):
        try:
            content = read(file)
            data = parsed(content)
            if "subjects" in data:
                digest = hashlib.sha256(content).hexdigest()
                found, report = from_report(str(file), digest, data, case)
                inputs += found
                reports += [report] if report else []
                continue
            saved = from_saved(str(file), data)
            key = key_of(data["case"], data["specification"], data["arguments"])
            if key in known:
                raise InputError(f"the same input as in {known[key].file}")
        except (InputError, OSError) as error:
            raise InputError(f"{file}: {error}") from error
        known[key] = saved
        if data["case"] == case:
            inputs.append(saved)
        else:
            others += 1
    return Found(tuple(inputs), others, tuple(reports), known)


def files_in(place: Path) -> list[Path]:
    """Return the file, or all `.json` files of the folder. Never leave out a part of a folder."""

    def stop(error: OSError) -> NoReturn:
        raise InputError(f"py-fv cannot read the complete folder: {error}") from error

    if not place.is_dir():
        return [place]
    found = []
    for folder, _, names in place.walk(on_error=stop):
        for file in (folder / name for name in names):
            is_input = file.suffix.lower() == ".json"
            # `walk` does not follow a link to a folder, because the path can have no end.
            if (is_input or file.is_symlink()) and not file.is_file():
                raise InputError(f"{file} is not a file, and py-fv does not follow it")
            found += [file] if is_input else []
    return sorted(found)


def read(file: Path) -> bytes:
    require(file.stat().st_size <= LARGEST, "the file is too large")
    return file.read_bytes()


def parsed(content: bytes) -> dict[str, Any]:
    try:
        data = decode(content)
    except ValueError as error:
        raise InputError(f"not a correct JSON file: {error}") from error
    require(type(data) is dict, "expected a JSON object")
    is_known = type(data.get("schema_version")) is int and data["schema_version"] == VERSION
    require(is_known, f"schema_version must be {VERSION}")
    found: dict[str, Any] = data
    return found


def require(is_correct: bool, reason: str) -> None:
    if not is_correct:
        raise InputError(reason)


# --- A report --------------------------------------------------------------------------------


def from_report(
    file: str, digest: str, report: dict[str, Any], case: str
) -> tuple[list[Input], Source | None]:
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
    if not subjects:
        return [], None
    [subject] = subjects
    proof = part(part(subject, "methods", dict), "prove", dict)
    if "goals" not in proof:  # no proof ran
        return [], None
    goals = part(proof, "goals", list)
    require(part(proof, "goal_count", int) == len(goals), "goal_count is not the number of goals")
    hashes = subject.get("fingerprints", {"specification": None, "program": None})
    specification, program = (hash_in(hashes, name) for name in ("specification", "program"))
    if specification is None:  # also in a report of an older version
        failed = [goal for goal in goals if part(goal, "status", str) in FAILURES]
        names = [part(goal, "name", str) for goal in failed]
        reason = "the report does not name the model"
        return [Input(file, None, None, None, reason, name) for name in names], None
    found, known = list[Input](), list[Goal]()
    for goal in goals:
        check_goal(goal)
        path = goal["result_path"]
        known.append((goal["name"], goal["is_inside_loop"], None if path is None else tuple(path)))
        if goal["status"] in FAILURES:
            why = arguments_of(goal)
            place = Input(file, specification, program, *why, goal["name"], tuple(path or ()))
            found.append(place)
    return found, Source(file, digest, program, tuple(known))


def check_goal(goal: Any) -> None:
    """Reject a goal whose parts do not belong together. py-fv never writes such a goal."""
    name, is_inside_loop = part(goal, "name", str), part(goal, "is_inside_loop", bool)
    path, witness = goal.get("result_path"), goal.get("witness")
    require({"result_path", "witness"} <= goal.keys(), f"{name}: a field is missing")
    is_path = type(path) is list and all(type(item) is str for item in path)
    require(path is None or is_path, f"{name}: result_path must contain texts")
    is_about_result = part(goal, "is_result", bool)
    require(is_about_result == is_path, f"{name}: is_result and result_path do not agree")
    answers = part(goal, "answers", dict)
    is_known = answers.keys() == {"z3", "cvc5"} and all(a in [*Answer] for a in answers.values())
    require(is_known, f"{name}: the answers of the solvers are not valid")
    first, second = Answer(answers["z3"]), Answer(answers["cvc5"])
    status = part(goal, "status", str)
    require(status == combine(first, second), f"{name}: the answers do not give {status}")
    is_refuted = Answer.REFUTED in (first, second)
    require(is_refuted == (witness is not None), f"{name}: the witness does not belong to {status}")
    if witness is not None:
        is_exact = part(witness, "status", str) == "candidate"
        require(not (is_exact and is_inside_loop), f"{name}: a loop has no exact input")


def arguments_of(goal: dict[str, Any]) -> tuple[Any, str | None]:
    """Return the arguments, or the reason why a comparison of results cannot confirm the goal."""
    witness = goal["witness"]
    if goal["result_path"] is None:
        return None, "the goal is not about the results"
    if witness["status"] != "candidate":
        return None, f"the goal has no exact input: {witness.get('reason')}"
    return part(witness, "arguments", list), None


def check_reports(found: Found, program: str | None, problems: Sequence[Problem]) -> None:
    """Compare each report about the present program with the goals that this program really has.

    Only then an input can confirm a goal. A person can still give a goal another status together
    with other answers. So a confirmation belongs to exactly one file (`Source.digest`).
    """
    goals = tuple((p.name, p.is_inside_loop, p.path if p.is_result else None) for p in problems)
    for report in found.reports:
        if report.program == program and report.goals != goals:
            reason = "its goals are not the goals of this program"
            raise InputError(f"{report.file}: {reason}. Write a new report with this py-fv")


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
    known: dict[str, Input],
    case: str,
    specification: str,
    arguments: Sequence[dict[str, Any]],
    expected: Data,
    origin: dict[str, Any],
) -> Path:
    """Write a regression, and return its file. Do not write an input that the folder contains.

    `known` has the content of the folder, because a person can give a file another name.
    """
    key = key_of(case, specification, arguments)
    if same := known.get(key):
        if same.expected is None or is_different(same.expected, expected):
            raise InputError(f"{same.file} has another result for the same input")
        return Path(same.file)
    name = re.sub(r"[^A-Za-z0-9_-]", "_", case)[:40]
    file = folder / f"{name}-{key[:16]}.json"
    content = {
        "schema_version": VERSION,
        "case": case,
        "specification": specification,
        "arguments": arguments,
        "expected": expected,
        "origin": origin,
    }
    text = json.dumps(content, indent=2) + "\n"
    folder.mkdir(parents=True, exist_ok=True)
    try:
        with file.open("x") as new:  # it never replaces a file
            new.write(text)
    except FileExistsError as error:
        reason = "it has another input, or another process saves inputs now"
        raise InputError(f"{file} exists: {reason}") from error
    except OSError:
        file.unlink(missing_ok=True)  # nobody must read a part of the file
        raise
    return file
