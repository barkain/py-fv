"""Read the inputs for `--replay`, and save an input as a regression.

A file is a JSON report with a failed proof, or one saved input. Nothing in a file is trusted. The
model decides which arguments are possible, and no text becomes Python code.
"""

import hashlib
import json
import os
import re
import stat
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field, replace
from itertools import chain, count
from pathlib import Path
from typing import Any, NoReturn

from pyfv.config import Case
from pyfv.outcome import check_outcome, is_comparable, is_different
from pyfv.plain import Data, OutcomeError
from pyfv.proving import Report, Translation, field_in, name_of_goal
from pyfv.reports import (
    Proof,
    arguments_of,
    check_proofs,
    check_signature,
    failed_tests_in,
    functions_in,
    proofs_in,
)
from pyfv.schema import INPUT, check_form
from pyfv.solve import Check, Status
from pyfv.strict_json import FormError, parse, require
from pyfv.versions import Versions, check_saved, versions_in
from pyfv.witness import Argument, WitnessError, WitnessStatus, arguments_in, check_arguments
from pyfv.worker import Identity

VERSION = 1
LARGEST = 100 * 2**20  # bytes of one file
# A report has none of these fields. So a file with one of them must be a complete saved input.
ONLY_SAVED = {"case", "specification", "arguments", "expected", "origin"}


class InputError(ValueError):
    """A file does not have the correct form."""


@dataclass(frozen=True, slots=True)
class Reported:
    """What a saved input says about one report: its goals failed for the same input."""

    digest: str  # the hash of the file
    program: str
    fields: tuple[tuple[str, ...], ...]  # of the result, one for each goal


@dataclass(frozen=True, slots=True)
class Input:
    """One failed goal of a report, or one saved input.

    `goal` and `expected` are None for a proof that failed without any goal, and for a failed test.
    """

    file: str
    case: str  # the name in the file
    specification: str | None  # the hash for which the input was found
    program: str | None  # the hash of the program that failed
    functions: Case  # the functions for which the input was found
    # Not compared with the parameters of the model yet. None if the file has no exact input.
    arguments: tuple[Argument, ...] | None = None
    problem: str | None = None  # why no comparison of results is possible
    goal: str | None = None  # None for a saved input
    path: tuple[str, ...] = ()  # the field of the result that the goal compares
    expected: Data | None = None  # what the model did, for a saved input
    code: Data | None = None  # what the program did, if a saved input says it
    reported: tuple[Reported, ...] = ()  # the reports of a saved input

    def failed_fields(self, identity: Identity) -> list[tuple[str, ...] | None]:
        """Return each difference of the present program for this input, as the file says it.

        A difference is in one field of the result. None says only that the results are different.
        A saved input names the program that ran, and also the program of each report. A failed goal
        about an argument is no difference.
        """
        if self.specification != identity.specification or self.problem is not None:
            return []
        found = [None if self.goal is None else self.path]
        return [
            *(found if identity.is_program(self.program) else []),
            *(f for r in self.reported if identity.is_program(r.program) for f in r.fields),
        ]


@dataclass(frozen=True, slots=True)
class Source:
    """One proof in a report. The report can contain several ones."""

    file: str
    digest: str  # the hash of the file
    proof: Proof


@dataclass(frozen=True, slots=True)
class Unused:
    """An input that did not run. It is about another case, or it is in the folder of `--save`."""

    file: str
    case: str
    goal: str | None
    # The file has the functions that are registered for this case now. If not, nobody can know if
    # the name of the case is still the original one.
    is_current: bool


@dataclass(frozen=True, slots=True)
class Found:
    inputs: tuple[Input, ...]
    others: tuple[Input, ...]  # they do not run: of other cases, or in the folder of `--save`
    reports: tuple[Source, ...] = ()  # the proofs of all cases
    saved: dict[str, Input] = field(default_factory=dict)  # key -> a saved input of any case
    # Each exact input that this run read -> its file, also for another case or an older model.
    arguments: dict[tuple[Argument, ...], str] = field(default_factory=dict)
    digests: dict[str, str] = field(default_factory=dict)  # the hash of each file -> its name

    @property
    def used_reports(self) -> tuple[Source, ...]:
        """Return each report that gives an input, with its proof of the case."""
        used = {(given.file, given.case) for given in self.inputs}
        return tuple(r for r in self.reports if (r.file, r.proof.name) in used)

    def __or__(self, other: "Found") -> "Found":
        """Return everything from both places. One place can be a part of the other one."""
        known = {Path(given.file).resolve() for given in (*self.inputs, *self.others)}
        new = [g for g in (*other.inputs, *other.others) if Path(g.file).resolve() not in known]
        return Found(
            self.inputs,
            (*self.others, *new),
            (*self.reports, *other.reports),
            arguments=self.arguments | other.arguments,
            digests=other.digests | self.digests,
        )

    def unused(self, cases: Mapping[str, Case]) -> tuple[Unused, ...]:
        return tuple(
            Unused(given.file, given.case, given.goal, given.functions == cases[given.case])
            for given in self.others
        )


def read_inputs(place: Path, name: str, cases: Mapping[str, Case]) -> Found:
    """Return each input of a case, from one file or from all `.json` files of a folder.

    `cases` has all registered cases. A file with another name for its case would lose its inputs
    without a message, so each name must be registered.
    """
    inputs, reports, known = list[Input](), list[Source](), dict[str, Input]()
    exact, digests = dict[tuple[Argument, ...], str](), dict[str, str]()
    for file in files_in(place):
        try:
            content = read(file)
            data = parsed(content)
            digests[digest := hashlib.sha256(content).hexdigest()] = str(file)
            if ONLY_SAVED.isdisjoint(data):  # then it must be a report
                proofs = proofs_in(data)
                check_names(data, name, cases)
                reports += [Source(str(file), digest, proof) for proof in proofs]
                inputs += [given for proof in proofs for given in inputs_of(str(file), proof)]
                inputs += [
                    Input(str(file), test.name, None, None, test.functions, problem=test.problem)
                    for test in failed_tests_in(data)
                ]
                exact |= dict.fromkeys(arguments_of(data), str(file))
                continue
            saved = from_saved(str(file), data)
            require(saved.case in cases, f"the case {saved.case} is not registered")
            key = key_of(saved.case, data["specification"], data["arguments"])
            if key in known:
                raise InputError(f"the same input as in {known[key].file}")
        except (ValueError, OSError) as error:
            raise InputError(f"{file}: {error}") from error
        known[key] = saved
        inputs.append(saved)
        exact[saved.arguments or ()] = str(file)
    own = tuple(given for given in inputs if given.case == name)
    others = tuple(given for given in inputs if given.case != name)
    return Found(own, others, tuple(reports), known, exact, digests)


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
        data = parse(content.decode())
    except ValueError as error:
        raise InputError(f"not a correct JSON file: {error}") from error
    require(type(data) is dict, "expected a JSON object")
    is_known = type(data.get("schema_version")) is int and data["schema_version"] == VERSION
    require(is_known, f"schema_version must be {VERSION}")
    found: dict[str, Any] = data
    return found


# --- A report --------------------------------------------------------------------------------


def check_names(report: dict[str, Any], name: str, cases: Mapping[str, Case]) -> None:
    """Reject a report that perhaps contains the case with another name, or not any more."""
    found = {subject["name"] for subject in report["subjects"] if subject["kind"] == "case"}
    for other in sorted(found - cases.keys()):
        raise InputError(f"the case {other} is not registered")
    is_about_it = report["run"]["options"]["only"] in (None, name)
    require(name in found or not is_about_it, f"it has no result for {name}")


def inputs_of(file: str, proof: Proof) -> list[Input]:
    """Return one input for each goal that is not proved, also without arguments.

    So a confirmed goal never hides another one that nobody can confirm. A proof that failed without
    any goal gives one input too. So a file disappears only if it says that the case is proved.
    """
    origin = file, proof.name, proof.specification, proof.program, proof.functions
    if proof.problem is not None:
        return [Input(*origin, problem=proof.problem)]
    found = []
    for check in proof.report.failures:
        witness, problem = check.witness, problem_with(proof, check)
        is_exact = witness is not None and witness.status is WitnessStatus.CANDIDATE
        arguments = witness.arguments if witness and is_exact else None
        found.append(Input(*origin, arguments, problem, check.name, check.path))
    return found


def problem_with(proof: Proof, check: Check) -> str | None:
    """Return the reason why a comparison of results cannot confirm the goal."""
    if proof.specification is None:  # also in a report of an older version
        return "the report does not name the model"
    if check.status is Status.OPEN:
        return "the goal is open: no solver refuted it, and at least one gave no answer"
    if not check.is_result:
        return "the goal is not about the results"
    reason = check.witness and check.witness.reason
    return None if reason is None else f"the goal has no exact input: {reason}"


def check_reports(
    found: Found, name: str, cases: Mapping[str, Case], identity: Identity, proof: Translation
) -> tuple[Input, ...]:
    """Compare the files with each other and with the present program.

    Return the inputs that do not run. If one is about the present functions, but without a hash or
    with other rules, then it gets the hashes of the present case.

    A hash says what a proof or a saved input is about, and not the name of its case. Two cases can
    have the same functions.

    A report about this program must contain the goals that the program really has. Only then an
    input can confirm a goal. A person can still change all parts of a goal together. So a
    confirmation belongs to exactly one file (`Source.digest`).
    """
    case, everything = cases[name], (*found.inputs, *found.others)
    present = Proof(name, case, Report(()), None, identity.specification, identity.program)
    try:
        versions = versions_in(case, present, ((Path(r.file), r.proof) for r in found.reports))
        for given in everything:
            if given.expected is not None and given.specification is not None:
                hashes = given.specification, given.program
                check_saved(given.file, given.functions, *hashes, versions)
            if given.functions == case and cases[given.case] != case:  # nothing would use it
                reason = f"{given.case} is the wrong name for the case {name}"
                raise InputError(f"{given.file}: {reason}")
        check_origins(everything, found.reports, found.digests)
        others = tuple(inputs_without_run(found, versions, identity))
        check_results((*found.inputs, *others))
        check_goals((*found.inputs, *others), identity, proof)
        check_present(found, others, versions, identity, proof)
    except FormError as error:
        raise InputError(str(error)) from error
    return others


def check_present(
    found: Found,
    others: Iterable[Input],
    versions: Versions,
    identity: Identity,
    goals: Translation,
) -> None:
    """Compare each proof that is related to the present program with its goals and signature."""
    parameters, inputs = identity.parameters or (), dict[tuple[Argument, ...], str]()
    for arguments, name in found.arguments.items():
        # Only the values are important. Another function can have more parameters or other kinds.
        values = {argument.name: argument.value for argument in arguments}
        with suppress(WitnessError, KeyError):  # this function cannot have such arguments
            own = tuple(Argument(p.name, p.kind, values[p.name]) for p in parameters)
            inputs[check_arguments(own, parameters)] = name
    proofs = [(report.file, report.proof) for report in found.reports]
    present = [(file, proof) for file, proof in proofs if identity.is_program(proof.program)]
    related = [
        (file, proof)
        for file, proof in proofs
        if proof.report.checks and not identity.is_program(proof.program)
        if versions.is_present(Path(file), proof.functions, "code", "model")
    ]
    check_proofs(present, inputs, differences_in(others, identity), goals, related)
    same_signature = [
        (file, proof)
        for file, proof in proofs
        if versions.has_signature(Path(file), proof.functions.model)
    ]
    check_signature(same_signature, parameters, identity.fields)


def inputs_without_run(found: Found, versions: Versions, identity: Identity) -> Iterator[Input]:
    """Return each input that no run uses. The present hashes replace the ones of other rules."""
    own = [given for given in found.inputs if given.specification == identity.specification]
    running = {(given.file, given.case) for given in own}
    for source in found.reports:
        file, proof = Path(source.file), source.proof
        if (source.file, proof.name) in running:
            continue
        if versions.is_present(file, proof.functions, "model"):
            proof = replace(proof, specification=identity.specification)
            if versions.is_present(file, proof.functions, "code"):
                proof = replace(proof, program=identity.program)
        yield from inputs_of(source.file, proof)
    for given in (*found.inputs, *found.others):
        if given.expected is None or (given.file, given.case) in running:
            continue
        if versions.is_present(given.specification, given.functions, "model"):
            yield with_present_hashes(given, versions, identity)
        else:
            yield given


def with_present_hashes(given: Input, versions: Versions, identity: Identity) -> Input:
    """Return a saved input about the present model. Its programs can have the present code."""

    def program_of(digest: str) -> str:
        return identity.program if identity.program and versions.is_program(digest) else digest

    program = given.program and program_of(given.program)
    reported = tuple(replace(r, program=program_of(r.program)) for r in given.reported)
    return replace(given, specification=identity.specification, program=program, reported=reported)


def check_results(inputs: Iterable[Input]) -> None:
    """The same model or program gives one result for one input. Only a saved input has results."""
    known = dict[tuple[str | None, str, frozenset[Argument]], tuple[str, Data]]()
    for given in inputs:
        exact = frozenset(given.arguments or ())
        results = {"model": given.expected} | ({given.program: given.code} if given.program else {})
        for function, result in results.items():
            if result is None:
                continue
            question = given.specification, function, exact
            file, first = known.setdefault(question, (given.file, result))
            if first != result:
                raise InputError(f"{file} and {given.file} have different results for one input")


def check_origins(
    inputs: Iterable[Input], reports: Iterable[Source], digests: Mapping[str, str]
) -> None:
    """Compare each saved input with the reports that it names, if they are here.

    A person can renew an input for another model. Then only its arguments can be different.
    `digests` has the hash and the name of each file, also of a file without any proof.
    """
    proofs = dict[str, list[Source]]()
    for report in reports:
        proofs.setdefault(report.digest, []).append(report)

    def is_from(given: Input, origin: Reported, proof: Proof) -> bool:
        failed = {goal.path: goal for goal in inputs_of("", proof) if goal.problem is None}
        if proof.program != origin.program or not failed.keys() >= {*origin.fields}:
            return False
        is_renewed = given.specification != proof.specification
        return is_renewed or all(failed[f].arguments == given.arguments for f in origin.fields)

    for given in inputs:
        for origin in given.reported:
            known = proofs.get(origin.digest, [])
            is_here = origin.digest in digests
            if is_here and not any(is_from(given, origin, report.proof) for report in known):
                reason = f"{digests[origin.digest]} does not have these failed goals for its input"
                raise InputError(f"{given.file}: {reason}")


def check_goals(inputs: Iterable[Input], identity: Identity, proof: Translation) -> None:
    """If a saved input names a goal of the present program, then the program must have it."""
    goals = {problem.path for problem in proof.problems if problem.is_result}
    for given in inputs:
        fields = given.failed_fields(identity) if given.reported else []
        for path in (path for path in fields if path is not None and path not in goals):
            goal = name_of_goal(".".join(["result", *path]))
            raise InputError(f"{given.file}: this program does not have the goal {goal}")


type Difference = tuple[tuple[Argument, ...], tuple[str, ...] | None]


def differences_in(inputs: Iterable[Input], identity: Identity) -> dict[Difference, str]:
    """Return the file of each saved difference of the present program.

    These inputs do not run. So nobody else notices arguments that the present model cannot have.
    """
    found = dict[Difference, str]()
    for given in inputs:
        if given.arguments is None or given.specification != identity.specification:
            continue
        try:
            check_arguments(given.arguments, identity.parameters or ())
        except WitnessError as error:
            raise InputError(f"{given.file}: {error}") from error
        if given.expected is None:  # `check_proofs` has all goals of a report
            continue
        ran = given.code if identity.is_program(given.program) else None
        for path in given.failed_fields(identity):
            try:
                is_wrong = ran is None or is_different(given.expected, ran, path or ())
            except OutcomeError as error:
                raise InputError(f"{given.file}: {error}") from error
            if not is_wrong:
                raise InputError(f"{given.file}: both results are equal, so there is no difference")
            found[given.arguments, path] = given.file
    return found


# --- A saved input ---------------------------------------------------------------------------


def from_saved(file: str, data: dict[str, Any]) -> Input:
    check_form(data, INPUT)
    results = {"expected": data["expected"], "origin.code": data["origin"].get("code")}
    for name, result in results.items():
        try:
            results[name] = None if result is None else check_outcome(result)
        except OutcomeError as error:
            raise InputError(f"{name}: {error}") from error
    expected, code = results.values()
    require(is_comparable(expected), "expected: the model must return a value")
    program, functions = data["origin"]["program"], functions_in(data["origin"]["references"])
    reported = tuple(map(reported_in, data["origin"].get("reports", ())))
    origin = file, data["case"], data["specification"], program, functions
    results = {"expected": expected, "code": code, "reported": reported}
    return Input(*origin, arguments_in(data["arguments"]), **results)


def reported_in(data: dict[str, Any]) -> Reported:
    fields = list[tuple[str, ...]]()
    for goal in data["goals"]:
        path = field_in(goal)
        if path is None:
            raise InputError(f"origin.reports: the goal {goal} is not about the results")
        fields.append(path)
    return Reported(data["sha256"], data["program"], tuple(fields))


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

    `known` has the content of the folder. A person can give a file another name, or renew it for
    another model. So the name of a file does not say which input it has.
    """
    key = key_of(case, specification, arguments)
    if same := known.get(key):  # a replay compares its result with the one of the model
        return Path(same.file)
    name = re.sub(r"[^A-Za-z0-9_-]", "_", case)[:40]
    taken = {Path(given.file) for given in known.values()}
    ends = chain([""], (f"-{number}" for number in count(2)))
    file = next(f for end in ends if (f := folder / f"{name}-{key[:16]}{end}.json") not in taken)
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
        reason = "it is not a saved input, or another process saves inputs now"
        raise InputError(f"{file} exists: {reason}") from error
    except OSError:
        file.unlink(missing_ok=True)  # nobody must read a part of the file
        raise
    return file
