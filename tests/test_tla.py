"""Check the generated TLA+ operators, and that TLC finds errors in the system."""

import dataclasses
import importlib
import random
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from conftest import EXAMPLES, MakeModule
from jobs.domain import Event, Job
from models.job import step

from pyfv.config import read_systems
from pyfv.tla import Result, check_system, generate, read_output, tools
from pyfv.translate import Untranslatable


def load(reference: str) -> Any:
    module, _, name = reference.partition(":")
    return getattr(importlib.import_module(module), name)


def literal(value: Any) -> str:
    """Write a Python value as TLA+. This is separate from the code under test."""
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        fields = dataclasses.fields(value)
        return (
            "[" + ", ".join(f"{f.name} |-> {literal(getattr(value, f.name))}" for f in fields) + "]"
        )
    if isinstance(value, bool):
        return str(value).upper()
    return f'"{value}"' if isinstance(value, str) else f"({value})"


def assumptions(folder: Path, name: str, function: Callable[..., Any], cases: list[Any]) -> str:
    """Ask TLC if the operator gives the same results as the Python function."""
    lines = [
        f"ASSUME {name}({', '.join(map(literal, case))}) = {literal(function(*case))}"
        for case in cases
    ]
    (folder / "Generated.tla").write_text(generate("Generated", {name: function}))
    (folder / "Test.tla").write_text(
        "---- MODULE Test ----\nEXTENDS Integers, Generated\n" + "\n".join(lines) + "\n====\n"
    )
    (folder / "Test.cfg").write_text("")
    command = ["java", "-cp", str(tools()), "tlc2.TLC", "Test"]
    return subprocess.run(command, cwd=folder, capture_output=True, text=True, check=False).stdout


def random_jobs(count: int) -> list[tuple[Job, Event]]:
    source = random.Random(1)
    found: list[tuple[Job, Event]] = []
    while len(found) < count:
        event = Event(
            source.choice(["claim", "complete", "fail"]), source.randrange(3), source.randrange(4)
        )
        state: Any = source.choice(["queued", "running", "done", "failed"])
        try:
            job = Job(state, source.randrange(3), source.randrange(4), source.randrange(4))
        except AssertionError:
            continue
        found.append((job, event))
    return found


ARITHMETIC = """
def f(a: int, b: int, c: bool) -> int:
    x = -a // 7 + b % 5 - (a * b) % 9
    if a < b <= 10 or not c and a != 3:
        x += min(a, b)
    elif c == (a > 2):
        pass
    else:
        return max(a, -b) if c else 1
    return x
"""


def test_operator_matches_python(tmp_path: Path) -> None:
    output = assumptions(tmp_path, "Step", step, random_jobs(400))
    assert "No error has been found" in output, output[-2000:]


def test_arithmetic_matches_python(tmp_path: Path, make_module: MakeModule) -> None:
    numbers = range(-13, 14, 3)
    cases = [(a, b, c) for a in numbers for b in numbers for c in (False, True)]
    output = assumptions(tmp_path, "F", make_module(ARITHMETIC).f, cases)
    assert "No error has been found" in output, output[-2000:]


def test_a_different_result_is_noticed(tmp_path: Path) -> None:
    def wrong(job: Job, event: Event) -> Job:
        return dataclasses.replace(step(job, event), attempts=0)

    (job, event), *_ = [c for c in random_jobs(50) if step(*c).attempts]
    text = f"ASSUME Step({literal(job)}, {literal(event)}) = {literal(wrong(job, event))}"
    assumptions(tmp_path, "Step", step, [])
    module = tmp_path / "Test.tla"
    module.write_text(module.read_text().replace("\n====", f"{text}\n===="))
    command = ["java", "-cp", str(tools()), "tlc2.TLC", "Test"]
    run = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True, check=False)
    assert run.returncode != 0
    assert "is false" in run.stdout


def run_example(tmp_path: Path, make_module: MakeModule, file: str, old: str, new: str) -> Result:
    """Check the job queue after one edit in the model or in the specification."""
    shutil.copytree(EXAMPLES / "specs", tmp_path / "specs")
    path, source = tmp_path / file, (EXAMPLES / file).read_text()
    assert source.count(old) == 1 or not old
    changed = source.replace(old, new) if old else source
    model = make_module(changed) if file.endswith(".py") else importlib.import_module("models.job")
    if not file.endswith(".py"):
        path.write_text(changed)
    operators = {"models.job:step": model.step, "jobs.domain:Job": Job}
    return check_system(tmp_path, read_systems(EXAMPLES)["job_queue"], operators.__getitem__)


CFG, SPEC, MODEL = "specs/JobQueue.cfg", "specs/JobQueue.tla", "models/job.py"


def test_job_queue_is_correct(tmp_path: Path, make_module: MakeModule) -> None:
    result = run_example(tmp_path, make_module, CFG, "", "")
    assert result.ok, result
    assert result.summary == "CHECKED (all 4324 states)"


@pytest.mark.parametrize(
    ("file", "old", "new", "message"),
    [
        pytest.param(CFG, "UseLock = TRUE", "UseLock = FALSE", "OneOwner", id="no database lock"),
        pytest.param(
            MODEL, 'return Job("failed", job.token, 0, 3)', "return job", "Temporal", id="stuck job"
        ),
        pytest.param(
            MODEL, " and event.token == job.token\n", "\n", "OwnerCompletes", id="old worker"
        ),
        pytest.param(SPEC, "/\\ row' = new", "/\\ row' = 1", "Error", id="wrong specification"),
        pytest.param(SPEC, "Init ==", "Init = =", "", id="syntax error"),
    ],
)
def test_error_is_found(
    tmp_path: Path, make_module: MakeModule, file: str, old: str, new: str, message: str
) -> None:
    result = run_example(tmp_path, make_module, file, old, new)
    assert not result.ok
    assert message in "\n".join(result.details)


def test_specification_without_properties_fails(tmp_path: Path, make_module: MakeModule) -> None:
    text = (EXAMPLES / CFG).read_text()
    nothing_to_check = text[text.index("INVARIANTS") :]
    result = run_example(tmp_path, make_module, CFG, nothing_to_check, "\\* INVARIANT X\n")
    assert result.details == ("the .cfg file has no INVARIANT and no PROPERTY",)


FINISHED = "Model checking completed. No error has been found.\n"


@pytest.mark.parametrize(
    ("code", "output"),
    [
        (0, ""),
        (1, FINISHED + "5 distinct states found, 0 states left on queue."),
        (0, FINISHED + "5 distinct states found, 2 states left on queue."),
        (0, "5 distinct states found, 0 states left on queue."),
    ],
)
def test_unclear_output_is_never_a_pass(code: int, output: str) -> None:
    assert not read_output(code, output).ok


LOOP = """
def f(xs: tuple[int, ...]) -> int:
    n = 0
    for x in xs:
        n += x
    return n
"""


def test_loop_in_an_operator_is_rejected(make_module: MakeModule) -> None:
    with pytest.raises(Untranslatable):
        generate("M", {"F": make_module(LOOP).f})
