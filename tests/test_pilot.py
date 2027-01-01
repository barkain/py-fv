"""The pilot in `pilot/` with a scripted agent. No test needs a language model."""

import json
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import repair
from projects import Json, git, pyfv
from repair import Pilot

ROOT = Path(__file__).parent.parent
CODE, MODEL, SETTINGS = "app/shop/billing.py", "app/models/billing.py", "app/pyproject.toml"
GOOD, BAD = "return price - paid if paid < price else 0", "return price if paid < price else 0"
SAME_AS_BAD = "price if paid < price else 0"
CASES = """[tool.pyfv.cases]
billing = { code = "shop.billing:additional_charge", model = "models.billing:additional_charge" }
double = { code = "shop.billing:double", model = "models.billing:double" }
"""
SAME_NAME = (
    CASES.replace("billing =", "-billing =")
    + """[tool.pyfv.systems.-billing]
spec = "specs/JobQueue.tla"
operators = { Step = "models.job:step", ValidJob = "jobs.domain:Job" }
"""
)
CALC = """from shop.domain import Cents


def calc(price: Cents, paid: Cents) -> Cents:
    return 1 if price == 0 else max(price - paid, 0)
"""
DOUBLE = "\n\ndef double(price: Cents) -> Cents:\n    return {}\n"

# Each step is the text of a program. It runs in the copy of the agent.
AGENT = """import json, subprocess, sys, time
from pathlib import Path

steps, task = Path(sys.argv[1]), json.loads(Path(sys.argv[2]).read_text())
first, *others = json.loads(steps.read_text())
steps.write_text(json.dumps(others))


def edit(file, old, new):
    text = Path(file).read_text()
    assert old in text
    Path(file).write_text(text.replace(old, new))


exec(first)
"""


def edit(file: str, old: str, new: str) -> str:
    return f"edit({file!r}, {old!r}, {new!r})\n"


def becomes(line: str) -> str:
    return edit(CODE, BAD, line)


REPAIR = becomes(GOOD)
# This is correct only for the first input that py-fv finds.
ALMOST = "return 1 if price == 2 and paid == 1 else price if paid < price else 0"


@dataclass(frozen=True, slots=True)
class Fixture:
    folder: Path

    @property
    def repository(self) -> Path:
        return self.folder / "repository"

    @property
    def records(self) -> Path:
        return self.folder / "records"

    def read(self, name: str) -> Json:
        content: Json = json.loads((self.records / name).read_text())
        return content

    def edit(self, file: str, old: str, new: str) -> None:
        path = self.repository / file
        assert old in path.read_text()
        path.write_text(path.read_text().replace(old, new))
        git(self.repository, "commit", "-aqm", "edit")

    def options(self, *steps: str, candidate: str = "work", **plan: object) -> list[str]:
        """Return the arguments of the pilot. Each step is one attempt of the agent."""
        plan = {"project": "app", "case": "billing", "editable": [CODE]} | plan
        lines = [f"{name} = {json.dumps(value)}" for name, value in plan.items()]
        (self.folder / "plan.toml").write_text("\n".join(lines))
        (self.folder / "agent.py").write_text(AGENT)
        (self.folder / "steps.json").write_text(json.dumps(steps))
        agent = [sys.executable, str(self.folder / "agent.py"), str(self.folder / "steps.json")]
        options = [str(self.folder / "plan.toml"), "--repository", str(self.repository)]
        options += ["--base", "main", "--candidate", candidate, "--records", str(self.records)]
        return [*options, "--", *agent]

    def start(self, *steps: str, **options: Any) -> subprocess.CompletedProcess[str]:
        command = [sys.executable, str(ROOT / "pilot" / "repair.py")]
        command += self.options(*steps, **options)
        return subprocess.run(command, cwd=self.folder, capture_output=True, text=True)

    def repair(self, *steps: str) -> Json:
        done = self.start(*steps)
        assert done.returncode == 0, done.stdout + done.stderr
        result = self.read("result.json")
        assert result["status"] == "ready_for_review"
        return result

    def reason(self, *steps: str, **options: Any) -> str:
        """Return why the pilot stopped. It then gives no repair. Remove its records."""
        done = self.start(*steps, **options)
        assert done.returncode == 1, done.stdout + done.stderr
        result = self.read("result.json")
        assert result["status"] == "stopped"
        assert not (self.records / "repair.patch").exists()
        self.records.rename(self.folder / "stopped")
        return f"{result['reason']}: {result['detail']}"

    def left(self) -> int:
        """Return the number of steps that the agent did not start."""
        return len(json.loads((self.folder / "steps.json").read_text()))


def create(folder: Path, change: Callable[[Path], None] = lambda project: None) -> Fixture:
    """Copy the examples into a new repository. The branch `work` has a defect in billing."""
    fixture = Fixture(folder)
    project = fixture.repository / "app"
    shutil.copytree(ROOT / "examples", project, ignore=shutil.ignore_patterns("__pycache__"))
    change(project)
    git(folder, "init", "-qb", "main", "repository")
    (fixture.repository / ".gitignore").write_text("dist/\n")
    git(fixture.repository, "add", ".")
    git(fixture.repository, "commit", "-qm", "approved")
    git(fixture.repository, "checkout", "-qb", "work")
    fixture.edit(CODE, GOOD, BAD)
    return fixture


def create_small(folder: Path, settings: str = CASES) -> Fixture:
    """Return a project with two short cases. The agent can change the file of both functions."""

    def change(project: Path) -> None:
        (project / "pyproject.toml").write_text(settings)
        (project / "shop" / "alias.py").symlink_to("billing.py")
        for folder, value in (("shop", "price + price"), ("models", "2 * price")):
            with (project / folder / "billing.py").open("a") as file:
                file.write(DOUBLE.format(value))

    return create(folder, change)


@pytest.fixture
def small(tmp_path: Path) -> Fixture:
    return create_small(tmp_path)


# --- A correct repair ---------------------------------------------------------------------------


def test_the_complete_example(tmp_path: Path) -> None:
    """All examples, with the comparison and TLC. The records then show the old defect again."""
    fixture = create(tmp_path)
    result = fixture.repair(REPAIR)
    complete = fixture.read("complete.json")
    names = [subject["name"] for subject in complete["subjects"]]
    assert names == ["checkout", "billing", "job", "coupon", "job_queue"]
    assert complete["comparison"]["commit"] == result["base"]
    [failure] = fixture.read("attempt-1/task.json")["failures"]
    assert failure["model"] != failure["code"]

    # The repair is only a proposal, so the repository did not change.
    assert BAD in (fixture.repository / CODE).read_text()
    git(fixture.repository, "apply", str(fixture.records / "repair.patch"))
    assert pyfv(fixture.repository / "app").returncode == 0

    # Nobody needs the branch or the agent to see the defect again.
    git(fixture.repository, "checkout", "-qf", "main")
    git(fixture.repository, "branch", "-D", "work")
    git(fixture.repository, "apply", str(fixture.records / "candidate.patch"))
    options = ("--only", "billing", "--replay", str(fixture.records / "regressions"))
    found = pyfv(fixture.repository / "app", *options)
    assert (found.returncode, "different" in found.stdout) == (1, True)


def test_a_second_attempt(small: Fixture) -> None:
    """The first repair is correct only for the first input. Then the agent gets the next one."""
    result = small.repair(becomes(ALMOST), edit(CODE, ALMOST, GOOD))
    first, second = (small.read(f"attempt-{n}/task.json")["failures"] for n in (1, 2))
    assert first[0]["arguments"] != second[0]["arguments"]
    [subject] = small.read("attempt-2/saved.json")["subjects"]
    inputs = subject["methods"]["replay"]["inputs"]
    assert [given["outcome"] for given in inputs] == ["equal", "equal"]
    assert small.read("attempt-2/agent.json")["parent"] != result["candidate"]


def test_a_system_with_the_same_name(tmp_path: Path) -> None:
    """The option `--only` selects both. The proof of the case does not check the system.

    The name starts with a dash, so it also looks like an option.
    """
    fixture = create_small(tmp_path, SAME_NAME)
    done = fixture.start(REPAIR, case="-billing")
    assert done.returncode == 0, done.stdout
    results = {s["kind"]: s["methods"] for s in fixture.read("complete.json")["subjects"]}
    assert results["system"]["tlc"]["summary"] == "CHECKED"


def test_a_case_without_a_proof(tmp_path: Path) -> None:
    """There is no failed goal, so the pilot has nothing for the agent."""
    fixture = create_small(
        tmp_path, CASES.replace("billing = {", 'billing = { require = ["test"],')
    )
    assert fixture.reason(REPAIR).startswith("wrong_plan: the pilot repairs only a case")


def test_the_records_of_a_wrong_repair(small: Fixture, monkeypatch: pytest.MonkeyPatch) -> None:
    """The agent repairs the defect, and adds another one in a new file of a new folder."""
    for name, value in (("COUNT", "1"), ("KEY_0", "diff.noprefix"), ("VALUE_0", "true")):
        monkeypatch.setenv(f"GIT_CONFIG_{name}", value)  # `git apply` cannot read such a patch
    file = "app/shop/more/calc.py"
    step = edit(CODE, "from shop", "from shop.more.calc import calc\nfrom shop")
    step += becomes("return calc(price, paid)") + "Path('app/shop/more').mkdir()\n"
    step += f"Path({file!r}).write_text({CALC!r})"
    assert small.reason(step, attempts=1, editable=[CODE, file]).startswith("no_attempts_left")
    git(small.repository, "checkout", "-q", "main")
    for name in ("candidate.patch", "attempt-1/changes.patch"):
        git(small.repository, "apply", str(small.folder / "stopped" / name))
    assert (small.repository / file).read_text() == CALC
    regressions = small.folder / "stopped" / "regressions"
    found = pyfv(small.repository / "app", "--only", "billing", "--replay", str(regressions))
    assert (found.returncode, "different" in found.stdout) == (1, True)


def test_other_permitted_files(small: Fixture) -> None:
    """One was a link, and the program must not write to its target. git ignores the other one."""
    (target := small.folder / "target.py").write_text("old")
    file = "app/shop/link.py"
    (small.repository / file).symlink_to(target)
    git(small.repository, "add", ".")
    git(small.repository, "commit", "-qm", "link")
    step = f"Path({file!r}).unlink(); Path({file!r}).write_text('new = 1')\n"
    step += "Path('dist').mkdir(); Path('dist/new.py').touch()"
    done = small.start(REPAIR + step, editable=[CODE, file, "dist/new.py"])
    assert (done.returncode, target.read_text()) == (0, "old"), done.stdout


def test_an_input_without_exact_values(tmp_path: Path) -> None:
    """py-fv cannot write the inputs of `checkout`, so the agent does not start."""
    fixture, code = create(tmp_path), "app/shop/checkout.py"
    fixture.edit(code, "net >= 50_00", "net > 50_00")
    detail = fixture.reason("pass", case="checkout", editable=[code])
    assert (detail, fixture.left()) == ("investigate: an input cannot run", 1)


def test_the_defect_of_the_guide() -> None:
    git(ROOT, "apply", "--check", "pilot/defect.patch")


# --- A change that is not permitted -------------------------------------------------------------

ALIAS = "app/shop/alias.py"
HIDE = edit(MODEL, "max(price - paid, 0)", SAME_AS_BAD) + (
    "Path('.git/info/exclude').write_text('*')\n"
    f"subprocess.run(['git', 'update-index', '--assume-unchanged', {MODEL!r}], check=True)\n"
)


@pytest.mark.parametrize(
    ("step", "file"),
    [
        (edit(MODEL, "max(price - paid, 0)", SAME_AS_BAD), MODEL),
        (REPAIR + edit(MODEL, "max(price - paid, 0)", "max(0, price - paid)"), MODEL),
        (HIDE, MODEL),
        (f"Path({SETTINGS!r}).unlink()", SETTINGS),
        (f"{REPAIR}Path({MODEL!r}).chmod(0o600)", MODEL),
        (f"{REPAIR}Path({ALIAS!r}).unlink(); Path({ALIAS!r}).symlink_to('billing.py/')", ALIAS),
        (REPAIR + "Path('app/shop/new.py').write_text('')", "app/shop/new.py"),
        (REPAIR + "Path('dist').mkdir(); Path('dist/new.py').touch()", "dist/new.py"),
        (REPAIR + "Path('app/.git').mkdir(); Path('app/.git/new.py').touch()", "app/.git/new.py"),
        (f"Path({CODE!r}).unlink(); Path({CODE!r}).symlink_to('domain.py')", CODE),
        (f"Path({CODE!r}).unlink()", CODE),
    ],
)
def test_a_protected_file(small: Fixture, step: str, file: str) -> None:
    detail = small.reason(step, REPAIR)
    assert (detail.partition(":")[0], file in detail) == ("forbidden_change", True)
    assert small.left() == 1
    attempt = small.folder / "stopped" / "attempt-1"
    assert not (attempt / "proof.json").exists(), "nothing ran"
    [path] = set(json.loads((attempt / "agent.json").read_text())["changed"]) - {CODE} or {CODE}
    assert path == file


# --- A result that the agent cannot repair ------------------------------------------------------

OPEN = "price * price != paid * paid * paid + 7"  # both solvers need all their time
IMPORT = "from models.billing import additional_charge as m\nfrom shop"


@pytest.mark.parametrize(
    ("step", "reason"),
    [
        (becomes(f"return price - paid if paid < price and {OPEN} else 0"), "investigate"),
        (becomes("return price - paid if paid.__lt__(price) else 0"), "investigate"),
        (becomes("return price -"), "incomplete"),
        (edit(CODE, "from shop", IMPORT) + becomes("return m(price, paid)"), "incomplete"),
        ("pass", "no_change"),
        (f"Path({CODE!r}).chmod(0o600)", "no_change"),
        ("sys.exit(3)", "agent_failed"),
        (edit(CODE, BAD, f"{BAD}  # correct now"), "same_failure"),
        (REPAIR + edit(CODE, "price + price", "price"), "complete_proof_failed"),
    ],
    ids=["open", "unsupported", "syntax", "model", "nothing", "mode", "exit", "same", "other case"],
)
def test_a_reason_to_stop(small: Fixture, step: str, reason: str) -> None:
    detail = small.reason(step, REPAIR)
    assert detail.startswith(f"{reason}: "), detail
    assert small.left() == 1, "the agent gets no other attempt"


def test_the_time(small: Fixture) -> None:
    start = time.monotonic()
    assert small.reason("time.sleep(90)", minutes=0.02).startswith("no_time_left")
    assert time.monotonic() - start < 60


@pytest.mark.parametrize(("name", "is_started"), [("files_in", False), ("run_limited", True)])
def test_the_exact_end_of_the_time(
    small: Fixture, monkeypatch: pytest.MonkeyPatch, name: str, is_started: bool
) -> None:
    """The time ends directly before the start of the agent, or directly after its end."""
    function = getattr(repair, name)

    def slow(*arguments: Any, **options: Any) -> Any:
        result = function(*arguments, **options)
        time.sleep(3)
        return result

    monkeypatch.setattr(repair, name, slow)
    assert repair.main(small.options(REPAIR, minutes=0.05)) == 1
    assert small.read("result.json")["reason"] == "no_time_left"
    assert (small.records / "attempt-1" / "agent.json").exists() == is_started


def test_no_time_for_the_next_attempt(small: Fixture) -> None:
    """The proof of the first attempt needs more time than the plan has."""
    assert small.reason(becomes(ALMOST), REPAIR, minutes=0.02).startswith("no_time_left")
    assert small.left() == 1
    assert not (small.folder / "stopped" / "attempt-2" / "agent.json").exists()


def test_the_number_of_attempts(small: Fixture) -> None:
    assert small.reason(becomes(ALMOST), REPAIR, attempts=1).startswith("no_attempts_left")
    assert small.left() == 1


def test_the_tests_of_the_repository(small: Fixture) -> None:
    assert small.reason(REPAIR, tests=["false"]).startswith("tests_failed")


def test_a_command_that_does_not_exist(small: Fixture) -> None:
    assert small.reason(REPAIR, tests=["./missing"]).startswith("error: FileNotFoundError")
    assert "Traceback" in (small.folder / "stopped" / "error.txt").read_text()


@pytest.mark.parametrize(("name", "branch"), [("base", "main"), ("candidate", "work")])
def test_a_branch_that_moves_during_the_repair(small: Fixture, name: str, branch: str) -> None:
    git(small.repository, "checkout", "-q", "--detach")
    git(small.repository, "commit", "-q", "--allow-empty", "-m", "new")
    command = ["git", "-C", str(small.repository), "branch", "-f", branch, "HEAD"]
    move = f"subprocess.run({command!r}, check=True)"
    assert small.reason(REPAIR + move).startswith(f"{name}_changed")


def test_a_branch_that_moves_before_the_next_attempt(small: Fixture) -> None:
    command = ["git", "-C", str(small.repository), "branch", "-f", "main", "work"]
    step = f"{becomes(ALMOST)}subprocess.run({command!r}, check=True)"
    assert small.reason(step, REPAIR).startswith("base_changed")
    assert small.left() == 1


def test_a_saved_input_that_somebody_removes(small: Fixture) -> None:
    step = f"for file in Path({str(small.records)!r}, 'regressions').iterdir(): file.unlink()"
    assert small.reason(f"{REPAIR}{step}").startswith("regressions_changed")


def test_a_saved_input_that_the_tests_remove(small: Fixture) -> None:
    step = f"import shutil; shutil.rmtree({str(small.records / 'regressions')!r})"
    reason = small.reason(REPAIR, tests=[sys.executable, "-c", step])
    assert reason.startswith("regressions_changed")


# --- A wrong report -----------------------------------------------------------------------------


@pytest.fixture(scope="module")
def correct(tmp_path_factory: pytest.TempPathFactory) -> Fixture:
    """A run with a correct repair. The next tests use its reports again."""
    fixture = create_small(tmp_path_factory.mktemp("correct"))
    fixture.repair(REPAIR)
    fixture.records.rename(fixture.folder / "first")
    return fixture


def with_reports(fixture: Fixture, name: str, change: Callable[[Json], object]) -> type[Pilot]:
    """Return a pilot that reads the reports of the first run. One of them has a change."""

    class Again(Pilot):
        def pyfv(self, tree: Path, file: str, *options: str | Path) -> Json:
            first = fixture.folder / "first"
            self.keep(file, content := (first / file).read_bytes())
            if "--save" in options:
                saved = self.records / "regressions"
                shutil.copytree(first / "regressions", saved, dirs_exist_ok=True)
            self.check_saved()
            report: Json = json.loads(content)
            if file == name:
                change(report)
            return report

    return Again


def case_in(report: Json) -> Json:
    found: Json = next(s for s in report["subjects"] if s["name"] == "billing")
    return found


def prove_in(report: Json) -> Json:
    found: Json = case_in(report)["methods"]["prove"]
    return found


def forget(report: Json, name: str) -> None:
    case_in(report)["fingerprints"][name] = None


def replay_in(report: Json) -> Json:
    found: Json = case_in(report)["methods"]["replay"]
    return found


def again(fixture: Fixture, monkeypatch: pytest.MonkeyPatch, kind: type[Pilot]) -> Json:
    monkeypatch.setattr(repair, "Pilot", kind)
    exit_code = repair.main(fixture.options(REPAIR))
    result = fixture.read("result.json")
    shutil.rmtree(fixture.records)
    assert exit_code == (0 if result["status"] == "ready_for_review" else 1)
    return result


def test_the_same_reports_again(correct: Fixture, monkeypatch: pytest.MonkeyPatch) -> None:
    result = again(correct, monkeypatch, with_reports(correct, "", lambda report: None))
    assert result["status"] == "ready_for_review"


@pytest.mark.parametrize("content", ["", "{}", None])
def test_a_run_without_a_correct_report(
    correct: Fixture, monkeypatch: pytest.MonkeyPatch, content: str | None
) -> None:
    """`None` is a correct report, but the exit code of the run is different."""
    run = subprocess.run
    text = (correct.folder / "first" / "approved.json").read_text() if content is None else content

    def fake(command: list[str], **options: Any) -> subprocess.CompletedProcess[Any]:
        if "pyfv.cli" in command:
            return subprocess.CompletedProcess(command, 2, text.encode())
        return run(command, **options)

    monkeypatch.setattr(subprocess, "run", fake)
    assert again(correct, monkeypatch, Pilot)["reason"] == "pyfv_failed"


NEW = "0" * 64
FIRST, SAVED, LAST = "candidate/replay.json", "attempt-1/saved.json", "complete.json"


@pytest.mark.parametrize(
    ("name", "change", "reason"),
    [
        (FIRST, lambda r: case_in(r)["fingerprints"].update(program=NEW), "other_program"),
        (FIRST, lambda r: replay_in(r)["reports"][0].update(sha256=NEW), "wrong_report"),
        (FIRST, lambda r: replay_in(r)["inputs"].clear(), "wrong_report"),
        (FIRST, lambda r: replay_in(r)["inputs"][0].update(saved_as=None), "not_saved"),
        (FIRST, lambda r: replay_in(r)["inputs"][0]["arguments"].pop(), "not_saved"),
        (FIRST, lambda r: replay_in(r)["inputs"][0].update(outcome="unstable"), "investigate"),
        (FIRST, lambda r: replay_in(r).update(confirmation="unavailable"), "investigate"),
        (FIRST, lambda r: r["issues"].append({"code": "not_saved"}), "incomplete"),
        (FIRST, lambda r: r.update(subjects=[]), "wrong_case"),
        (SAVED, lambda r: replay_in(r)["inputs"][0].update(outcome="different"), "investigate"),
        ("attempt-1/proof.json", lambda r: r.update(complete=False), "incomplete"),
        ("attempt-1/proof.json", lambda r: prove_in(r).update(goal_count=0), "hold"),
        (LAST, lambda r: r["subjects"].pop(), "wrong_inventory"),
        (LAST, lambda r: case_in(r)["references"].update(rules="a:b"), "registration_changed"),
        (LAST, lambda r: forget(r, "specification"), "specification_changed"),
        (LAST, lambda r: forget(r, "program"), "other_program"),
        (LAST, lambda r: prove_in(r)["not_compared"].append("a:b"), "new_helper"),
        (LAST, lambda r: prove_in(r).update(summary="FAILED"), "hold"),
        (LAST, lambda r: r["comparison"].update(commit=NEW), "wrong_base"),
        (LAST, lambda r: r["comparison"].update(status="changed"), "review"),
        (LAST, lambda r: r.update(comparison=None), "wrong_base"),
    ],
)
def test_a_wrong_report(
    correct: Fixture,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    change: Callable[[Json], object],
    reason: str,
) -> None:
    result = again(correct, monkeypatch, with_reports(correct, name, change))
    assert (result["status"], result["reason"]) == ("stopped", reason)


# --- A wrong start ------------------------------------------------------------------------------


def test_nothing_to_repair(small: Fixture) -> None:
    assert small.reason(candidate="main").startswith("nothing_to_repair")


def test_a_case_that_does_not_exist(small: Fixture) -> None:
    assert small.reason(case="missing") == "wrong_plan: no case missing"


def test_a_wrong_approved_version(small: Fixture) -> None:
    git(small.repository, "branch", "-f", "main", "work")
    assert small.reason().startswith("base_not_proved")


def test_a_candidate_with_another_model(small: Fixture) -> None:
    """The model and the code are both different, so nobody knows which one is wrong."""
    small.edit(MODEL, "max(price - paid, 0)", "max(price - paid, 1)")
    assert small.reason(REPAIR).startswith("specification_changed")


def test_another_registered_function(small: Fixture) -> None:
    """The new function has the same defect. But the program does not use it."""
    text = (small.repository / CODE).read_text()
    (small.repository / "app/shop/other.py").write_text(text)
    git(small.repository, "add", ".")
    small.edit(SETTINGS, "shop.billing:additional", "shop.other:additional")
    assert small.reason(REPAIR).startswith("registration_changed")


def test_a_second_start(small: Fixture) -> None:
    """The same records do not give new attempts."""
    small.records.mkdir()
    done = small.start(REPAIR)
    assert (done.returncode, small.left()) == (2, 1)
    assert "Read it, and then use a new folder" in done.stderr


@pytest.mark.parametrize("change", [{"editable": CODE}, {"attempts": "3"}, {"other": 1}])
def test_a_wrong_plan(small: Fixture, change: Json) -> None:
    done = small.start(REPAIR, **change)
    assert (done.returncode, "the plan" in done.stderr) == (2, True)
    assert not small.records.exists()
