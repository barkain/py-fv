# Strict rules for a protected CI job

These rules decide what can happen to a change: merge, review, repair, investigate or hold. The module [`pyfv/gate.py`](../src/pyfv/gate.py) contains them as one pure function, `decide`.

**Status: advisory.** The command `pyfv` does not use these rules yet, and its exit codes do not change. Some of the necessary facts do not exist yet. See [Limits](#limits).

## Facts

A trusted program collects the facts. A change must not be able to edit this program. `plan` and `evidence` must be a list or a tuple. `decide` copies them one time, and rejects any other object.

| Fact | Content |
| --- | --- |
| `plan` | Each method that must succeed, with its project, kind, name and method. For example `examples`, `case`, `billing`, `prove`. |
| `evidence` | One result for each entry of the plan. A result contains each different cause of a failure. |
| `integrity` | `valid`, or `partial`, `incomplete` or `stale`. A stale report describes another version. |
| `comparison` | The specification against the approved one: `unchanged`, `changed`, `weakened`, `bootstrap` (the first version) or `unavailable`. A new case is a change. |
| `approval` | `owner` approves exactly this change. `reduction` also accepts that a check becomes weaker. `none`, `label` and `stale` approve nothing. |
| `replay` | `confirmed` only if each difference has an input that gives the same difference again, for this version and this specification. One refuted goal without an input is enough for `unavailable`. Only a [witness](REPORT.md#the-witness-of-a-failed-goal) with the status `candidate` contains an input. The other values are `none`, `unstable` and `contradicts_proof`. The option [`--replay`](REPLAY.md) finds this fact for the report of a failed proof, except `contradicts_proof`. The program that collects the facts must also check everything in [this list](REPLAY.md#use-a-confirmation-in-another-program). |

Each method has its own outcomes:

| Method | Success | Difference | Other failure | No result |
| --- | --- | --- | --- | --- |
| `prove` | `PROVED` | `REFUTED` | `OPEN`, `CONFLICT`, `UNSUPPORTED` | `ERROR`, `NOT_CHECKED` |
| `test` | `TESTED` | `MISMATCH` | `EXHAUSTED`, `MODEL_ERROR` | `ERROR`, `NOT_CHECKED` |
| `tlc` | `CHECKED` | | `VIOLATION`, `WARNING`, `ZERO_STATES` | `ERROR`, `NOT_CHECKED` |

`TESTED` is never enough for a required proof. The results of `test` come from [generated tests](TESTS.md), but the command cannot run them yet.

## Order of the rules

The first rule that applies decides. The other reasons stay in the list of findings.

| | Condition | Exit code | Action |
| --- | --- | --- | --- |
| 1 | A fact has an unknown value. The plan is empty or contains an entry two times. A result is missing, not expected, given two times or not valid. The report is not `valid`, or the comparison is `unavailable`. | 2 | `hold` |
| 2 | The results contradict each other. A replay is not `confirmed`, although an input exists. A check fails without a difference. A check fails, and the specification also changed. | 1 | `investigate` |
| 3 | Only differences fail, each one is confirmed, and the specification did not change. | 1 | `repair` |
| 4 | All checks pass, and the change of the specification has no sufficient approval. | 3 | `review` |
| 5 | All checks pass, and the specification did not change. | 0 | `eligible` |
| 6 | All checks pass, and an owner approved the change. A `weakened` specification needs `reduction`. | 3 | `eligible` |

Only `eligible` permits a merge. The other checks and reviews of the repository are still necessary.

### Why an approved change keeps the exit code 3

The exit code describes the checks, and an approval is not a check. So the exit code of a changed specification is always 3, and the change stays visible. The action also uses the approval:

| Approval | Exit code | Action |
| --- | --- | --- |
| `none`, `label` or `stale` | 3 | `review` |
| `owner` or `reduction` | 3 | `eligible` |

An approval never changes a failed check. A failed check gives the exit code 1 or 2, with each approval.

### Details

- **Several causes.** A failed proof can contain a refuted goal and an open goal. The open goal makes a repair unsafe, so the action is `investigate`.
- **Contradictions.** A proof and a difference for the same case contradict each other. The same is true for a confirmed difference that no result contains. Then the model, the checker or the replay can be wrong.
- **A refuted proof with successful tests** is not a contradiction, because tests use only some inputs.
- **A success is alone.** A result with `PROVED` and another outcome is not valid.
- **No goals are not a proof.** The program that reads a [JSON report](REPORT.md) must accept a proof only if `summary` is `PROVED`, `goal_count` is more than 0 and equal to the number of goals, and each goal is `proved`. It must also keep the single goals and their inputs until the replay is complete.
- **Two projects** can use the same name for a case. The project is a part of the identity.

## Limits

- **The rules trust the facts.** For example, they do not know the old plan. If somebody removes a case, then `comparison` must say `weakened`.
- **The rules do not limit a repair.** The program that starts an agent must also check the number of attempts and the files that the agent changed.
- **The facts are not complete yet.** The command cannot run generated tests. The program in [`pilot`](../pilot/README.md) collects the facts from the report of a check and the report of a replay, but only for the repair of one case. The result of TLC does not name its cause as a fixed value, and nobody must read it from the text.
