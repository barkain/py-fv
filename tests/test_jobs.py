"""Edit the job state machine as a developer would, and check the verdict."""

import pytest
from conftest import EXAMPLES, MakeModule, prove_alone
from jobs.domain import Event, Job
from jobs.machine import step
from models import job as model

from pyfv import Status, prove

SOURCE = (EXAMPLES / "jobs" / "machine.py").read_text()
MODEL = (EXAMPLES / "models" / "job.py").read_text()


def edit(source: str, old: str, new: str) -> str:
    assert source.count(old) == 1
    return source.replace(old, new)


def test_original_is_proved() -> None:
    assert prove(step, model.step, model.rules).ok


@pytest.mark.parametrize(
    ("old", "new", "claim"),
    [
        pytest.param(
            " or event.token != job.token", "", "result.state equals the model", id="old worker"
        ),
        pytest.param(
            "event.now < job.lease_until",
            "event.now + 5 < job.lease_until",
            "result.token equals the model",
            id="claim too early",
        ),
        pytest.param(
            "if attempts >= 3:",
            "if attempts > 3:",
            "Job is valid: attempts",
            id="too many attempts",
        ),
    ],
)
def test_wrong_edit_is_refuted(make_module: MakeModule, old: str, new: str, claim: str) -> None:
    report = prove(make_module(edit(SOURCE, old, new)).step, model.step, model.rules)
    assert claim in {c.name for c in report.failures if c.status is Status.REFUTED}


@pytest.mark.parametrize(
    ("old", "new"),
    [
        pytest.param(" and event.token == job.token\n", "\n", id="old worker"),
        pytest.param('return Job("failed", job.token, 0, 3)', "return job", id="job never ends"),
    ],
)
def test_rules_find_a_wrong_model(make_module: MakeModule, old: str, new: str) -> None:
    wrong = make_module(edit(MODEL, old, new))
    report = prove_alone(wrong.step, wrong.rules)
    assert [c.name for c in report.failures] == ["model rules"]


def test_job_ends_after_three_crashes_in_real_python() -> None:
    job, states = Job("queued", 0, 0, 0), []
    for now in (0, 60, 120, 180):
        job = step(job, Event("claim", 0, now))
        states.append(job.state)
    assert states == ["running", "running", "running", "failed"]
