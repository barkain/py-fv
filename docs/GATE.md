# Strict rules for a protected CI job

These rules decide what can happen to a change: merge, review, repair, investigate or hold. The option `--gate` uses them:

```bash
pyfv . --tla --base origin/main --gate
```

The checks are the same as without the option. At the end, the command prints one decision for the project, with each reason against the change:

```
billing: PROVED (3/3 goals)

Specification compared with origin/main (184c189):
billing: MODEL CHANGED
  shop/domain.py
  The new model permits fewer inputs, for example not paid=0, price=0
  The new code agrees with the old specification, if it uses the old version of shop/domain.py.

A person must approve the changes to the specification.

Decision: review
  the comparison is weakened, and the approval is none
```

**Status: advisory.** A change can also edit the command, the workflow file or the environment of the job. And the command does not know who approved a change, so a changed specification always gives `review`. A protected program must look at the approval. This program does not exist yet.

## What is different from the usual rules

| Situation | Usual exit code | With `--gate` |
| --- | --- | --- |
| A case or a system is new. This includes the first version with a registration. | 0 | 3, `review` |
| A system is registered, but `--tla` is missing. | 0 | 2, `hold` |
| py-fv cannot compare the model of a case, or a system, or another project. | 3 | 2, `hold` |
| The model [depends on the code](CI.md#what-py-fv-compares). An approval cannot help, because the next change of the code can change the model again. | 3 | 2, `hold` |
| The folder does not have [exactly the files of one commit](#one-commit). | No effect | 2, `hold` |
| No case and no system is registered any more. | 3 | 2, `hold` |
| TLC does not run to its end because of an error, for example in the specification. | 1 | 2, `hold` |
| `--only`, `--accept-model-changes` or `--replay` | Permitted | Not permitted |

In all other situations, the exit code is the same. If several situations occur together, the [order of the rules](#order-of-the-rules) decides. `--gate` never gives 0 if the usual exit code is not 0.

### One commit

The result must be about a commit, and not about other files in the folder. So py-fv compares the complete repository with `HEAD` before and after the checks. Each entry of the folder must be in the commit, or git must ignore it. So these are not permitted:

- a changed file, a new file or a staged file
- an entry that `git status` does not show: a named pipe, a socket, an empty folder, or a folder that py-fv cannot read
- a submodule without its files, or with another commit. Use `git submodule update --init --recursive`. The same rules apply to the files of each submodule.

The [report](REPORT.md) contains the commit in `run.head`.

Files that git ignores are permitted, for example a file that a build step writes. If the code uses such a file, the job must write it from the same commit.

### A weaker check

`weakened` means that the base version checks something, and the new version perhaps does not. Each message in the comparison names one loss:

| Message | Reason |
| --- | --- |
| `CASE REMOVED`, `SYSTEM REMOVED` or `PROJECT REMOVED` | The registration does not contain it any more. A case with a new name gives `CASE REMOVED` and `NEW CASE`. |
| `That project does not check it any more` | Another project does not register the case or the system any more. Perhaps it moved to this project. |
| `This version does not require a proof any more`, or `generated tests` | `require` has one method less. |
| `This version requires fewer inputs` | `testing.samples` is smaller. |
| `This version does not check X any more` | `X` is the earlier function in `code` or `rules`, an operator of a system, or an invariant, a property or `possible deadlocks` in the `.cfg` file. |
| `The new model permits fewer inputs, for example not X` | A type of a parameter is smaller. Both solvers compare the types of the two models. |
| `py-fv does not know if the new model permits fewer inputs` | For example, the model has other parameters, or py-fv cannot read the old one. |

This list is not complete. For example, a rule, an invariant or a constant in the `.cfg` file can change and then check less. The comparison is then `changed`. So an owner must read each change of the specification.

## Facts

The module [`pyfv/gate.py`](../src/pyfv/gate.py) contains the rules as one pure function, `decide`. The module [`pyfv/facts.py`](../src/pyfv/facts.py) collects the facts from the [JSON report](REPORT.md), and the report contains them in `gate`. So another program can calculate the decision again.

`plan` and `evidence` must be a list or a tuple. `decide` copies them one time, and rejects any other object.

| Fact | Content |
| --- | --- |
| `plan` | Each method that must succeed, with its project, kind, name and method. For example `examples`, `case`, `billing`, `prove`. |
| `evidence` | One result for each entry of the plan. A result contains each different cause of a failure. |
| `integrity` | `valid`, or `partial`, `incomplete` or `stale`. A stale report describes another version, or not exactly the files of one commit. |
| `comparison` | The specification against the approved one: `unchanged`, `changed`, `weakened`, `bootstrap` (the first version) or `unavailable`. A new case is a change. |
| `approval` | `owner` approves exactly this change. `reduction` also accepts that a check becomes weaker. `none`, `label` and `stale` approve nothing. |
| `replay` | `confirmed` only if each difference has an input that gives the same difference again, for this version and this specification. One refuted goal without an input is enough for `unavailable`. Only a [witness](REPORT.md#the-witness-of-a-failed-goal) with the status `candidate` contains an input. The other values are `none`, `unstable` and `contradicts_proof`. The option [`--replay`](REPLAY.md) finds this fact for the report of a failed proof, except `contradicts_proof`. `--gate` finds it only for generated tests. It does not replay the input of a failed proof, so the value is then `none`, and the action is `investigate`. The program that collects the facts must also check everything in [this list](REPLAY.md#use-a-confirmation-in-another-program). |

Each method has its own outcomes:

| Method | Success | Difference | Other failure | No result |
| --- | --- | --- | --- | --- |
| `prove` | `PROVED` | `REFUTED` | `OPEN`, `CONFLICT`, `UNSUPPORTED` | `ERROR`, `NOT_CHECKED` |
| `test` | `TESTED` | `MISMATCH` | `EXHAUSTED`, `MODEL_ERROR` | `ERROR`, `NOT_CHECKED` |
| `tlc` | `CHECKED` | | `VIOLATION`, `WARNING`, `ZERO_STATES`, `OPEN`, `UNSUPPORTED` | `ERROR`, `NOT_CHECKED` |

`TESTED` is never enough for a required proof. The results of `test` come from [generated tests](TESTS.md). In a report, they are in `methods.test.outcomes`. For TLC, `OPEN` means that the time was not enough, and `UNSUPPORTED` means that py-fv cannot translate the Python model.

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

- **The rules trust the facts.** For example, `decide` does not know the old plan. If somebody removes a case, then `comparison` must say `weakened`. `facts.py` does this.
- **The decision is not an approval.** The option `--gate` always uses the approval `none`. A protected program must find the real approval, and call `decide` again.
- **The check is only as good as its base version.** The command accepts each version after `--base`. The job must use the target branch.
- **The rules do not limit a repair.** The program that starts an agent must also check the number of attempts and the files that the agent changed.
- **One project.** Each run makes a decision about one project. If a repository has several projects, each one needs its own run.
- **git can miss a change.** git looks at the time and the size of a file before it reads the file. A program can change a file and then restore both. git also compares a file only after its own conversions, for example of the line ends.
- **The pilot has its own facts.** The program in [`pilot`](../pilot/README.md) collects them from the report of a check and the report of a replay, for the repair of one case.
