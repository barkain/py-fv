"""Collect the facts for `gate` from the JSON report of a run.

The command makes its decision from the same data that it prints. So the report contains every
fact, and another program can calculate the decision again. `docs/GATE.md` describes the facts.
"""

from collections.abc import Iterator
from dataclasses import asdict
from typing import Any

from pyfv.base import Summary
from pyfv.gate import Decision, Evidence, Facts, Obligation

type Json = dict[str, Any]

NOT_RUN, SKIPPED, NOT_CHECKED = "NOT RUN", "SKIPPED", "NOT CHECKED"

GOALS = {"proved": "PROVED", "refuted": "REFUTED", "open": "OPEN", "conflict": "CONFLICT"}


def facts_in(report: Json) -> Facts:
    """Read the facts. The command does not know who approved a change, so there is no approval."""
    results = [*results_in(report)]
    evidence = [
        Evidence(obligation, outcomes_of(obligation.method, result))
        for obligation, result in results
        if result["summary"] != NOT_RUN
    ]
    return Facts(
        plan=tuple(obligation for obligation, _ in results),
        evidence=tuple(evidence),
        integrity=integrity_of(report),
        comparison=comparison_of(report["comparison"]),
        approval="none",
        replay=replay_of(evidence, results),
    )


def results_in(report: Json) -> Iterator[tuple[Obligation, Json]]:
    for subject in report["subjects"]:
        for method in subject["required"]:
            identity = subject["project"], subject["kind"], subject["name"]
            yield Obligation(*identity, method), subject["methods"][method]


def outcomes_of(method: str, result: Json) -> tuple[str, ...]:
    """Return each cause of a failure. Only a complete list of proved goals is a proof."""
    summary = result["summary"]
    if summary in (NOT_RUN, SKIPPED, NOT_CHECKED):
        return ("NOT_CHECKED",)
    if method == "test":
        return tuple(result["outcomes"])
    if method == "tlc":
        return (result["outcome"],)
    if summary == "NOT TRANSLATABLE":
        return ("UNSUPPORTED",)
    goals = result["goals"]
    causes = tuple(sorted({GOALS[goal["status"]] for goal in goals} - {"PROVED"}))
    is_clear = len(goals) == result["goal_count"] > 0
    if not is_clear or summary != ("FAILED" if causes else "PROVED"):
        return ("ERROR",)  # the parts of the report do not fit together
    return causes or ("PROVED",)


def integrity_of(report: Json) -> str:
    """Only a run about exactly the files of one commit is valid."""
    is_dirty = report["run"]["dirty"]
    if not is_dirty and (report["issues"] or not report["complete"]):
        return "incomplete"
    if is_dirty is not False or report["run"]["head"] is None:
        return "stale"
    is_skipped = any(result["summary"] == SKIPPED for _, result in results_in(report))
    return "partial" if is_skipped else "valid"


def comparison_of(comparison: Json | None) -> str:
    """Summarize the comparison with the base version. The strictest item decides."""
    if comparison is None or comparison["status"] == "unavailable":
        return "unavailable"
    items = [Summary(item["summary"]) for item in comparison["items"]]
    if not all(summary.is_compared for summary in items):
        return "unavailable"
    has_lost = any(item["lost"] for item in comparison["items"])
    if has_lost or any(summary.loses_all for summary in items):
        return "weakened"
    if all(summary.is_unchanged for summary in items):
        return "unchanged"
    return "bootstrap" if all(summary.is_new for summary in items) else "changed"


def replay_of(evidence: list[Evidence], results: list[tuple[Obligation, Json]]) -> str:
    """Only a generated test confirms its own difference. This run never replays a failed proof."""
    found = {result.get("confirmation", "none") for _, result in results}
    if "unstable" in found:
        return "unstable"
    if any("REFUTED" in item.outcomes for item in evidence):
        return "none"
    return next((fact for fact in ("unavailable", "confirmed") if fact in found), "none")


def decision_as_data(facts: Facts, decision: Decision) -> Json:
    """Describe the decision for the report. The plan and the results are already there."""
    return {
        "integrity": facts.integrity,
        "comparison": facts.comparison,
        "approval": facts.approval,
        "replay": facts.replay,
        "findings": [
            {
                "action": finding.action,
                "reason": finding.reason,
                "detail": finding.detail,
                "obligation": finding.obligation and asdict(finding.obligation),
            }
            for finding in decision.findings
        ],
    }
