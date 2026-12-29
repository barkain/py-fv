"""Run the code and the model with exact inputs, and compare what they really do.

This confirms that a failed goal is a real difference in Python. Later it shows that a repair
removed the difference. It says nothing about other inputs, so it is never a proof.

The process of the checker does this work, and it never imports the project. Each function runs in
a new process (`trial`), and two times for each input. A replay has one input for each process. The
generated tests (`testing`) have many.
"""

import pickle
import platform
import sys
import tempfile
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from enum import StrEnum
from pathlib import Path
from typing import Any

from pyfv.config import Case
from pyfv.domain import Question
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
from pyfv.strict_json import decode, read_as
from pyfv.trial import Trial
from pyfv.witness import Argument, WitnessError, arguments_as_data, check_arguments
from pyfv.worker import Identity, command_for

LONGEST_ANSWER = 1_000_000  # bytes
MODEL, CODE = "the model", "the code"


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


class TimeOver(TrialError):
    """There was no time for an answer. This is no fact about the function."""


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
    available: Available = {}
    items = []
    for given, ready in zip(inputs, prepared, strict=True):
        if isinstance(ready, Item):
            items.append(ready)
            continue
        if ready not in known:
            try:
                available = available or available_modules(tree, case, lambda: seconds)
                [known[ready]] = run_twice(
                    tree, case, identity, available, [ready], lambda: seconds
                )
            except TrialError as error:
                known[ready] = Runs(problem=(Outcome.FAILED, str(error)))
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


# The name of the function -> all modules that its own import loads in a Python without py-fv.
type Available = dict[str, frozenset[str]]
# Gets each answer when it arrives: the name of the function, the inputs and the answer.
type Seen = Callable[[str, Sequence[tuple[Argument, ...]], Answer], None]


def run_twice(
    tree: Tree,
    case: Case,
    identity: Identity,
    available: Available,
    inputs: Sequence[tuple[Argument, ...]],
    seconds: Callable[[], int],
    seen: Seen | None = None,
) -> list[Runs]:
    """Run the model and the code in new processes, two times each. Return one item for each input.

    Only the second process of each function also imports the other functions, in the order of the
    proof. So the first one shows what the function does alone. The second one shows if another
    module changes a value, or if it loads a class again. It has the inputs in the opposite order,
    so it also shows if an earlier call changes a later one.
    """
    modules = tuple(reference.partition(":")[0] for reference in case.references)
    try:
        known = (tree, case, identity, available)
        first = run_both(*known, inputs, seconds, seen, show=True)
        second = run_both(*known, inputs[::-1], seconds, seen, first=modules)
    except TrialError as error:
        return [Runs(problem=(Outcome.FAILED, str(error)))] * len(inputs)
    return [compare_runs(*pair) for pair in zip(first, second[::-1], strict=True)]


def compare_runs(first: tuple[Data, Data], second: tuple[Data, Data]) -> Runs:
    both = [*zip((MODEL, CODE), first, second, strict=True)]
    try:
        for _, before, after in both:
            check_classes(before, after)
    except OutcomeError as error:
        return Runs(problem=(Outcome.FAILED, f"no comparison is possible: {error}"))
    problems = [
        (Outcome.UNSTABLE, f"{name} {shown(before)}, and then it {shown(after)}")
        for name, before, after in both
        if is_different(before, after)
    ]
    return Runs(*first, next(iter(problems), None))


def run_both(
    tree: Tree,
    case: Case,
    identity: Identity,
    available: Available,
    inputs: Sequence[tuple[Argument, ...]],
    seconds: Callable[[], int],
    seen: Seen | None = None,
    *,
    first: tuple[str, ...] = (),
    show: bool = False,
) -> list[tuple[Data, Data]]:
    """Return what the model and the code did for each input."""
    functions = {MODEL: (case.model, case.code), CODE: (case.code, case.model)}
    outcomes = []
    for name, (function, other) in functions.items():
        place = identity.functions.get(other)
        loaded = available[MODEL] | available[CODE] if first else available[name]
        try:
            request = (uuid.uuid4().hex, tree, function, tuple(inputs), identity.files, seconds())
            answer = run_trial(Trial(*request, loaded, first=first, other=place), show=show)
        except TrialError as error:
            raise type(error)(f"{name}: {error}") from error
        outcomes.append(answer.outcomes)
        if seen is not None:
            seen(name, inputs, answer)
    return [*zip(*outcomes, strict=True)]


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
                "references": case.by_part(),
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


@dataclass(frozen=True, slots=True)
class Answer:
    outcomes: list[Data]  # in the order of the inputs
    used: dict[str, str]  # each function of the project that started, and a text for a person


def run_trial(trial: Trial, *, show: bool) -> Answer:
    """Run one function in a new process, and stop everything that it started."""
    content = ask(trial, show=show, longest=LONGEST_ANSWER * max(1, len(trial.inputs)))
    try:
        return read_trial(content, len(trial.inputs))
    except ValueError as error:
        raise TrialError(f"its answer is not valid: {error}") from error


CLEAN = """
import sys
sys.argv[:] = ["pyfv"]
sys.path[:] = {path!r}
__import__({module!r})
with open({answer!r}, "w", encoding="utf-8", errors="replace") as file:
    file.write("\\n".join(sys.modules))
__import__("os")._exit(0)
"""


def available_modules(tree: Tree, case: Case, seconds: Callable[[], int]) -> Available:
    """Import each function alone, in a Python without py-fv, and return all loaded modules.

    Only these modules are there in production, if no other part of the program loads more.
    """
    found = {}
    for name, reference in ((MODEL, case.model), (CODE, case.code)):
        with tempfile.TemporaryDirectory(prefix="pyfv-") as directory:
            answer, module = Path(directory, "answer"), reference.partition(":")[0]
            code = CLEAN.format(path=[*tree.search_path], module=module, answer=str(answer))
            command = [sys.executable, *tree.options, "-P", "-B", "-c", code]
            left = seconds()
            status, text = run_limited(command, tree.folder, environment(), left, show=False)
            if status is None:
                raise TimeOver(f"{name}: no import after {left} seconds")
            if status != 0 or not answer.exists():
                reason = text.splitlines()[-1] if text else f"the exit code is {status}"
                raise TrialError(f"{name}: Cannot import {module} without py-fv: {reason}")
            found[name] = frozenset(answer.read_text("utf-8").splitlines())
    return found


def ask(asked: Trial | Question, *, show: bool, longest: int = LONGEST_ANSWER) -> Any:
    with tempfile.TemporaryDirectory(prefix="pyfv-") as directory:
        request, answer = Path(directory, "ask"), Path(directory, "answer")
        request.write_bytes(pickle.dumps(asked))
        command = command_for(asked.tree, "trial", str(request), str(answer))
        folder, seconds = asked.tree.folder, asked.seconds
        status, text = run_limited(command, folder, environment(), seconds, show=show)
        if status is None:
            raise TimeOver(f"no answer after {seconds} seconds")
        if status != 0 or not answer.exists():
            lines = text.splitlines()
            reason = f": {lines[-1]}" if lines else ""
            raise TrialError(f"its process stops with the exit code {status}{reason}")
        return read_answer(answer, asked.number, longest)


def read_answer(file: Path, number: str, longest: int = LONGEST_ANSWER) -> dict[str, Any]:
    """Return the content without the number of the trial."""
    if file.stat().st_size > longest:
        raise TrialError("its result is too long")
    try:
        content: Any = decode(file.read_bytes())
    except ValueError as error:
        raise TrialError(f"its answer is not valid: {error}") from error
    if type(content) is not dict or content.pop("trial", None) != number:
        raise TrialError("its answer belongs to another trial")
    if content.keys() == {"failure"}:
        raise TrialError(str(content["failure"]))
    return content


def read_trial(content: dict[str, Any], number: int) -> Answer:
    if content.keys() != {"outcomes", "used"}:
        raise TrialError("its answer is not complete")
    outcomes, used = content["outcomes"], content["used"]
    if type(outcomes) is not list or len(outcomes) != number:
        raise TrialError("it does not have exactly one outcome for each input")
    functions = read_as(dict[str, str], used, "used")
    return Answer([check_outcome(outcome) for outcome in outcomes], functions)
