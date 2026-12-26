"""Read the inputs for `--replay`, and save an input as a regression.

A file is a JSON report with a failed proof, or one saved input. Nothing in a file is trusted. The
model decides which arguments are possible, and no text becomes Python code.
"""

import hashlib
import json
import os
import re
import stat
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NoReturn

from z3 import Z3Exception

from pyfv.config import Case
from pyfv.outcome import Data, OutcomeError, check_outcome, is_comparable, is_different
from pyfv.proving import Translation
from pyfv.reports import Proof, check_proofs, proofs_in
from pyfv.solve import Check
from pyfv.strict_json import FormError, decode, hash_in, part, require
from pyfv.witness import WitnessStatus, arguments_as_data, arguments_in

VERSION = 1
LARGEST = 100 * 2**20  # bytes of one file
KEYS = {"schema_version", "case", "specification", "arguments", "expected", "origin"}
ONLY_SAVED = KEYS - {"schema_version"}  # a report has none of these fields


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
class Source:
    """A report with a proof of the case."""

    file: str
    digest: str  # the hash of the file
    proof: Proof


@dataclass(frozen=True, slots=True)
class Found:
    inputs: tuple[Input, ...]
    others: int  # inputs of other cases
    reports: tuple[Source, ...] = ()
    saved: dict[str, Input] = field(default_factory=dict)  # key -> a saved input of any case

    @property
    def used_reports(self) -> tuple[Source, ...]:
        """Return each report that gives an input."""
        files = {given.file for given in self.inputs}
        return tuple(report for report in self.reports if report.file in files)


def read_inputs(place: Path, case: str) -> Found:
    """Return each input of a case, from one file or from all `.json` files of a folder."""
    inputs, others, reports, known = list[Input](), 0, list[Source](), dict[str, Input]()
    for file in files_in(place):
        try:
            content = read(file)
            data = parsed(content)
            if ONLY_SAVED.isdisjoint(data):  # then it must be a report
                digest = hashlib.sha256(content).hexdigest()
                for proof in proofs_in(data):
                    given = inputs_of(str(file), proof)
                    if proof.name == case:
                        reports.append(Source(str(file), digest, proof))
                        inputs += given
                    else:
                        others += len(given)
                continue
            saved = from_saved(str(file), data)
            key = key_of(data["case"], data["specification"], data["arguments"])
            if key in known:
                raise InputError(f"the same input as in {known[key].file}")
        except (ValueError, OSError) as error:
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
        return [place]  # `read` rejects everything that is not a file
    found = []
    for folder, _, names in place.walk(on_error=stop):
        for file in (folder / name for name in names):
            is_input = file.name.lower().endswith(".json")  # `.json` alone has no `suffix`
            # `walk` does not follow a link to a folder, because the path can have no end.
            if (is_input or file.is_symlink()) and not file.is_file():
                raise InputError(f"{file} is not a file, and py-fv does not follow it")
            found += [file] if is_input else []
    return sorted(found)


def read(file: Path) -> bytes:
    """Read a file. A pipe or a device can have no end, so look at what py-fv really opened."""
    with os.fdopen(os.open(file, os.O_RDONLY | os.O_NONBLOCK), "rb") as opened:
        require(stat.S_ISREG(os.fstat(opened.fileno()).st_mode), "it is not a file")
        content = opened.read(LARGEST + 1)  # some files of the system have a wrong size
    require(len(content) <= LARGEST, "the file is too large")
    return content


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


# --- A report --------------------------------------------------------------------------------


def inputs_of(file: str, proof: Proof) -> list[Input]:
    """Return one input for each goal that a solver refuted.

    Each goal stays in the list, also without arguments. So a confirmed goal never hides another
    one that nobody can confirm.
    """
    found = []
    for check in proof.failures:
        arguments, problem = arguments_of(proof, check)
        hashes = proof.specification, proof.program
        found.append(Input(file, *hashes, arguments, problem, check.name, check.path))
    return found


def arguments_of(proof: Proof, check: Check) -> tuple[Any, str | None]:
    """Return the arguments, or the reason why a comparison of results cannot confirm the goal."""
    if proof.specification is None:  # also in a report of an older version
        return None, "the report does not name the model"
    if not check.is_result:
        return None, "the goal is not about the results"
    witness = check.witness
    if witness is None or witness.status is not WitnessStatus.CANDIDATE:
        return None, f"the goal has no exact input: {witness and witness.reason}"
    return arguments_as_data(witness.arguments), None


def check_reports(found: Found, case: Case, program: str | None, translation: Translation) -> None:
    """Compare each report about the present program with the goals that this program really has.

    Only then an input can confirm a goal. A person can still change all parts of a goal together.
    So a confirmation belongs to exactly one file (`Source.digest`).
    """
    proofs = {
        report.file: report.proof
        for report in found.reports
        if program is not None and report.proof.program == program
    }
    try:
        check_proofs(proofs, case, translation)
    except (FormError, Z3Exception) as error:
        raise InputError(str(error)) from error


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
    arguments_in(data["arguments"])
    return Input(file, specification, program, data["arguments"], expected=expected)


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
