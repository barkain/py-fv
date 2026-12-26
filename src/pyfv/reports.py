"""Read a JSON report again, and accept only what py-fv can write.

Nothing in a report is trusted. This builds the objects of a proof again, and calculates each part
that py-fv calculates too. So one changed part does not agree with the others any more. A person can
change all parts together. `check_proofs` then finds only what contradicts the present program.
"""

from dataclasses import dataclass
from types import NoneType
from typing import Any

import z3

from pyfv.config import Case
from pyfv.isolation import new_state
from pyfv.proving import Report, Translation
from pyfv.solve import Answer, Check, Problem, Status, combine
from pyfv.strict_json import FormError, hash_in, part, require, texts_in
from pyfv.witness import (
    Argument,
    Witness,
    WitnessError,
    WitnessStatus,
    arguments_in,
    breaks,
    check_arguments,
)

FAILURES = (Status.REFUTED, Status.CONFLICT)
WITHOUT_GOALS = ("NOT TRANSLATABLE", "NOT CHECKED")
NOT_RUN = "NOT RUN"
SUCCESSES = ("PROVED", "CHECKED", "SAME RESULTS")
METHODS = {"case": "prove", "system": "tlc"}
ACTIONS = {  # for each exit code
    0: ("none", "run_full", "review"),
    1: ("investigate",),
    2: ("hold",),
    3: ("review",),
}
RESULTS = {"reason", "goal_count", "goals", "not_compared"}


@dataclass(frozen=True, slots=True)
class Proof:
    """The finished proof of one case."""

    name: str
    case: Case
    report: Report
    specification: str | None = None  # None also for a report of an older version
    program: str | None = None

    @property
    def failures(self) -> tuple[Check, ...]:
        return tuple(check for check in self.report.checks if check.status in FAILURES)


def proofs_in(report: dict[str, Any]) -> list[Proof]:
    """Return each finished proof. Raise a FormError if py-fv never writes such a report."""
    scope = part(report, "scope", str)
    require(scope in ("local", "partial", "replay"), "scope is not valid")
    subjects = part(report, "subjects", list)
    names = [(part(item, "kind", str), part(item, "name", str)) for item in subjects]
    require(len({*names}) == len(names), "a case or a system appears two times")
    found, summaries = list[Proof](), list[str]()
    for (kind, name), subject in zip(names, subjects, strict=True):
        require(kind in METHODS, f"{name}: kind is not valid")
        require(texts_in(subject, "required") == (METHODS[kind],), f"{name}: required is not valid")
        methods = part(subject, "methods", dict)
        required = part(methods, METHODS[kind], dict)
        summary = part(required, "summary", str)
        require(("replay" in methods) <= (scope == "replay"), f"{name}: scope is not replay")
        if scope == "replay":  # it never contains a proof
            require(kind == "case" and summary == NOT_RUN, f"{name}: a replay is not a proof")
            summary = part(methods["replay"], "summary", str) if "replay" in methods else NOT_RUN
        elif kind == "case" and summary != NOT_RUN:
            found.append(proof_in(name, subject, required))
        if required["summary"] == NOT_RUN:
            require(RESULTS.isdisjoint(required), f"{name}: it has results, but it did not run")
        summaries.append(summary)
    check_end(report, summaries)
    return found


def exit_code_of(results: list[bool], *, is_complete: bool, needs_approval: bool) -> int:
    """Return the exit code of a run. Without any result, nothing was checked."""
    if not is_complete:
        return 2
    if not all(results):
        return 1
    if needs_approval:
        return 3
    return 0 if results else 2


def check_end(report: dict[str, Any], summaries: list[str]) -> None:
    """Compare the end of the report with the results of all cases and systems."""
    is_complete, issues = part(report, "complete", bool), part(report, "issues", list)
    options = part(part(report, "run", dict), "options", dict)
    require(not (is_complete and NOT_RUN in summaries), "complete is not correct")
    is_replay = options.get("replay") is not None  # an older version does not have this option
    require(is_replay == (report["scope"] == "replay"), "scope does not belong to the options")
    comparison = part(report, "comparison", dict, NoneType)
    has_base = part(options, "base", str, NoneType) is not None
    require(has_base == (comparison is not None), "the comparison does not belong to the options")
    needs_approval = has_base and part(comparison, "needs_approval", bool, NoneType) is True
    expected = exit_code_of(
        [summary in SUCCESSES for summary in summaries if summary not in (NOT_RUN, "SKIPPED")],
        is_complete=is_complete and not issues,
        needs_approval=needs_approval and not part(options, "accept_model_changes", bool),
    )
    require(part(report, "exit_code", int) == expected, f"exit_code must be {expected}")
    require(part(report, "next_action", str) in ACTIONS[expected], "next_action is not possible")


# --- One proof -------------------------------------------------------------------------------


def proof_in(name: str, subject: dict[str, Any], proof: dict[str, Any]) -> Proof:
    summary, reason = proof["summary"], part(proof, "reason", str, NoneType)
    is_old = "fingerprints" not in subject  # from a version before `--replay`
    checks = tuple(check_in(goal, is_old=is_old) for goal in part(proof, "goals", list))
    shared = texts_in(proof, "not_compared")
    is_count = part(proof, "goal_count", int) == len(checks)
    require(is_count, f"{name}: goal_count is not the number of goals")
    report = Report(checks, shared=shared)
    if reason is None:
        is_correct = bool(checks) and summary == report.verdict
    else:
        is_correct = not checks and summary in WITHOUT_GOALS
    require(is_correct, f"{name}: the goals do not give the summary {summary}")
    used = part(subject, "references", dict)
    rules = part(used, "rules", str, NoneType)
    case = Case(part(used, "code", str), part(used, "model", str), rules)
    if is_old:
        return Proof(name, case, report)
    hashes = part(subject, "fingerprints", dict)
    specification, program = hash_in(hashes, "specification"), hash_in(hashes, "program")
    has_program = specification is not None and summary != "NOT TRANSLATABLE"
    require((program is not None) == has_program, f"{name}: the fingerprints are not complete")
    return Proof(name, case, report, specification, program)


def check_in(goal: Any, *, is_old: bool) -> Check:
    name = part(goal, "name", str)
    try:
        where = part(goal, "where", str, NoneType) or ""
        is_inside_loop = part(goal, "is_inside_loop", bool)
        answers = answers_in(part(goal, "answers", dict))
        status = part(goal, "status", str)
        combined = combine(answers["z3"], answers["cvc5"])
        require(status == combined, f"the answers do not give the status {status}")
        example = part(goal, "display_values", dict)
        require(all(type(text) is str for text in example.values()), "display_values is not valid")
        has_values = answers["z3"] is Answer.REFUTED
        require(has_values or not example, "only z3 gives values, and it did not refute the goal")
        known = (name, where, combined, answers, example, is_inside_loop)
        if is_old:
            return Check(*known)
        path = None if part(goal, "result_path", list, NoneType) is None else goal["result_path"]
        is_result = part(goal, "is_result", bool)
        require(is_result == (path is not None), "is_result and result_path do not agree")
        fields = texts_in(goal, "result_path") if is_result else ()
        witness = witness_in(part(goal, "witness", dict, NoneType))
        require(is_possible(witness, answers, is_inside_loop), "the witness is not possible")
        return Check(*known, is_result, witness, fields)
    except ValueError as error:
        raise FormError(f"{name}: {error}") from error


def answers_in(data: dict[str, Any]) -> dict[str, Answer]:
    require(data.keys() == {"z3", "cvc5"}, "answers must have exactly z3 and cvc5")
    return {solver: Answer(text) for solver, text in data.items()}


def witness_in(data: dict[str, Any] | None) -> Witness | None:
    if data is None:
        return None
    status = WitnessStatus(part(data, "status", str))
    reason = part(data, "reason", str, NoneType)
    arguments = arguments_in(part(data, "arguments", list))
    is_candidate = status is WitnessStatus.CANDIDATE
    require(is_candidate == (reason is None), "the witness and its reason do not agree")
    require(is_candidate or not arguments, "only a candidate has arguments")
    return Witness(status, reason, arguments)


def is_possible(witness: Witness | None, answers: dict[str, Answer], is_inside_loop: bool) -> bool:
    """Return True if `solve` and `witness_of` can give this witness."""
    if Answer.REFUTED not in answers.values():
        return witness is None
    if witness is None:
        return False
    if is_inside_loop:
        return witness.status in (WitnessStatus.INTERMEDIATE, WitnessStatus.UNAVAILABLE)
    if answers["z3"] is not Answer.REFUTED:  # the values come only from z3
        return witness.status is WitnessStatus.UNAVAILABLE
    return witness.status is not WitnessStatus.INTERMEDIATE


# --- The present program ---------------------------------------------------------------------


def check_proofs(proofs: dict[str, Proof], case: Case, translation: Translation) -> None:
    """Compare proofs of the present program with its goals. Raise a FormError for a contradiction.

    `proofs` has the file of each proof. An input must break its own goal, and it must not break a
    proved one. This puts exact values into the goals. So it is a calculation, and nothing searches.
    """
    problems, parameters = translation.problems, translation.parameters or ()
    goals = [(p.name, p.is_inside_loop, p.is_result, p.path) for p in problems]
    for file, proof in proofs.items():
        checks = proof.report.checks
        found = [(c.name, c.is_inside_loop, c.is_result, c.path) for c in checks]
        is_same = found == goals and proof.report.shared == translation.shared
        reason = "its goals are not the goals of this program. Write a new report with this py-fv"
        require(is_same, f"{file}: {reason}")
        require(proof.case == case, f"{file}: it names other functions for the same program")
    known = [
        (number, file, check)
        for file, proof in proofs.items()
        for number, check in enumerate(proof.report.checks)
    ]
    claims = {number: claims_of(problems[number]) for number, _, _ in known}
    inputs = dict[tuple[Argument, ...], str]()
    for number, file, check in known:
        if check.witness and check.witness.status is WitnessStatus.CANDIDATE:
            place, arguments = f"{file}: {check.name}", check.witness.arguments
            try:
                check_arguments(arguments, parameters)
            except WitnessError as error:
                raise FormError(f"{place}: {error}") from error
            is_correct = breaks(claims[number], arguments, parameters)
            require(is_correct, f"{place}: the goal does not fail for its input")
            inputs.setdefault(arguments, file)
    proved = {number: file for number, file, check in known if check.status is Status.PROVED}
    for number, file in proved.items():
        for arguments, other in inputs.items():
            if breaks(claims[number], arguments, parameters):
                reason = f"it is proved, but it fails for an input in {other}"
                raise FormError(f"{file}: {problems[number].name}: {reason}")


def claims_of(problem: Problem) -> Any:
    solver = z3.Solver(ctx=new_state())
    solver.from_string(problem.text)
    return solver.assertions()
