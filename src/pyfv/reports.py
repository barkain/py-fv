"""Read a JSON report again, and accept only what py-fv can write.

Nothing in a report is trusted. Each file must have the form of the published schema. Then this
calculates each part again that py-fv calculates from other parts. So one changed part does not
agree with the others any more. A person can change all parts together. `check_proofs` then finds
only what contradicts the present program.
"""

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from itertools import chain
from typing import Any

from pyfv.base import Comparison, OldModel, Summary
from pyfv.config import PROVE, TEST, Case
from pyfv.evaluation import Question, evaluate
from pyfv.facts import decision_as_data, facts_in
from pyfv.gate import decide
from pyfv.proving import Report, Translation, name_of_goal
from pyfv.schema import REPORT, check_form
from pyfv.solve import Answer, Check, Status, combine
from pyfv.strict_json import FormError, require
from pyfv.witness import (
    Argument,
    Parameter,
    Witness,
    WitnessError,
    WitnessStatus,
    arguments_in,
    check_arguments,
)

NOT_RUN, SKIPPED, NOT_CHECKED = "NOT RUN", "SKIPPED", "NOT CHECKED"
NOT_TESTED, TESTED = "NOT TESTED", "TESTED"
WITHOUT_GOALS = ("NOT TRANSLATABLE", NOT_CHECKED)
SUCCESSES = ("PROVED", "CHECKED", TESTED)
DID_NOT_RUN = "the proof did not run"
HASHES = "the fingerprints of two cases do not agree with their functions"
METHODS = (PROVE, TEST, "tlc", "replay")
RESULTS = {  # the fields of a check that ran
    *("outcomes", "confirmation", "plan", "generator_version", "sample", "findings"),
    *("reason", "goal_count", "goals", "not_compared"),
    *("outcome", "states", "checks_deadlock", "details", "omitted_details"),
}


@dataclass(frozen=True, slots=True)
class FailedTest:
    """A generated test in a report that did not succeed."""

    name: str
    functions: Case
    problem: str


@dataclass(frozen=True, slots=True)
class Proof:
    """What a report says about one case."""

    name: str
    functions: Case
    report: Report
    problem: str | None = None  # why there are no goals
    specification: str | None = None  # None also for a report of an older version
    program: str | None = None


# --- What a run gives ------------------------------------------------------------------------


def exit_code_of(results: list[bool], *, is_complete: bool, needs_approval: bool) -> int:
    """Return the exit code of a run. Without any result, nothing was checked."""
    if not is_complete:
        return 2
    if not all(results):
        return 1
    if needs_approval:
        return 3
    return 0 if results else 2


def next_action_of(exit_code: int, *, needs_approval: bool, is_partial: bool) -> str:
    """Suggest a step. This is never a permission to merge.

    `needs_approval` does not depend on an option that accepts the changes.
    """
    if exit_code in (1, 2):
        return "hold" if exit_code == 2 else "investigate"
    if needs_approval:
        return "review"
    return "run_full" if is_partial else "none"


# --- A complete report -----------------------------------------------------------------------


def proofs_in(report: dict[str, Any]) -> list[Proof]:
    """Return the proof of each case. Raise a FormError if py-fv never writes such a report."""
    check_form(report, REPORT)
    run, scope = report["run"], report["scope"]
    options = run["options"]
    is_old = "replay" not in options  # from a version before `--replay`
    require(is_old == ("save" not in options), "run.options is not complete")
    is_replay = scope == "replay" or options.get("replay") is not None
    require(not is_replay, "it is the report of a replay. Use the report of the proof")
    require(options.get("save") is None, "the option --save needs --replay")
    names = [(subject["kind"], subject["name"]) for subject in report["subjects"]]
    require(len({*names}) == len(names), "a case or a system appears two times")
    is_gate, has_gate = options.get("gate") is True, "gate" in options
    require(has_gate == ("gate" in report), "gate is missing or not correct")
    require(is_gate == (scope == "gate"), "scope does not belong to the option --gate")
    proofs, results = list[Proof](), list[tuple[tuple[str, str], str]]()
    for (kind, name), subject in zip(names, report["subjects"], strict=True):
        only = options["only"]
        require(only in (None, name), f"{name}: the run was only about {only}")
        require(subject["project"] == run["project"], f"{name}: it belongs to another project")
        methods = subject["methods"].keys() & {*METHODS}
        is_correct = methods == {*subject["required"]}
        require(is_correct, f"{name}: the methods are not the required ones")
        has_hashes = kind == "case" and not is_old
        require(("fingerprints" in subject) == has_hashes, f"{name}: fingerprints is not correct")
        own = [(method, subject["methods"][method]) for method in subject["required"]]
        for method, result in own:
            results.append(((kind, name), result["summary"]))
            if result["summary"] in (NOT_RUN, SKIPPED):
                require(RESULTS.isdisjoint(result), f"{name}: it has results, but it did not run")
            elif method == "tlc":
                check_system(name, result, has_outcome=has_gate)
            elif method == TEST:
                check_tests(name, result)
            if method == PROVE:
                proofs.append(proof_in(name, subject, result, is_old=is_old))
            is_skipped = kind == "system" and not options["tla"]  # only a system can be skipped
            is_correct = (result["summary"] == SKIPPED) == is_skipped
            require(is_correct, f"{name}: the summary is not correct")
        has_run = any(result["summary"] not in (NOT_RUN, SKIPPED) for _, result in own)
        hashes = subject.get("fingerprints", {})
        require(has_run or not any(hashes.values()), f"{name}: it has hashes, but it did not run")
    check_hashes(proofs)
    check_issues(report, names, results)
    check_end(report, names, [summary for _, summary in results], is_old=is_old)
    return proofs


def check_hashes(proofs: Sequence[Proof]) -> None:
    """In one report, equal functions have equal hashes, and other functions have other hashes.

    A hash can be missing. Then it is missing for each name of these functions.
    """
    models = {(p.specification, (p.functions.model, p.functions.rules)) for p in proofs}
    programs = {(p.program, p.functions) for p in proofs}
    for pairs in (models, programs):
        known = [(digest, functions) for digest, functions in pairs if digest is not None]
        is_correct = all(len({*column}) == len(known) for column in zip(*known, strict=True))
        require(is_correct, HASHES)
    complete = [p for p in proofs if p.problem != DID_NOT_RUN]
    versions = {(p.functions, p.specification, p.program) for p in complete}
    require(len(versions) == len({p.functions for p in complete}), HASHES)


def arguments_of(report: dict[str, Any]) -> list[tuple[Argument, ...]]:
    """Return each exact input in a correct report, also for another case or an older model.

    Such an input can confirm nothing here. But no input can break a proved goal.
    """
    items = report["comparison"]["items"] if report["comparison"] else []
    proofs = [subject["methods"].get("prove") for subject in report["subjects"]]
    proofs += [item["old_model"]["prove"] for item in items if item["old_model"]]
    goals = [goal for proof in proofs if proof for goal in proof.get("goals", ())]
    witnesses = [witness_in(goal.get("witness")) for goal in goals]
    return [w.arguments for w in witnesses if w and w.status is WitnessStatus.CANDIDATE]


def check_system(name: str, result: dict[str, Any], *, has_outcome: bool) -> None:
    is_ok = result["summary"] == "CHECKED"
    outcome = result.get("outcome")
    is_same = is_ok == (outcome == "CHECKED")
    is_correct = is_same if has_outcome else outcome is None
    require(is_correct, f"{name}: outcome is not correct")
    found = {result["states"] is not None, result["checks_deadlock"] is not None}
    require(found == {is_ok}, f"{name}: only a complete search has states")


def check_tests(name: str, result: dict[str, Any]) -> None:
    """Calculate the summary again. The results of the single inputs are not in the report."""
    outcomes, sample = result["outcomes"], result["sample"]
    is_correct = outcomes == [*dict.fromkeys(f["outcome"] for f in result["findings"])]
    if outcomes == [TESTED]:
        has_inputs = sample is not None and sample["unique"] > 0
        is_correct = not result["findings"] and has_inputs and result["confirmation"] == "none"
    require(is_correct and bool(outcomes), f"{name}: the findings do not give these outcomes")
    failure = NOT_TESTED if "ERROR" in outcomes else "FAILED"
    summary = TESTED if outcomes == [TESTED] else failure
    require(result["summary"] == summary, f"{name}: the summary must be {summary}")


def check_issues(
    report: dict[str, Any],
    names: Sequence[tuple[str, str]],
    results: Sequence[tuple[tuple[str, str], str]],
) -> None:
    """Compare each reason for the exit code 2 with the results that it names."""
    found = [
        (issue["code"], [(item["kind"], item["name"]) for item in issue["subjects"]])
        for issue in report["issues"]
    ]
    for code, items in found:
        require({*items} <= {*names}, f"the issue {code} names a case or a system without a result")
    trivial = [name for name, summary in results if summary == NOT_CHECKED]
    named = [items for code, items in found if code == "not_independent"]
    is_correct = named == ([trivial] if trivial else [])
    require(is_correct, f"the issues do not agree with the summary {NOT_CHECKED}")
    untested = [[name] for name, summary in results if summary == NOT_TESTED]
    is_correct = untested == [items for code, items in found if code == "not_tested"]
    require(is_correct, f"the issues do not agree with the summary {NOT_TESTED}")


def check_end(
    report: dict[str, Any],
    names: Sequence[tuple[str, str]],
    summaries: Sequence[str],
    *,
    is_old: bool,
) -> None:
    """Compare the end of the report with the results of all cases and systems."""
    run, comparison, issues = report["run"], report["comparison"], report["issues"]
    options = run["options"]
    has_base = options["base"] is not None
    require(has_base == (comparison is not None), "the comparison does not belong to the options")
    if comparison is not None:
        is_full, has_lost = options["only"] is None, "gate" in options
        check_comparison(comparison, names, is_old=is_old, has_lost=has_lost, is_full=is_full)
    is_compared = not has_base or comparison["status"] != "unavailable"
    # Without a subject, only the run itself knows if it read the registration.
    is_complete = NOT_RUN not in summaries and is_compared and bool(summaries or report["complete"])
    require(report["complete"] == is_complete, "complete is not correct")
    if options.get("gate"):
        check_decision(report)
        return
    # A runner can add the commit itself. But the strict rules did not decide.
    require(report.get("gate") is None, "gate needs the option --gate")
    is_partial = report["scope"] == "partial"
    if summaries and (options["only"] is None or SKIPPED in summaries):
        require(is_partial == (SKIPPED in summaries), "scope is not correct")
    needs_approval = has_base and comparison["needs_approval"] is True
    expected = exit_code_of(
        [summary in SUCCESSES for summary in summaries if summary not in (NOT_RUN, SKIPPED)],
        is_complete=is_complete and not issues,
        needs_approval=needs_approval and not options["accept_model_changes"],
    )
    require(report["exit_code"] == expected, f"exit_code must be {expected}")
    require((expected == 2) == bool(issues), "the issues do not agree with the exit code")
    action = next_action_of(
        expected, needs_approval=needs_approval, is_partial=is_partial or not has_base
    )
    require(report["next_action"] == action, f"next_action must be {action}")


def check_decision(report: dict[str, Any]) -> None:
    """Apply the strict rules again."""
    run, issues = report["run"], report["issues"]
    options = run["options"]
    is_allowed = options["base"] is not None and options["only"] is None
    is_allowed &= not options["accept_model_changes"]
    require(is_allowed, "--gate does not permit these options")
    is_stale = any(issue["code"] == "stale_checkout" for issue in issues)
    require((run["dirty"] is True) == is_stale, "run.dirty does not agree with the issues")
    facts = facts_in(report)
    decision = decide(facts)
    is_correct = report["gate"] == decision_as_data(facts, decision)
    require(is_correct, "gate does not agree with the results")
    require(report["exit_code"] == decision.exit_code, f"exit_code must be {decision.exit_code}")
    require(report["next_action"] == decision.action, f"next_action must be {decision.action}")


def check_comparison(
    comparison: dict[str, Any],
    names: Sequence[tuple[str, str]],
    *,
    is_old: bool,
    has_lost: bool,
    is_full: bool,
) -> None:
    items = [comparison_in(i, is_old=is_old, has_lost=has_lost) for i in comparison["items"]]
    status, needs_approval = comparison["status"], None
    if status != "unavailable":
        is_same = all(item.summary.is_unchanged for item in items)
        require((status == "unchanged") == is_same, "comparison.status is not correct")
        needs_approval = any(item.summary.needs_approval for item in items)
        # A comparison is always about the complete project, also with `--only`.
        own = [(i.summary.kind, i.name) for i in items if i.summary.kind != "project"]
        require(len({*own}) == len(own), "comparison.items has a case or a system two times")
        present = {(i.summary.kind, i.name) for i in items if i.summary.is_present}
        is_correct = present == {*names} if is_full else present >= {*names}
        require(is_correct, "comparison.items does not agree with the subjects")
    has_result = needs_approval is not None
    require(has_result or not items, "comparison.items is not correct")
    require(has_result == (comparison["commit"] is not None), "comparison.commit is not correct")
    is_correct = comparison["needs_approval"] is needs_approval
    require(is_correct, "comparison.needs_approval is not correct")


def comparison_in(item: dict[str, Any], *, is_old: bool, has_lost: bool) -> Comparison:
    name, old, old_model = item["name"], item["old_model"], None
    if old is not None:
        proof = old["prove"]
        report = None if proof is None else report_in(name, proof, is_old=is_old)
        old_model = OldModel(old["message"], tuple(old["old_files"]), report)
        # The first reports do not say which goals are about the results.
        is_known = proof is None or all("is_result" in goal for goal in proof["goals"])
        is_correct = not is_known or old["agrees"] is old_model.agrees
        require(is_correct, f"{name}: agrees is not correct")
    summary = Summary(item["summary"])
    require(item["kind"] == summary.kind, f"{name}: kind is not correct")
    is_correct = item["needs_approval"] is summary.needs_approval
    require(is_correct, f"{name}: needs_approval is not correct")
    is_correct = old is None or summary is Summary.MODEL_CHANGED
    require(is_correct, f"{name}: only a changed model has an old model")
    has_details = not summary.is_unchanged and not summary.is_removed
    require(bool(item["details"]) == has_details, f"{name}: details is not correct")
    lost = item.get("lost", ())  # a report from before `--gate` does not have it
    is_correct = ("lost" in item) == has_lost and (summary.needs_approval or not lost)
    require(is_correct, f"{name}: lost is not correct")
    return Comparison(name, summary, tuple(item["details"]), old_model, tuple(lost))


# --- One proof -------------------------------------------------------------------------------


def proof_in(name: str, subject: dict[str, Any], result: dict[str, Any], *, is_old: bool) -> Proof:
    case = functions_in(subject["references"])
    if result["summary"] == NOT_RUN:
        return Proof(name, case, Report(()), DID_NOT_RUN)
    report = report_in(name, result, is_old=is_old)
    reason = result["reason"] or report.reason
    problem = None if report.checks else f"the proof has no goals: {reason}"
    if is_old:
        return Proof(name, case, report, problem)
    hashes = subject["fingerprints"]
    specification, program = hashes["specification"], hashes["program"]
    has_program = specification is not None and result["summary"] != "NOT TRANSLATABLE"
    require((program is not None) == has_program, f"{name}: the fingerprints are not complete")
    return Proof(name, case, report, problem, specification, program)


def failed_tests_in(report: dict[str, Any]) -> list[FailedTest]:
    """Return each required test without a success. `proofs_in` must have accepted the report."""
    reason = "the generated tests did not succeed, and --replay cannot use their inputs yet"
    return [
        FailedTest(subject["name"], functions_in(subject["references"]), reason)
        for subject in report["subjects"]
        if TEST in subject["required"] and subject["methods"][TEST]["summary"] != TESTED
    ]


def functions_in(references: dict[str, Any]) -> Case:
    return Case(references["code"], references["model"], references["rules"])


def report_in(name: str, proof: dict[str, Any], *, is_old: bool) -> Report:
    summary, reason = proof["summary"], proof["reason"]
    checks = tuple(check_in(goal, is_old=is_old) for goal in proof["goals"])
    is_count = proof["goal_count"] == len(checks)
    require(is_count, f"{name}: goal_count is not the number of goals")
    witnesses = [check.witness for check in checks if check.witness]
    parameters = {
        tuple((given.name, given.kind, type(given.value)) for given in witness.arguments)
        for witness in witnesses
        if witness.status is WitnessStatus.CANDIDATE
    }
    require(len(parameters) < 2, f"{name}: the goals have different parameters")
    report = Report(checks, shared=tuple(proof["not_compared"]))
    if summary in WITHOUT_GOALS:
        is_correct = not checks and reason not in (None, report.reason)
    elif is_old and not checks and reason is None:  # an older report does not give this reason
        is_correct = summary == report.verdict
    else:
        is_correct = (summary, reason) == (report.verdict, report.reason)
    require(is_correct, f"{name}: the goals do not give the summary {summary} with this reason")
    return report


def check_in(goal: dict[str, Any], *, is_old: bool) -> Check:
    try:
        answers = {solver: Answer(text) for solver, text in goal["answers"].items()}
        require(answers.keys() == {"z3", "cvc5"}, "answers must have exactly z3 and cvc5")
        status, example = combine(answers["z3"], answers["cvc5"]), goal["display_values"]
        require(goal["status"] == status, f"the answers do not give the status {goal['status']}")
        has_values = answers["z3"] is Answer.REFUTED
        require(has_values or not example, "only z3 gives values, and it did not refute the goal")
        is_inside_loop = goal["is_inside_loop"]
        known = (goal["name"], goal["where"] or "", status, answers, example, is_inside_loop)
        require(is_old == ("result_path" not in goal), "result_path is missing or not correct")
        fields = {"is_result", "witness"} & goal.keys()
        require(len(fields) == 2 or (is_old and not fields), "is_result or witness is missing")
        if not fields:  # one of the first reports
            return Check(*known)
        is_result, path = goal["is_result"], goal.get("result_path")
        is_correct = is_old or is_result == (path is not None)
        require(is_correct, "is_result and result_path do not agree")
        is_correct = path is None or goal["name"] == name_of_goal(".".join(["result", *path]))
        require(is_correct, "the name of the goal and result_path do not agree")
        witness = witness_in(goal["witness"])
        require(is_possible(witness, answers, is_inside_loop), "the witness is not possible")
        if witness and witness.status is WitnessStatus.CANDIDATE:
            exact = {argument.name: str(argument.value) for argument in witness.arguments}
            for name, text in example.items():  # z3 can leave out a value
                reason = f"display_values and the witness have different values of {name}"
                require(exact.get(name) == text, reason)
        return Check(*known, is_result, witness, tuple(path or ()))
    except ValueError as error:
        raise FormError(f"{goal['name']}: {error}") from error


def witness_in(data: dict[str, Any] | None) -> Witness | None:
    if data is None:
        return None
    status, reason = WitnessStatus(data["status"]), data["reason"]
    arguments, is_candidate = arguments_in(data["arguments"]), status is WitnessStatus.CANDIDATE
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


def check_signature(
    proofs: Iterable[tuple[str, Proof]],
    parameters: Sequence[Parameter],
    fields: Collection[tuple[str, ...]] | None,
) -> None:
    """Compare proofs with the signature of the present model.

    Both functions of a proof have the same parameters and the same type of result. So each proof
    with a present function has this signature, also with other code, other rules or without a hash.
    """
    for file, proof, check in ((f, p, check) for f, p in proofs for check in p.report.checks):
        place = f"{file}: {proof.name}: {check.name}"
        is_known = not check.is_result or fields is None or check.path in fields
        require(is_known, f"{place}: the result of the model does not have this field")
        if check.witness and check.witness.status is WitnessStatus.CANDIDATE:
            try:
                check_arguments(check.witness.arguments, parameters)
            except WitnessError as error:
                raise FormError(f"{place}: {error}") from error


def check_proofs(
    proofs: Sequence[tuple[str, Proof]],
    inputs: Mapping[tuple[Argument, ...], str],
    differences: Mapping[tuple[tuple[Argument, ...], tuple[str, ...] | None], str],
    translation: Translation,
    with_other_rules: Sequence[tuple[str, Proof]] = (),
) -> None:
    """Compare proofs of the present program with its goals. Raise a FormError for a contradiction.

    `proofs` has the file of each proof, also of another case with the same functions. `inputs` has
    the file of each known input, also from another program or for an older model. The input of a
    goal must break this goal. No input can break a proved goal, and no other proof can refute it.

    `differences` has the file of each input for which this program had another result than the
    model. Then at least one goal must be false. If the file names a field of the result, then the
    goal of this field must be false. This puts exact values into the goals. So nothing here is a
    search.

    `with_other_rules` has the proofs of the present code and model with other rules, or without a
    hash. The goals of the rules are the last ones, so all goals before them are the same. None of
    the last ones can be about the result.
    """
    problems, parameters = translation.problems, translation.parameters or ()
    goals = [(p.name, p.is_inside_loop, p.is_result, p.path) for p in problems]
    candidates = list[tuple[str, Question]]()
    proved, refuted = dict[int, str](), dict[int, str]()
    before_rules = max((n for n, p in enumerate(problems) if p.is_result), default=-1) + 1
    complete = [(file, proof, proof.report.checks, goals) for file, proof in proofs]
    partial = [
        (file, proof, proof.report.checks[:before_rules], goals[:before_rules])
        for file, proof in with_other_rules
    ]
    for file, proof in with_other_rules:
        has_other = any(check.is_result for check in proof.report.checks[before_rules:])
        require(not has_other, f"{file}: {proof.name}: a goal of its rules is about the result")
    for file, proof, checks, expected in (*complete, *partial):
        place = f"{file}: {proof.name}"
        found = [(c.name, c.is_inside_loop, c.is_result, c.path) for c in checks]
        is_same = found == expected and proof.report.shared == translation.shared
        reason = "its goals are not the goals of this program. Write a new report with this py-fv"
        require(is_same, f"{place}: {reason}")
        for number, check in enumerate(checks):
            if check.witness and check.witness.status is WitnessStatus.CANDIDATE:
                try:
                    arguments = check_arguments(check.witness.arguments, parameters)
                except WitnessError as error:
                    raise FormError(f"{place}: {check.name}: {error}") from error
                candidates.append((place, (number, arguments)))
            if check.status in (Status.PROVED, Status.REFUTED):
                (proved if check.status is Status.PROVED else refuted).setdefault(number, place)
    others = [(number, arguments) for number in proved for arguments in inputs]
    claims = {
        (given, path): [
            (number, given)
            for number, problem in enumerate(problems)
            if path is None or (problem.is_result and problem.path == path)
        ]
        for given, path in differences
    }
    asked = [*(question for _, question in candidates), *others, *chain(*claims.values())]
    answers = evaluate(problems, parameters, asked)
    for place, question in candidates:
        name = problems[question[0]].name
        require(
            answers[question] is False, f"{place}: {name}: the goal does not fail for its input"
        )
    for question in others:
        number, arguments = question
        reason = f"it is proved, but it fails for an input in {inputs[arguments]}"
        is_correct = answers[question] is not False
        require(is_correct, f"{proved[number]}: {problems[number].name}: {reason}")
    for number in proved.keys() & refuted.keys():
        reason = f"it is proved, but it is refuted in {refuted[number]}"
        raise FormError(f"{proved[number]}: {problems[number].name}: {reason}")
    for claim, questions in claims.items():
        is_correct = not questions or any(answers[question] is not True for question in questions)
        reason = "this program has no difference for its input, because all goals are true"
        if claim[1] is not None:
            reason = f"{problems[questions[0][0]].name}: the goal does not fail for its input"
        require(is_correct, f"{differences[claim]}: {reason}")
