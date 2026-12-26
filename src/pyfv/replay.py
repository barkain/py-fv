"""Run the code and the model with a saved input, and compare what they really do.

This confirms that a failed goal is a real difference in Python. Later it shows that a repair
removed the difference. It says nothing about other inputs, so it is never a proof.

The process of the checker does this work, and it never imports the project. Each function runs in
a new process (`trial`), and two times for each input.
"""

import json
import os
import pickle
import platform
import signal
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path
from typing import Any

from pyfv.config import Case
from pyfv.git import environment
from pyfv.inputs import Input, save
from pyfv.outcome import (
    Data,
    OutcomeError,
    check_outcome,
    is_comparable,
    is_different,
    shown,
)
from pyfv.snapshot import Tree
from pyfv.trial import Trial
from pyfv.witness import Argument, WitnessError, arguments_as_data, arguments_from
from pyfv.worker import Identity, command_for

SECONDS = 30  # for one process, with the import of the project
LONGEST_ANSWER = 1_000_000  # bytes
SHOWN = 2_000  # the last characters of the output of a function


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
    others: int = 0  # saved inputs of other cases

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
        is_confirmed = all(item.confirms_goal for item in self.items)
        return "confirmed" if is_confirmed else "unavailable"


class TrialError(Exception):
    """A process gave no complete and correct answer."""


# --- The decision ----------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Runs:
    """What both functions do for one input, or the reason why this is not known."""

    model: Data | None = None
    code: Data | None = None
    problem: tuple[Outcome, str] | None = None


def replay(
    tree: Tree, case: Case, identity: Identity, inputs: Sequence[Input], seconds: int = SECONDS
) -> list[Item]:
    """Check all inputs first, and then run them. Equal arguments run only one time."""
    prepared = [prepare(given, identity) for given in inputs]
    known: dict[tuple[Argument, ...], Runs] = {}
    items = []
    for given, ready in zip(inputs, prepared, strict=True):
        if isinstance(ready, Item):
            items.append(ready)
            continue
        if ready not in known:
            known[ready] = run_twice(tree, case, identity, ready, seconds)
        items.append(judge(given, ready, known[ready], identity))
    return items


def prepare(given: Input, identity: Identity) -> tuple[Argument, ...] | Item:
    """Return the exact arguments, or an item with the reason why nothing can run."""
    if given.problem is not None:
        return Item(given, Outcome.NO_INPUT, given.problem)
    if given.specification is None or given.specification != identity.specification:
        return Item(given, Outcome.STALE, "the model, a rule or a type changed since then")
    try:
        return arguments_from(given.arguments, identity.parameters or ())
    except WitnessError as error:
        return Item(given, Outcome.FAILED, f"the arguments are not valid: {error}")


def run_twice(
    tree: Tree, case: Case, identity: Identity, arguments: tuple[Argument, ...], seconds: int
) -> Runs:
    """Run the model and the code in new processes, two times each."""
    functions = {"the model": case.model, "the code": case.code}
    rounds = []
    for number in range(2):
        found = {}
        for name, function in functions.items():
            identifier = uuid.uuid4().hex
            trial = Trial(identifier, tree, function, arguments, identity.files, seconds)
            try:
                found[name] = run_trial(trial, show=number == 0)
            except TrialError as error:
                return Runs(problem=(Outcome.FAILED, f"{name}: {error}"))
        rounds.append(found)
    first, second = rounds
    problems = [
        (Outcome.UNSTABLE, f"{name} {shown(first[name])}, and then it {shown(second[name])}")
        for name in functions
        if is_different(first[name], second[name])
    ]
    return Runs(first["the model"], first["the code"], next(iter(problems), None))


def judge(given: Input, arguments: tuple[Argument, ...], runs: Runs, identity: Identity) -> Item:
    """Compare the outcomes of both functions."""
    model, code = runs.model, runs.code
    is_same_program = given.program is not None and given.program == identity.program

    def item(outcome: Outcome, reason: str | None = None, *, confirms: bool = False) -> Item:
        return Item(given, outcome, reason, arguments, model, code, confirms)

    if runs.problem or model is None or code is None:
        return item(*(runs.problem or (Outcome.FAILED, "a function did not run")))
    if not is_comparable(model):
        return item(Outcome.MODEL_ERROR, f"nothing to compare with: the model {shown(model)}")
    if given.expected is not None and is_different(model, given.expected):
        reason = f"the model {shown(model)}, but for the saved input it {shown(given.expected)}"
        return item(Outcome.UNSTABLE, reason)
    if is_different(model, code, given.path):
        is_goal = given.goal is not None
        return item(Outcome.DIFFERENT, confirms=is_goal and is_same_program)
    if is_same_program:
        reason = "this program had a difference here before, and Python does not show it now"
        return item(Outcome.CONTRADICTION, reason)
    if is_different(model, code):
        reason = "the difference is in another part of the result than the failed goal"
        return item(Outcome.DIFFERENT, reason)
    return item(Outcome.EQUAL)


def save_differences(
    folder: Path, name: str, identity: Identity, items: Sequence[Item]
) -> list[Item]:
    """Save each input of a report for which the results are different."""
    goals: dict[tuple[Argument, ...], list[str]] = {}
    for item in items:
        if item.outcome is Outcome.DIFFERENT and item.input.goal is not None:
            goals.setdefault(item.arguments, []).append(item.input.goal)
    saved = []
    for item in items:
        if item.arguments in goals and item.outcome is Outcome.DIFFERENT and item.input.goal:
            assert identity.specification and item.model and item.code
            origin = {
                "goals": goals[item.arguments],
                "code": item.code,
                "program": identity.program,
                "python": platform.python_version(),
            }
            data = arguments_as_data(item.arguments)
            file = save(folder, name, identity.specification, data, item.model, origin)
            item = replace(item, saved_as=str(file))
        saved.append(item)
    return saved


# --- One process -----------------------------------------------------------------------------


def run_trial(trial: Trial, *, show: bool) -> Data:
    """Run one function in a new process, and stop everything that it started."""
    with tempfile.TemporaryDirectory(prefix="pyfv-") as directory:
        request, answer, output = (Path(directory, name) for name in ("ask", "answer", "output"))
        request.write_bytes(pickle.dumps(trial))
        with output.open("wb") as file:
            process = subprocess.Popen(
                command_for(trial.tree, "trial", str(request), str(answer)),
                cwd=trial.tree.folder,
                env=environment(),
                stdin=subprocess.DEVNULL,
                stdout=file,
                stderr=file,
                start_new_session=True,
            )
            try:
                status = process.wait(trial.seconds)
            except subprocess.TimeoutExpired:
                raise TrialError(f"no answer after {trial.seconds} seconds") from None
            finally:
                stop(process)
                text = last_part(output)
                if show and text:
                    print(text, file=sys.stderr)
        if status != 0 or not answer.exists():
            lines = text.splitlines()
            reason = f": {lines[-1]}" if lines else ""
            raise TrialError(f"its process stops with the exit code {status}{reason}")
        return read_answer(answer, trial.number)


def stop(process: subprocess.Popen[bytes]) -> None:
    """Stop the process, and the programs that the project started and left behind."""
    with suppress(ProcessLookupError, PermissionError):  # macOS: only finished processes are left
        os.killpg(process.pid, signal.SIGKILL)
    process.wait()


def last_part(output: Path) -> str:
    with output.open("rb") as file:
        size = file.seek(0, os.SEEK_END)
        file.seek(max(0, size - SHOWN))
        return file.read().decode(errors="replace").strip()


def read_answer(file: Path, number: str) -> Data:
    if file.stat().st_size > LONGEST_ANSWER:
        raise TrialError("its result is too long")
    try:
        content: Any = json.loads(file.read_bytes())
        if type(content) is not dict or content.get("trial") != number:
            raise TrialError("its answer belongs to another trial")
        if content.keys() == {"trial", "failure"}:
            raise TrialError(str(content["failure"]))
        if content.keys() != {"trial", "outcome"}:
            raise TrialError("its answer is not complete")
        return check_outcome(content["outcome"])
    except (OutcomeError, ValueError, RecursionError) as error:
        raise TrialError(f"its answer is not valid: {error}") from error
