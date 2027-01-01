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
from pyfv.config import PROVE, TEST, Case, System
from pyfv.facts import decision_as_data, facts_in
from pyfv.gate import Action, Decision, decide
from pyfv.generator import VERSION
from pyfv.outcome import shown
from pyfv.proving import Report
from pyfv.replay import Outcome, Replay
from pyfv.reports import exit_code_of, next_action_of
from pyfv.testing import Finding as TestFinding
from pyfv.testing import GeneratedRun
from pyfv.tla import TOOLS_VERSION, Result
from pyfv.witness import Witness, arguments_as_data, as_data
from pyfv.worker import Identity

SCHEMA_VERSION = 1  # a change that is not only an addition needs a new number
LONGEST = 10_000  # the characters of one text, because a project can make a text very long
MOST = 1_000  # the lines of one list of texts
MOST_IN_JSON = 2**53  # many programs cannot read a larger number exactly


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
    gate: bool = False  # the strict rules decide


@dataclass(slots=True)
class Subject:
    """A registered case or system that the user selected."""

    name: str
    registered: Case | System
    result: Report | Result | Replay | None = None  # None if no check ran
    tested: GeneratedRun | None = None  # None if no generated test ran
    identity: Identity | None = None  # of a case
    is_skipped: bool = False  # a system without `--tla`

    @property
    def kind(self) -> str:
        return "case" if isinstance(self.registered, Case) else "system"

    @property
    def required(self) -> tuple[str, ...]:
        return self.registered.require if isinstance(self.registered, Case) else ("tlc",)

    @property
    def results(self) -> list[Report | Result | Replay | GeneratedRun]:
        return [result for result in (self.result, self.tested) if result is not None]

    @property
    def is_done(self) -> bool:
        """Return True if each required method has a result. The result can be a failure."""
        if self.is_skipped or isinstance(self.result, Replay):
            return True
        needs_test = TEST in self.required
        needs_result = self.required != (TEST,)
        has_result, has_test = self.result is not None, self.tested is not None
        return (has_result or not needs_result) and (has_test or not needs_test)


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
    # Only for `--gate`:
    head: str | None = None  # the checked commit
    is_dirty: bool | None = None  # True if the folder did not have exactly its files
    place: str | None = None  # the path of the project in the repository

    @property
    def is_complete(self) -> bool:
        """Return True if each planned part has a result. The result can be a failure."""
        has_results = all(subject.is_done for subject in self.subjects)
        has_comparison = self.options.base is None or self.compared is not None
        return self.is_planned and has_results and has_comparison

    @property
    def scope(self) -> str:
        if self.options.replay is not None:
            return "replay"
        if self.options.gate:
            return "gate"
        return "partial" if self.is_partial or not self.is_planned else "local"

    @property
    def decision(self) -> Decision | None:
        """Return the decision of the strict rules, only for `--gate`."""
        return decide(facts_in(results_as_data(self))) if self.options.gate else None

    @property
    def exit_code(self) -> int:
        if decision := self.decision:
            return decision.exit_code
        return exit_code_of(
            [result.ok for subject in self.subjects for result in subject.results],
            is_complete=self.is_complete and not self.issues,
            needs_approval=self.needs_approval and not self.options.accepts_changes,
        )

    @property
    def needs_approval(self) -> bool:
        return self.compared is not None and self.compared.needs_approval

    @property
    def next_action(self) -> str:
        if decision := self.decision:
            return decision.action
        is_partial = self.is_partial or self.compared is None
        return next_action_of(
            self.exit_code, needs_approval=self.needs_approval, is_partial=is_partial
        )


# --- Text ------------------------------------------------------------------------------------


def lines_of(subject: Subject) -> list[str]:
    """Return the lines of each method. One result never takes the place of another one."""
    tested = lines_of_tests(subject.name, subject.tested) if subject.tested else []
    return [*lines_of_result(subject), *tested]


def lines_of_tests(name: str, tested: GeneratedRun) -> list[str]:
    if tested.ok and tested.sample:
        number = len(tested.sample.rows)
        inputs = f"all {number} possible" if tested.sample.has_all else f"{number} generated"
        return [f"{name}: {tested.summary} ({inputs} inputs, this is not a proof)"]
    lines = []
    for finding in tested.findings:
        values = ", ".join(f"{a.name}={a.value!r}" for a in finding.arguments or ())
        lines += [f"{finding.outcome}: {values}" if finding.arguments else finding.outcome]
        lines += [f"  {finding.reason}"]
    return [f"{name}: {tested.summary} (generated tests)", *indented(map(short, lines))]


def lines_of_result(subject: Subject) -> list[str]:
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


def lines_of_decision(decision: Decision) -> list[str]:
    """Show each reason against the change. The results above already show the successes."""
    lines = []
    for finding in decision.findings:
        if finding.action is not Action.ELIGIBLE:
            about = finding.obligation
            start = f"{about.name} ({about.method}): " if about else ""
            lines.append(start + finding.detail)
    return ["", f"Decision: {decision.action}", *indented(map(short, lines))]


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
    content, decision = results_as_data(run), run.decision
    end = {
        "gate": decision and decision_as_data(facts_in(content), decision),
        "next_action": run.next_action,
        "exit_code": run.exit_code,
    }
    return json.dumps(content | end, indent=2)


def results_as_data(run: Run) -> dict[str, Any]:
    """Return everything except the end of the report, which depends on these results."""
    options, project = run.options, run.place or run.options.project
    return {
        "schema_version": SCHEMA_VERSION,
        "scope": run.scope,
        "complete": run.is_complete,
        "run": {
            "versions": versions(),
            "project": project,
            "options": {
                "only": options.only,
                "tla": options.tla,
                "base": options.base,
                "accept_model_changes": options.accepts_changes,
                "replay": options.replay,
                "save": options.save,
                "gate": options.gate,
            },
            "head": run.head,
            "dirty": run.is_dirty,
        },
        "subjects": [subject_as_json(subject, project) for subject in run.subjects],
        "comparison": comparison_as_json(run),
        "issues": [
            {
                "code": issue.code,
                "message": short(issue.message),
                "subjects": [{"kind": s.kind, "name": s.name} for s in issue.subjects],
            }
            for issue in run.issues
        ],
    }


def versions() -> dict[str, str | None]:
    found: dict[str, str | None] = {"python": platform.python_version(), "tlc": TOOLS_VERSION}
    for name, package in (("pyfv", "py-fv"), ("z3", "z3-solver"), ("cvc5", "cvc5")):
        try:
            found[name] = metadata.version(package)
        except metadata.PackageNotFoundError:  # for example, it is only in PYTHONPATH
            found[name] = None
    return found


def subject_as_json(subject: Subject, project: str) -> dict[str, Any]:
    empty = {"summary": "SKIPPED" if subject.is_skipped else "NOT RUN"}
    methods: dict[str, Any] = dict.fromkeys(subject.required, empty)
    if isinstance(subject.result, Report):
        methods[PROVE] = report_as_json(subject.result)
    elif isinstance(subject.result, Replay):  # the required proof stays `NOT RUN`
        methods["replay"] = replay_as_json(subject.result)
    elif subject.result:
        methods["tlc"] = result_as_json(subject.result)
    if subject.tested:
        methods[TEST] = generated_as_json(subject.tested)
    registered = subject.registered
    has_result = subject.result is not None or subject.tested is not None
    known = (subject.identity if has_result else None) or Identity()
    identity = {"specification": known.specification, "program": known.program}
    return {
        "project": project,
        "kind": subject.kind,
        "name": subject.name,
        "references": registered.by_part() if isinstance(registered, Case) else asdict(registered),
        "required": [*subject.required],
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


def generated_as_json(tested: GeneratedRun) -> dict[str, Any]:
    """The seed alone is not enough to run a failure again, so this also has the input."""
    sample = tested.sample
    size = sample.size if sample else None
    return {
        "summary": tested.summary,
        "outcomes": [*tested.outcomes],
        "confirmation": tested.replay,
        "plan": asdict(tested.plan),
        "generator_version": VERSION,
        "sample": sample
        and {
            "unique": len(sample.rows),
            "domain_size": size if size is not None and size <= MOST_IN_JSON else None,
            "edges": sample.edges,
            "attempts": sample.attempts,
            "rejected": sample.rejected,
            "duplicates": sample.duplicates,
        },
        "findings": [generated_finding_as_json(finding) for finding in tested.findings],
    }


def generated_finding_as_json(finding: TestFinding) -> dict[str, Any]:
    arguments, original = (
        None if row is None else arguments_as_data(row)
        for row in (finding.arguments, finding.original)
    )
    return {
        "outcome": finding.outcome,
        "reason": short(finding.reason),
        "arguments": arguments,
        "model": finding.model,
        "code": finding.code,
        "original": original,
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
        "outcome": result.outcome,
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
                "lost": [short(line) for line in item.lost],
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
