"""Run the code and the model with a saved input, and compare what they really do.

This confirms that a failed goal is a real difference in Python. Later it shows that a repair
removed the difference. It says nothing about other inputs, so it is never a proof.

The process of the checker does this work, and it never imports the project. Each function runs in
a new process (`trial`), and two times for each input.
"""

import pickle
import platform
import tempfile
import uuid
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field, replace
from enum import StrEnum
from pathlib import Path
from typing import Any

from pyfv.config import Case
from pyfv.git import environment
from pyfv.inputs import Input, Source, Unused, save
from pyfv.limits import SECONDS, run_limited
from pyfv.outcome import (
    Data,
    OutcomeError,
    check_classes,
    check_outcome,
    is_comparable,
    is_different,
    shown,
)
from pyfv.snapshot import Tree
from pyfv.strict_json import decode
from pyfv.trial import Trial
from pyfv.witness import Argument, WitnessError, arguments_as_data, check_arguments
from pyfv.worker import Identity, command_for

LONGEST_ANSWER = 1_000_000  # bytes


class Outcome(StrEnum):
    """The result for one input."""

    EQUAL = "equal"
    DIFFERENT = "different"
    CONTRADICTION = "contradiction"  # equal, although a proof of the same program failed
    UNSTABLE = "unstable"  # a function does not always do the same
    MODEL_ERROR = "model error"  # the model gives no value to compare with
    NO_INPUT = "no input"  # a failed goal that no comparison of results can confirm
    STALE = "stale"  # the input belongs to another version of the model
    FAILED = "failed"  # a process gave no correct answer


# For these inputs, nobody knows what the functions do.
WITHOUT_RESULT = (Outcome.STALE, Outcome.FAILED)


@dataclass(frozen=True, slots=True)
class Item:
    input: Input
    outcome: Outcome
    reason: str | None = None
    arguments: tuple[Argument, ...] = ()
    model: Data | None = None
    code: Data | None = None
    confirms_goal: bool = False  # the failed goal of the report is a real difference
    saved_as: str | None = None


@dataclass(frozen=True, slots=True)
class Replay:
    items: tuple[Item, ...]
    unused: tuple[Unused, ...] = ()
    reports: tuple[Source, ...] = ()

    @property
    def ok(self) -> bool:
        """Return True if each input gives equal results. This is not a proof."""
        return {item.outcome for item in self.items} == {Outcome.EQUAL}

    @property
    def summary(self) -> str:
        if self.ok:
            return "SAME RESULTS"
        has_difference = any(item.outcome is Outcome.DIFFERENT for item in self.items)
        return "DIFFERENT RESULTS" if has_difference else "NO CONCLUSION"

    @property
    def confirmation(self) -> str:
        """Return the fact `replay` for the rules in `gate`.

        One goal without a confirmation is enough for `unavailable`.
        """
        outcomes = {item.outcome for item in self.items}
        if outcomes & {Outcome.UNSTABLE, Outcome.CONTRADICTION}:
            return "unstable"
        if self.ok:
            return "none"
        is_confirmed = [item.confirms_goal for item in self.items]
        return "confirmed" if is_confirmed and all(is_confirmed) else "unavailable"


class TrialError(Exception):
    """A process gave no complete and correct answer."""


# --- The decision ----------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Runs:
    """What both functions do for one input, or the reason why this is not known."""

    model: Data | None = None
    code: Data | None = None
    problem: tuple[Outcome, str] | None = None


type Difference = tuple[str, tuple[str, ...]]  # a file, and a field of the result


@dataclass(frozen=True, slots=True)
class Facts:
    """What the saved inputs say about the present hashes, also with another name of the case."""

    models: dict[frozenset[Argument], Input]  # the file says what the present model returned
    codes: dict[frozenset[Argument], Input]  # the file says what the present program did
    # A file says that a field was different, but this input does not run and has no own item.
    differences: dict[frozenset[Argument], list[Difference]] = field(default_factory=dict)


def replay(
    tree: Tree,
    case: Case,
    identity: Identity,
    inputs: Sequence[Input],
    others: Sequence[Input] = (),
    seconds: int = SECONDS,
) -> list[Item]:
    """Check all inputs first, and then run them. Equal arguments run only one time.

    `others` do not run. But no result can contradict one of them.
    """
    facts = facts_in(inputs, others, identity)
    prepared = [prepare(given, identity) for given in inputs]
    known: dict[tuple[Argument, ...], Runs] = {}
    items = []
    for given, ready in zip(inputs, prepared, strict=True):
        if isinstance(ready, Item):
            items.append(ready)
            continue
        if ready not in known:
            known[ready] = run_twice(tree, case, identity, ready, seconds)
        items.append(judge(given, ready, known[ready], identity, facts))
    return items


def facts_in(inputs: Sequence[Input], others: Sequence[Input], identity: Identity) -> Facts:
    def key(given: Input) -> frozenset[Argument]:
        return frozenset(given.arguments or ())

    present = [g for g in (*inputs, *others) if g.specification == identity.specification]
    ran = [g for g in present if g.code is not None and identity.is_program(g.program)]
    facts = Facts(
        models={key(given): given for given in present if given.expected is not None},
        codes={key(given): given for given in ran},
    )
    for given in others:
        facts.differences.setdefault(key(given), []).extend(differences_of(given, identity))
    return facts


def differences_of(given: Input, identity: Identity) -> list[Difference]:
    return [(given.file, path or ()) for path in given.failed_fields(identity)]


def prepare(given: Input, identity: Identity) -> tuple[Argument, ...] | Item:
    """Return the exact arguments, or an item with the reason why nothing can run."""
    is_known = given.specification in (None, identity.specification)  # a report can have no hash
    if given.problem is not None and is_known:
        return Item(given, Outcome.NO_INPUT, given.problem)
    if given.specification is None or given.specification != identity.specification:
        return Item(given, Outcome.STALE, "the model, a rule or a type changed since then")
    try:
        return check_arguments(given.arguments or (), identity.parameters or ())
    except WitnessError as error:
        return Item(given, Outcome.FAILED, f"the arguments are not valid: {error}")


def run_twice(
    tree: Tree, case: Case, identity: Identity, arguments: tuple[Argument, ...], seconds: int
) -> Runs:
    """Run the model and the code in new processes, two times each.

    Only the second process of each function also imports the other functions, in the order of the
    proof. So the first one shows what the function does alone. The second one shows if another
    module changes a value, or if it loads a class again.
    """
    functions = {"the model": (case.model, case.code), "the code": (case.code, case.model)}
    modules = tuple(reference.partition(":")[0] for reference in case.references)
    rounds = []
    for number in range(2):
        found = {}
        for name, (function, other) in functions.items():
            place = identity.functions.get(other)
            identifier = uuid.uuid4().hex
            request = (identifier, tree, function, arguments, identity.files, seconds)
            trial = Trial(*request, first=modules if number else (), other=place)
            try:
                found[name] = run_trial(trial, show=number == 0)
            except TrialError as error:
                return Runs(problem=(Outcome.FAILED, f"{name}: {error}"))
        rounds.append(found)
    first, second = rounds
    try:
        for name in functions:
            check_classes(first[name], second[name])
    except OutcomeError as error:
        return Runs(problem=(Outcome.FAILED, f"no comparison is possible: {error}"))
    problems = [
        (Outcome.UNSTABLE, f"{name} {shown(first[name])}, and then it {shown(second[name])}")
        for name in functions
        if is_different(first[name], second[name])
    ]
    return Runs(first["the model"], first["the code"], next(iter(problems), None))


def judge(
    given: Input,
    arguments: tuple[Argument, ...],
    runs: Runs,
    identity: Identity,
    facts: Facts,
) -> Item:
    """Compare the outcomes of both functions."""
    model, code, key = runs.model, runs.code, frozenset(arguments)
    before = [*differences_of(given, identity), *facts.differences.get(key, ())]

    def item(outcome: Outcome, reason: str | None = None, *, confirms: bool = False) -> Item:
        return Item(given, outcome, reason, arguments, model, code, confirms)

    if runs.problem or model is None or code is None:
        return item(*(runs.problem or (Outcome.FAILED, "a function did not run")))
    saved = facts.models.get(key)
    if saved and saved.expected is not None and is_different(model, saved.expected):
        reason = f"the model {shown(model)}, but in {saved.file} it {shown(saved.expected)}"
        return item(Outcome.UNSTABLE, reason)
    if not is_comparable(model):
        return item(Outcome.MODEL_ERROR, f"nothing to compare with: the model {shown(model)}")
    try:
        check_classes(model, code)
        is_wrong = is_different(model, code, given.path)
        is_equal_now = [file for file, path in before if not is_different(model, code, path)]
    except OutcomeError as error:
        return item(Outcome.FAILED, f"no comparison is possible: {error}")
    if is_equal_now:
        reason = f"this program had a difference in {is_equal_now[0]}, but Python does not show it"
        return item(Outcome.CONTRADICTION, reason)
    saved = facts.codes.get(key)
    if saved and saved.code is not None and is_different(code, saved.code):
        reason = f"the code {shown(code)}, but in {saved.file} it {shown(saved.code)}"
        return item(Outcome.UNSTABLE, reason)
    if is_wrong:
        confirms = given.goal is not None and identity.is_program(given.program)
        return item(Outcome.DIFFERENT, confirms=confirms)
    if is_different(model, code):
        reason = "the difference is in another part of the result than the failed goal"
        return item(Outcome.DIFFERENT, reason)
    return item(Outcome.EQUAL)


def save_differences(
    folder: Path,
    known: dict[str, Input],
    case: Case,
    identity: Identity,
    items: Sequence[Item],
    reports: Sequence[Source],
) -> list[Item]:
    """Save each input of a report for which the results are different.

    `known` has the inputs that the folder contains. A report can be about another program. So its
    goals stay together with its own program, and a saved input has both programs.
    """
    goals: dict[tuple[Argument, ...], dict[str, list[str]]] = {}
    for item in items:
        if item.outcome is Outcome.DIFFERENT and item.input.goal is not None:
            files = goals.setdefault(item.arguments, {})
            files.setdefault(item.input.file, []).append(item.input.goal)
    saved, places = [], dict[tuple[Argument, ...], Path]()
    for item in items:
        if item.arguments in goals and item.outcome is Outcome.DIFFERENT and item.input.goal:
            assert identity.specification and item.model and item.code
            origin = {
                "references": asdict(case),
                "program": identity.program,
                "code": item.code,
                "python": platform.python_version(),
                "reports": [
                    {"sha256": report.digest, "program": report.proof.program, "goals": found}
                    for report in reports
                    if (found := goals[item.arguments].get(report.file))
                ],
            }
            data = arguments_as_data(item.arguments)
            if item.arguments not in places:
                content = (identity.specification, data, item.model, origin)
                places[item.arguments] = save(folder, known, item.input.case, *content)
            item = replace(item, saved_as=str(places[item.arguments]))
        saved.append(item)
    return saved


# --- One process -----------------------------------------------------------------------------


def run_trial(trial: Trial, *, show: bool) -> Data:
    """Run one function in a new process, and stop everything that it started."""
    with tempfile.TemporaryDirectory(prefix="pyfv-") as directory:
        request, answer = Path(directory, "ask"), Path(directory, "answer")
        request.write_bytes(pickle.dumps(trial))
        command = command_for(trial.tree, "trial", str(request), str(answer))
        folder, seconds = trial.tree.folder, trial.seconds
        status, text = run_limited(command, folder, environment(), seconds, show=show)
        if status is None:
            raise TrialError(f"no answer after {seconds} seconds")
        if status != 0 or not answer.exists():
            lines = text.splitlines()
            reason = f": {lines[-1]}" if lines else ""
            raise TrialError(f"its process stops with the exit code {status}{reason}")
        return read_answer(answer, trial.number)


def read_answer(file: Path, number: str) -> Data:
    if file.stat().st_size > LONGEST_ANSWER:
        raise TrialError("its result is too long")
    try:
        content: Any = decode(file.read_bytes())
        if type(content) is not dict or content.get("trial") != number:
            raise TrialError("its answer belongs to another trial")
        if content.keys() == {"trial", "failure"}:
            raise TrialError(str(content["failure"]))
        if content.keys() != {"trial", "outcome"}:
            raise TrialError("its answer is not complete")
        return check_outcome(content["outcome"])
    except ValueError as error:
        raise TrialError(f"its answer is not valid: {error}") from error
