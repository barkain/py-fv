"""Let a coding agent repair one case, and check its work. This is a pilot, not a part of `pyfv`.

    python pilot/repair.py PLAN --base REF --candidate REF --records FOLDER -- COMMAND ...

The agent is any command. It works in its own copy of the repository, and its last argument is the
name of a JSON file with the task. This program copies only the permitted files from there. It does
all checks itself, in new copies. It never merges. `README.md` in this folder describes the rules.
"""

import argparse
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
import traceback
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pyfv.config import read_systems
from pyfv.gate import Action, Evidence, Facts, Obligation, decide
from pyfv.git import GitError, environment, git
from pyfv.limits import run_limited
from pyfv.schema import REPORT, check_form
from pyfv.strict_json import decode, read_as

type Json = dict[str, Any]
type Subjects = dict[tuple[str, str], Json]  # kind and name of a case or a system

DEFAULTS: Json = {"attempts": 3, "minutes": 15, "tests": []}  # of the plan
SECONDS = 600  # for one run of py-fv or of the tests
IDENTITY = ["-c", "user.name=pilot", "-c", "user.email=pilot@localhost", "-c", "commit.gpgsign=0"]
GOALS = {"refuted": "REFUTED", "open": "OPEN", "conflict": "CONFLICT"}
SUMMARIES = {"PROVED": "PROVED", "CHECKED": "CHECKED", "NOT TRANSLATABLE": "UNSUPPORTED"}


class Stop(Exception):
    """The program stops, and a person must read the records."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(f"{reason}: {detail}")
        self.reason, self.detail = reason, detail


def need(is_correct: bool, reason: str, detail: str) -> None:
    if not is_correct:
        raise Stop(reason, detail)


@dataclass(frozen=True, slots=True)
class Plan:
    """What an agent can do. The agent must not be able to change this file."""

    project: str
    case: str
    editable: tuple[str, ...]  # from the root of the repository
    attempts: int
    minutes: int | float
    tests: tuple[str, ...]  # one command, for example for pytest, or nothing


@dataclass(frozen=True, slots=True)
class Examined:
    """The result of the proof and the replay of one commit."""

    action: Action  # REPAIR or ELIGIBLE. With another one, the program stops
    program: str | None
    failures: list[Json]  # each input for which the code and the model differ


@dataclass(slots=True)
class Pilot:
    plan: Plan
    command: list[str]
    source: Path  # the repository. Nothing here changes it
    names: dict[str, str]  # `base` and `candidate` -> the name that the user gave, or a hash
    refs: dict[str, str]  # `base` and `candidate` -> the commit at the start
    own: Path  # a copy that no agent and no function of the project uses
    records: Path
    approved: Subjects = field(default_factory=dict)
    saved: dict[str, str] = field(default_factory=dict)  # each regression -> its hash

    # --- The loop ---------------------------------------------------------------------------

    def run(self) -> str:
        """Return the commit of a correct repair. It still needs the normal review."""
        base, candidate = self.refs["base"], self.refs["candidate"]
        self.approved = self.approve(base)
        self.keep_patch("candidate.patch", base, candidate)
        found = self.examine(candidate, "candidate")
        need(found.action is not Action.ELIGIBLE, "nothing_to_repair", "the case is proved")
        commit, end = candidate, time.monotonic() + 60 * self.plan.minutes
        for number in range(1, self.plan.attempts + 1):
            self.check_refs()
            commit = self.attempt(number, commit, found.failures, end)
            before, found = found, self.examine(commit, f"attempt-{number}")
            if found.action is Action.ELIGIBLE:
                self.finish(commit, found.program)
                return commit
            is_new = any(failure not in found.failures for failure in before.failures)
            need(is_new, "same_failure", "each input fails in the same way as before")
        raise Stop("no_attempts_left", f"{self.plan.attempts} repairs did not pass")

    def attempt(self, number: int, commit: str, failures: list[Json], end: float) -> str:
        """Start the agent, and commit its change of the permitted files."""
        name, editable = f"attempt-{number}", self.plan.editable
        references = self.approved["case", self.plan.case]["references"]
        task = {"case": self.plan.case, "references": references, "editable": list(editable)}
        self.keep(f"{name}/task.json", text := as_text(task | {"failures": failures}))
        with self.copy_of(commit) as tree:
            (file := tree.parent / "task.json").write_text(text)
            before, start = files_in(tree), time.monotonic()
            need(start < end, "no_time_left", f"the limit is {self.plan.minutes} minutes")
            command, seconds = [*self.command, str(file)], int(end - start) + 1
            status, output = run_limited(command, tree, environment(), seconds, show=False)
            stopped, after = time.monotonic(), files_in(tree)
            paths = sorted(before.keys() | after.keys())
            changed = [path for path in paths if before.get(path) != after.get(path)]
            normal = [path for path in changed if path in after and stat.S_ISREG(after[path][0])]
            result = {"parent": commit, "seconds": round(stopped - start, 1), "exit_code": status}
            result |= {"changed": changed, "output": output}
            self.keep(f"{name}/agent.json", as_text(result))
            for path in normal:
                self.keep(f"{name}/files/{path}", (tree / path).read_bytes())
            forbidden = [path for path in changed if path not in editable or path not in normal]
            need(not forbidden, "forbidden_change", ", ".join(forbidden))
            in_time = status is not None and stopped <= end
            need(in_time, "no_time_left", "the agent did not stop in time")
            need(status == 0, "agent_failed", f"its exit code is {status}")
            new = self.commit_files(tree, changed, f"Repair {self.plan.case}: {name}")
        self.keep_patch(f"{name}/changes.patch", commit, new)
        return new

    def commit_files(self, tree: Path, paths: list[str], message: str) -> str:
        """Copy only these files into the own copy, and return the new commit."""
        for path in paths:
            (place := self.own / path).unlink(missing_ok=True)  # do not write through a link
            place.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(tree / path, place)
        git(self.own, "add", "-f", "--", *paths)  # also a file that git ignores
        is_new = bool(git(self.own, "diff", "--cached", "--name-only"))
        need(is_new, "no_change", "the agent changed no content")
        git(self.own, *IDENTITY, "commit", "-q", "-m", message)
        return commit_of(self.own, "HEAD")

    # --- The checks. `docs/REPLAY.md` has the list ------------------------------------------

    def approve(self, commit: str) -> Subjects:
        """Prove the approved commit, and return everything that each later version must have."""
        with self.copy_of(commit) as tree:
            report = self.pyfv(tree, "approved.json", *self.tla(tree))
        found = subjects_in(report)
        need(report["exit_code"] == 0, "base_not_proved", "the approved commit has a failed check")
        need(("case", self.plan.case) in found, "wrong_plan", f"no case {self.plan.case}")
        is_proof = found["case", self.plan.case]["required"] == ["prove"]
        need(is_proof, "wrong_plan", "the pilot repairs only a case that needs only a proof")
        return found

    def examine(self, commit: str, name: str) -> Examined:
        """Run the proof of the case, the replay of its failures, and all saved inputs."""
        saved, proof = self.records / "regressions", self.records / name / "proof.json"
        replays, fact = list[Json](), "none"
        with self.copy_of(commit) as tree:
            subject = self.run_case(tree, f"{name}/proof.json")
            if self.saved:
                replays.append(self.run_case(tree, f"{name}/saved.json", "--replay", saved))
            goals = subject["methods"]["prove"]["goals"]
            if failed := [goal["name"] for goal in goals if goal["status"] != "proved"]:
                options = "--replay", proof, "--save", saved
                replays.append(replay := self.run_case(tree, f"{name}/replay.json", *options))
                fact = replay["methods"]["replay"]["confirmation"]
                if fact == "confirmed":
                    self.check_replay(replay, digest_of(proof), failed)
        is_same = all(replay["fingerprints"] == subject["fingerprints"] for replay in replays)
        need(is_same, "other_program", "the proof and the replay are about other versions")
        given = [item for replay in replays for item in replay["methods"]["replay"]["inputs"]]
        failures = [item for item in given if item["outcome"] == "different"]
        if fact == "confirmed" and any(g["outcome"] not in ("equal", "different") for g in given):
            fact = "unstable"
        is_proved = subject["methods"]["prove"]["summary"] == "PROVED"
        if is_proved and any(item["outcome"] != "equal" for item in given):
            fact = "contradicts_proof"
        decision = decide(self.facts({("case", self.plan.case): subject}, "unchanged", fact))
        action, detail = decision.action, decision.findings[0].detail
        self.keep(f"{name}/decision.json", as_text({"action": action, "detail": detail}))
        need(action in (Action.REPAIR, Action.ELIGIBLE), action, detail)
        known = [{key: item[key] for key in ("arguments", "model", "code")} for item in failures]
        unique = [item for number, item in enumerate(known) if item not in known[:number]]
        return Examined(action, subject["fingerprints"]["program"], unique)

    def run_case(self, tree: Path, name: str, *options: str | Path) -> Json:
        """Check only the case. It must have the approved functions and the approved model."""
        report = self.pyfv(tree, name, f"--only={self.plan.case}", *options)
        codes = [issue["code"] for issue in report["issues"]]
        is_complete = report["complete"] and not codes and report["exit_code"] in (0, 1)
        need(is_complete, "incomplete", f"the exit code is {report['exit_code']} {codes}")
        found, key = subjects_in(report), ("case", self.plan.case)
        # `--only` also selects a system with this name. Its check is in the complete proof.
        possible = {key, ("system", self.plan.case)} & self.approved.keys()
        need(key in found, "wrong_case", "the report is about something else")
        need(found.keys() <= possible, "wrong_case", "the report has other subjects")
        for each, subject in found.items():
            self.check_subject(each, subject)
        return found[key]

    def check_subject(self, key: tuple[str, str], subject: Json) -> None:
        old = self.approved[key]
        is_same = all(old[part] == subject[part] for part in ("references", "required"))
        need(is_same, "registration_changed", f"{key[1]} has other functions or methods")
        if key[0] == "case":
            new, approved = (s["fingerprints"]["specification"] for s in (subject, old))
            is_same = new is not None and new == approved
            need(is_same, "specification_changed", f"{key[1]} has another model, rule or type")

    def check_replay(self, replay: Json, digest: str, failed: list[str]) -> None:
        """Each failed goal of exactly this proof must have a saved input."""
        found = replay["methods"]["replay"]
        is_same = [report["sha256"] for report in found["reports"]] == [digest]
        need(is_same, "wrong_report", "the replay used another report")
        is_same = Counter(failed) == Counter(given["goal"] for given in found["inputs"])
        need(is_same, "wrong_report", "the replay does not have the failed goals")
        for given in found["inputs"]:
            name = Path(given["saved_as"] or "").name
            need(name in self.saved, "not_saved", "an input has no file")
            saved = decode((self.records / "regressions" / name).read_bytes())
            model = replay["fingerprints"]["specification"]
            is_same = (saved["arguments"], saved["specification"]) == (given["arguments"], model)
            need(is_same, "not_saved", f"{name} is about another input or another model")

    def finish(self, commit: str, program: str | None) -> None:
        """Run the complete proof and the tests for the repair. Everything must pass."""
        with self.copy_of(commit) as tree:
            options = "--base", self.refs["base"], *self.tla(tree)
            report = self.pyfv(tree, "complete.json", *options)
        found, comparison = subjects_in(report), report["comparison"] or {}
        need(report["exit_code"] == 0, "complete_proof_failed", f"exit code {report['exit_code']}")
        is_same = found.keys() == self.approved.keys()
        need(is_same, "wrong_inventory", "the cases and systems are not the approved ones")
        for key, subject in found.items():
            self.check_subject(key, subject)
            new, old = (s["methods"].get("prove", {}) for s in (subject, self.approved[key]))
            is_same = new.get("not_compared") == old.get("not_compared")
            need(is_same, "new_helper", f"{key[1]} has another common helper")
        new = found["case", self.plan.case]["fingerprints"]["program"]
        is_same = new is not None and new == program
        need(is_same, "other_program", "the two proofs are about other versions")
        is_same = comparison.get("commit") == self.refs["base"]
        need(is_same, "wrong_base", "the comparison used another commit")
        decision = decide(self.facts(found, comparison["status"], "none"))
        need(decision.action is Action.ELIGIBLE, decision.action, decision.findings[0].detail)
        if self.plan.tests:
            with self.copy_of(commit) as tree:
                command = [*self.plan.tests]
                status, output = run_limited(command, tree, environment(), SECONDS, show=False)
            self.keep("tests.json", as_text({"exit_code": status, "output": output}))
            need(status == 0, "tests_failed", f"their exit code is {status}")
        self.check_saved()
        self.check_refs()

    def facts(self, found: Subjects, comparison: str, replay: str) -> Facts:
        plan = {
            Obligation(self.plan.project, *key, method): subject["methods"][method]
            for key, subject in found.items()
            for method in self.approved[key]["required"]
        }
        results = [Evidence(each, outcomes_of(each.method, plan[each])) for each in plan]
        return Facts([*plan], results, "valid", comparison, "none", replay)

    def check_saved(self) -> None:
        """No run and no agent can change or remove a saved input. py-fv can add new ones."""
        folder = self.records / "regressions"
        found = {file.name: digest_of(file) for file in sorted(folder.glob("*"))}
        is_same = found | self.saved == found
        need(is_same, "regressions_changed", "a saved input is not there, or it is different")
        self.saved = found

    def check_refs(self) -> None:
        for name, commit in self.refs.items():
            is_same = commit_of(self.source, self.names[name]) == commit
            need(is_same, f"{name}_changed", f"{self.names[name]} is not {commit} any more")

    # --- Tools ------------------------------------------------------------------------------

    @contextmanager
    def copy_of(self, commit: str) -> Iterator[Path]:
        """Return a new copy of a commit. Nothing from an earlier run or an agent is there."""
        git(self.own, "checkout", "-q", "--detach", commit)
        with tempfile.TemporaryDirectory(prefix="pilot-") as place:
            tree = Path(place).resolve() / "tree"
            git(self.own, "clone", "-q", "--no-hardlinks", str(self.own), str(tree))
            yield tree

    def pyfv(self, tree: Path, name: str, *options: str | Path) -> Json:
        """Run the installed py-fv, and keep its report. The version in the copy is not used."""
        command = [sys.executable, "-I", "-m", "pyfv.cli", self.plan.project, *map(str, options)]
        command += ["--format", "json"]
        try:
            run = subprocess.run(command, cwd=tree, capture_output=True, timeout=SECONDS)
        except subprocess.TimeoutExpired as error:
            raise Stop("pyfv_failed", f"no report after {SECONDS} seconds") from error
        self.keep(name, run.stdout)
        try:
            check_form(report := decode(run.stdout), REPORT)
        except ValueError as error:
            raise Stop("pyfv_failed", f"{name} is not a report: {error}") from error
        need(report["exit_code"] == run.returncode, "pyfv_failed", f"exit code {run.returncode}")
        self.check_saved()
        found: Json = report
        return found

    def tla(self, tree: Path) -> list[str]:
        return ["--tla"] if read_systems(tree / self.plan.project) else []

    def keep_patch(self, name: str, old: str, new: str) -> None:
        """Keep the exact difference. This git command does not use the settings of the user."""
        self.keep(name, git(self.own, "diff-tree", "-p", "--binary", old, new))

    def keep(self, name: str, content: str | bytes) -> None:
        file = self.records / name
        file.parent.mkdir(parents=True, exist_ok=True)
        data = content if isinstance(content, bytes) else content.encode(errors="surrogateescape")
        file.write_bytes(data)


def files_in(tree: Path) -> dict[str, tuple[int, str]]:
    """Return the mode and the exact content of each file, except the folder `.git` of the copy.

    git itself does not list an ignored file, and an agent can hide other ones from it.
    """

    def refuse(error: OSError) -> None:
        raise error

    result = dict[str, tuple[int, str]]()
    for folder, folders, names in tree.walk(on_error=refuse):
        if folder == tree and ".git" in folders:
            folders.remove(".git")
        for file in (folder / name for name in names):
            mode, content = file.lstat().st_mode, ""
            if stat.S_ISREG(mode):
                content = digest_of(file)
            elif stat.S_ISLNK(mode):
                content = os.readlink(file)  # `Path.readlink` removes a slash at the end
            result[file.relative_to(tree).as_posix()] = mode, content
    return result


def subjects_in(report: Json) -> Subjects:
    return {(subject["kind"], subject["name"]): subject for subject in report["subjects"]}


def outcomes_of(method: str, result: Json) -> tuple[str, ...]:
    """Return each cause of a failure. An unknown value is never a success."""
    if method == "test":
        return tuple(result.get("outcomes", ("NOT_CHECKED",)))
    if result["summary"] == "FAILED" and method == "prove":
        failed = {goal["status"] for goal in result["goals"]} - {"proved"}
        return tuple(sorted(GOALS[status] for status in failed)) or ("ERROR",)
    is_empty = method == "prove" and result["summary"] == "PROVED" and not result["goal_count"]
    return ("ERROR",) if is_empty else (SUMMARIES.get(result["summary"], "NOT_CHECKED"),)


def digest_of(file: Path) -> str:
    return hashlib.sha256(file.read_bytes()).hexdigest()


def as_text(content: Any) -> str:
    return json.dumps(content, indent=2) + "\n"


def commit_of(repository: Path, ref: str) -> str:
    return git(repository, "rev-parse", "--verify", f"{ref}^{{commit}}").strip()


def main(arguments: list[str] | None = None) -> int:
    """Return 0 for a correct repair, and 1 if a person must look at the records."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").partition("\n")[0])
    parser.add_argument("plan", type=Path, help="a TOML file with the limits of the agent")
    parser.add_argument("--repository", type=Path, default=Path())
    parser.add_argument("--base", required=True, help="the approved version")
    parser.add_argument("--candidate", required=True, help="the version with the failed proof")
    parser.add_argument("--records", type=Path, required=True, help="a new folder")
    parser.add_argument("command", nargs="+", help="the agent, after `--`")
    given = parser.parse_args(arguments)
    records, source = given.records.resolve(), given.repository.resolve()
    names = {"base": given.base, "candidate": given.candidate}
    if records.exists():  # a second start gives no new attempts. A person must decide this
        parser.error(f"{records} exists. Read it, and then use a new folder")
    try:
        settings = tomllib.loads(given.plan.read_text(encoding="utf-8"))
        plan = read_as(Plan, DEFAULTS | settings, "the plan")
        refs = {name: commit_of(source, ref) for name, ref in names.items()}
    except (OSError, ValueError, GitError) as error:
        parser.error(str(error))
    (records / "regressions").mkdir(parents=True)
    start, result = time.monotonic(), dict[str, Any](refs)
    with tempfile.TemporaryDirectory(prefix="pilot-") as place:
        own = Path(place).resolve() / "own"
        pilot = Pilot(plan, given.command, source, names, refs, own, records)
        try:
            git(source, "init", "-q", str(own))
            git(own, "fetch", "-q", str(source), "+refs/*:refs/source/*", *refs.values())
            commit = pilot.run()
            pilot.keep_patch("repair.patch", refs["candidate"], commit)
            result |= {"status": "ready_for_review", "commit": commit}
        except Stop as stop:
            result |= {"status": "stopped", "reason": stop.reason, "detail": stop.detail}
        except Exception as error:  # a person must be able to see each end in the records
            pilot.keep("error.txt", traceback.format_exc())
            detail = f"{type(error).__name__}: {error}"
            result |= {"status": "stopped", "reason": "error", "detail": detail}
        result["seconds"] = round(time.monotonic() - start, 1)
        pilot.keep("result.json", text := as_text(result))
    print(text, end="")
    return 0 if result["status"] == "ready_for_review" else 1


if __name__ == "__main__":
    sys.exit(main())
