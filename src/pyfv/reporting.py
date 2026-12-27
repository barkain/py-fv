"""The result of a run: text for a person, and JSON for a program.

`checker` puts each result into a `Run`. Both forms come from these objects, so nothing reads the
text again. `docs/REPORT.md` describes the JSON form.
"""

import json
import platform
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from importlib import metadata
from typing import Any

from pyfv.base import Comparison, OldModel
from pyfv.config import Case, System
from pyfv.outcome import shown
from pyfv.proving import Report
from pyfv.replay import Outcome, Replay
from pyfv.reports import exit_code_of, next_action_of
from pyfv.tla import TOOLS_VERSION, Result
from pyfv.witness import Witness, arguments_as_data, as_data
from pyfv.worker import Identity

SCHEMA_VERSION = 1  # a change that is not only an addition needs a new number
LONGEST = 10_000  # the characters of one text, because a project can make a text very long
MOST = 1_000  # the lines of one list of texts


# --- The result ------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Options:
    """What the user asked for."""

    project: str
    only: str | None = None
    tla: bool = False
    base: str | None = None
    accepts_changes: bool = False
    replay: str | None = None  # a file or a folder with inputs
    save: str | None = None


@dataclass(slots=True)
class Subject:
    """A registered case or system that the user selected."""

    name: str
    registered: Case | System
    result: Report | Result | Replay | None = None  # None if no check ran
    identity: Identity | None = None  # of a case
    is_skipped: bool = False  # a system without `--tla`

    @property
    def kind(self) -> str:
        return "case" if isinstance(self.registered, Case) else "system"


@dataclass(frozen=True, slots=True)
class Issue:
    """The reason why a part of the check is not available. The exit code is then 2."""

    code: str
    message: str
    subjects: tuple[Subject, ...] = ()


@dataclass(frozen=True, slots=True)
class Compared:
    commit: str
    items: tuple[Comparison, ...]

    @property
    def needs_approval(self) -> bool:
        return any(item.summary.needs_approval for item in self.items)


@dataclass(slots=True)
class Run:
    options: Options
    subjects: list[Subject] = field(default_factory=list)
    is_planned: bool = False  # all selected subjects are in the list
    is_partial: bool = False  # the run leaves out a registered subject
    compared: Compared | None = None
    issues: list[Issue] = field(default_factory=list)

    @property
    def is_complete(self) -> bool:
        """Return True if each planned part has a result. The result can be a failure."""
        has_results = all(subject.result or subject.is_skipped for subject in self.subjects)
        has_comparison = self.options.base is None or self.compared is not None
        return self.is_planned and has_results and has_comparison

    @property
    def scope(self) -> str:
        if self.options.replay is not None:
            return "replay"
        return "partial" if self.is_partial or not self.is_planned else "local"

    @property
    def exit_code(self) -> int:
        return exit_code_of(
            [subject.result.ok for subject in self.subjects if subject.result],
            is_complete=self.is_complete and not self.issues,
            needs_approval=self.needs_approval and not self.options.accepts_changes,
        )

    @property
    def needs_approval(self) -> bool:
        return self.compared is not None and self.compared.needs_approval

    @property
    def next_action(self) -> str:
        is_partial = self.is_partial or self.compared is None
        return next_action_of(
            self.exit_code, needs_approval=self.needs_approval, is_partial=is_partial
        )


# --- Text ------------------------------------------------------------------------------------


def lines_of(subject: Subject) -> list[str]:
    name, result = subject.name, subject.result
    if subject.is_skipped:
        return [f"{name}: NOT CHECKED (use --tla)"]
    if isinstance(result, Report):
        return result.lines(name)
    if isinstance(result, Replay):
        return lines_of_replay(name, result)
    return [f"{name}: {result.summary}", *indented(result.details)] if result else []


def lines_of_replay(name: str, result: Replay) -> list[str]:
    equal = sum(item.outcome is Outcome.EQUAL for item in result.items)
    lines = []
    for item in result.items:
        values = ", ".join(f"{a.name}={a.value}" for a in item.arguments) or item.input.file
        goal = f" ({item.input.goal})" if item.input.goal else ""
        lines.append(f"{item.outcome}: {values}{goal}")
        if item.outcome is not Outcome.EQUAL and item.model and item.code:
            lines.append(f"  the model {shown(item.model)}, and the code {shown(item.code)}")
        lines += [f"  {item.reason}"] if item.reason else []
        lines += [f"  saved in {item.saved_as}"] if item.saved_as else []
    own = sum(given.case == name for given in result.unused)
    if own:
        lines.append(f"Not used: {own} inputs of {name} in the folder of --save")
    if others := len(result.unused) - own:
        lines.append(f"Not used: {others} inputs of other cases")
    unclear = {(given.file, given.case) for given in result.unused if not given.is_current}
    lines += [
        f"  {file}: check the name {case}, because this case has other functions now"
        for file, case in sorted(unclear)
    ]
    lines.append("This is not a proof. Run the check again without --replay.")
    head = f"{name}: {result.summary} ({equal}/{len(result.items)} inputs are equal)"
    return [head, *indented(short(line) for line in lines)]


def lines_of_comparison(ref: str, compared: Compared) -> list[str]:
    lines = ["", f"Specification compared with {ref} ({compared.commit[:7]}):"]
    for item in compared.items:
        lines += [f"{item.name}: {item.summary}", *indented(item.lines())]
    if compared.needs_approval:
        lines += ["", "A person must approve the changes to the specification."]
    return lines


def indented(lines: Iterable[str]) -> list[str]:
    return [f"  {line}" for line in lines]


def one_block(message: str) -> list[str]:
    """Indent all lines after the first one. A message can contain text of the project."""
    first, *others = message.splitlines() or [""]
    return [first, *indented(others)]


def printable(line: str) -> str:
    """Show each character that can start a new line or change the terminal as an escape."""
    return "".join(c if c.isprintable() else ascii(c)[1:-1] for c in line)


# --- JSON ------------------------------------------------------------------------------------


def as_json(run: Run) -> str:
    """Return one JSON object. It is only ASCII, so each terminal and each pipe can carry it."""
    options = run.options
    content = {
        "schema_version": SCHEMA_VERSION,
        "scope": run.scope,
        "complete": run.is_complete,
        "run": {
            "versions": versions(),
            "project": options.project,
            "options": {
                "only": options.only,
                "tla": options.tla,
                "base": options.base,
                "accept_model_changes": options.accepts_changes,
                "replay": options.replay,
                "save": options.save,
            },
            # py-fv does not know them. A trusted runner must add them itself.
            "head": None,
            "dirty": None,
        },
        "subjects": [subject_as_json(subject, options.project) for subject in run.subjects],
        "comparison": comparison_as_json(run),
        "issues": [
            {
                "code": issue.code,
                "message": short(issue.message),
                "subjects": [{"kind": s.kind, "name": s.name} for s in issue.subjects],
            }
            for issue in run.issues
        ],
        "next_action": run.next_action,
        "exit_code": run.exit_code,
    }
    return json.dumps(content, indent=2)


def versions() -> dict[str, str | None]:
    found: dict[str, str | None] = {"python": platform.python_version(), "tlc": TOOLS_VERSION}
    for name, package in (("pyfv", "py-fv"), ("z3", "z3-solver"), ("cvc5", "cvc5")):
        try:
            found[name] = metadata.version(package)
        except metadata.PackageNotFoundError:  # for example, it is only in PYTHONPATH
            found[name] = None
    return found


def subject_as_json(subject: Subject, project: str) -> dict[str, Any]:
    method = "prove" if subject.kind == "case" else "tlc"
    methods: dict[str, Any] = {method: {"summary": "SKIPPED" if subject.is_skipped else "NOT RUN"}}
    if isinstance(subject.result, Report):
        methods[method] = report_as_json(subject.result)
    elif isinstance(subject.result, Replay):  # the required proof stays `NOT RUN`
        methods["replay"] = replay_as_json(subject.result)
    elif subject.result:
        methods[method] = result_as_json(subject.result)
    known = subject.identity or Identity()
    identity = {"specification": known.specification, "program": known.program}
    return {
        "project": project,
        "kind": subject.kind,
        "name": subject.name,
        "references": asdict(subject.registered),
        "required": [method],
        "methods": methods,
        **({"fingerprints": identity} if subject.kind == "case" else {}),
    }


def report_as_json(report: Report) -> dict[str, Any]:
    reason = report.reason
    return {
        "summary": report.verdict,
        "reason": short(reason) if reason else None,
        "goal_count": len(report.checks),
        "goals": [
            {
                "name": check.name,
                "where": check.where or None,
                "status": check.status,
                "answers": dict(check.answers),
                "display_values": {name: short(text) for name, text in check.example.items()},
                "is_inside_loop": check.is_inside_loop,
                "is_result": check.is_result,
                "result_path": list(check.path) if check.is_result else None,
                "witness": check.witness and witness_as_json(check.witness),
            }
            for check in report.checks
        ],
        "not_compared": list(report.shared),
    }


def witness_as_json(witness: Witness) -> dict[str, Any]:
    return as_data(witness) | {"reason": short(witness.reason) if witness.reason else None}


def replay_as_json(result: Replay) -> dict[str, Any]:
    return {
        "summary": result.summary,
        "confirmation": result.confirmation,
        "reports": [{"file": report.file, "sha256": report.digest} for report in result.reports],
        "inputs": [
            {
                "file": item.input.file,
                "goal": item.input.goal,
                "outcome": item.outcome,
                "reason": short(item.reason) if item.reason else None,
                "confirms_goal": item.confirms_goal,
                "arguments": arguments_as_data(item.arguments),
                "model": item.model,
                "code": item.code,
                "saved_as": item.saved_as,
            }
            for item in result.items
        ],
        "unused_inputs": [asdict(given) for given in result.unused],
    }


def result_as_json(result: Result) -> dict[str, Any]:
    return {
        "summary": "CHECKED" if result.ok else result.summary,
        "states": result.states,
        "checks_deadlock": result.checks_deadlock,
        **texts(result.details),
    }


def comparison_as_json(run: Run) -> dict[str, Any] | None:
    if run.options.base is None:
        return None
    if run.compared is None:
        return {"status": "unavailable", "commit": None, "needs_approval": None, "items": []}
    is_same = all(item.summary.is_unchanged for item in run.compared.items)
    return {
        "status": "unchanged" if is_same else "changed",
        "commit": run.compared.commit,
        "needs_approval": run.compared.needs_approval,
        "items": [
            {
                "kind": item.summary.kind,
                "name": item.name,
                "summary": item.summary,
                "needs_approval": item.summary.needs_approval,
                **texts(item.details),
                "old_model": item.old_model and old_model_as_json(item.old_model),
            }
            for item in run.compared.items
        ],
    }


def old_model_as_json(old: OldModel) -> dict[str, Any]:
    return {
        "agrees": old.agrees,
        "message": short(old.message),
        "old_files": list(old.files),
        "prove": report_as_json(old.report) if old.report else None,
    }


def texts(lines: tuple[str, ...]) -> dict[str, Any]:
    left_out = max(0, len(lines) - MOST)
    return {"details": [short(line) for line in lines[:MOST]], "omitted_details": left_out}


def short(text: str) -> str:
    more = len(text) - LONGEST
    return text if more <= 0 else f"{text[:LONGEST]}… ({more} more characters)"
