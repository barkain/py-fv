# The JSON report

A program, such as a CI job or a coding agent, can read the result of a run as JSON:

```bash
pyfv . --only billing --format json
```

The option changes only the standard output. The checks, the exit code and the messages on the standard error stay the same. Without the option, py-fv prints text as before.

The standard output contains exactly one JSON object. The output of the project goes to the standard error.

[`report.schema.json`](../src/pyfv/report.schema.json) describes each field. These examples are real output of the [billing example](../examples/README.md):

| Example | Situation | Exit code |
| --- | --- | --- |
| [`proved.json`](reports/proved.json) | The code is correct. | 0 |
| [`failed.json`](reports/failed.json) | `price - paid` is replaced by `price` in the code. | 1 |
| [`error.json`](reports/error.json) | The base version does not exist. | 2 |
| [`review.json`](reports/review.json) | The model changed, and gives the same results as before. | 3 |
| [`replay.json`](reports/replay.json) | `--replay` runs the functions with the input of `failed.json`. | 1 |

## How to read it

Read the fields in this order:

1. **`schema_version`** must be `1`. Reject another version.
2. **`exit_code`** is the same as the exit code of the process. `0` is the only success.
3. **`complete`** is `false` if a selected check has no result, or if the comparison did not run. `issues` gives the reason.
4. **`scope`** is `local` if the run included each registered case and system. It is `partial` if `--only` left out a case or a system, and also if a system was skipped because `--tla` is missing. So `--only` can also give `local`, if it selects everything. It is `replay` if the run used `--replay`. Such a run proves nothing. It is `gate` if the run used [`--gate`](GATE.md). Such a run always includes everything that is registered.
5. **`subjects`** contains each selected case and system with its result.
6. **`comparison`** contains the result of `--base`. It is `null` without this option.

`fingerprints` of a case contains two hashes. `specification` belongs to the model, its rules, and their types and helpers. `program` also contains the code. Two reports with the same `program` are about the same functions. A hash is `null` if py-fv cannot read this part.

A report can contain a failed proof, a changed model and an issue at the same time. So look at all three.

| Question | Answer in the report |
| --- | --- |
| Is the code proved? | `methods.prove.summary` is `PROVED`. |
| Did the generated tests succeed? | `methods.test.summary` is `TESTED`. See [The result of generated tests](#the-result-of-generated-tests). |
| Which methods does the case need? | `required`. `methods` contains exactly these methods, and also `replay` after `--replay`. |
| Which goal failed? | The entries of `methods.prove.goals` with a `status` other than `proved`. The text form shows equal failures only one time, but this list contains all of them. If the list is empty, `reason` says why. |
| For which input did the goal fail? | `witness` of this goal. See [The witness of a failed goal](#the-witness-of-a-failed-goal). |
| Did TLC check the system? | `methods.tlc.summary` is `CHECKED`. `SKIPPED` means that `--tla` is missing. |
| Did a check not run? | The summary is `NOT RUN`. |
| Did the specification change? | `comparison.status` is `changed`. |
| Must a person approve this change? | `comparison.needs_approval` is `true`. This does not depend on `--accept-model-changes`. A new case changes the specification, but does not need an approval. |
| Does the new code agree with the old model? | `old_model.agrees` in `comparison.items`: `true`, `false`, or `null` if this is not certain. It does not replace the approval. |
| What does this version not check any more? | `lost` in `comparison.items`. See [the messages](GATE.md#a-weaker-check). |
| Why did TLC fail? | `methods.tlc.outcome` is a fixed value, for example `VIOLATION`. |

`next_action` is a suggestion. With `--gate`, it is the [action of the strict rules](GATE.md#order-of-the-rules). Without this option, it is one of these:

| Value | Meaning |
| --- | --- |
| `none` | All checks passed, and the run was complete. |
| `run_full` | The checks passed, but the run left out something: a case, a system or the comparison with `--base`. |
| `investigate` | A check failed. |
| `review` | A person must approve a changed specification. |
| `hold` | The check could not run completely. |

## The decision of the strict rules

`gate` is `null` without the option [`--gate`](GATE.md). With it, `gate` contains the facts and the reasons. This is the end of a report for a case with a smaller type:

```json
"gate": {
  "integrity": "valid",
  "comparison": "weakened",
  "approval": "none",
  "replay": "none",
  "findings": [
    {
      "action": "review",
      "reason": "needs_approval",
      "detail": "the comparison is weakened, and the approval is none",
      "obligation": null
    },
    {
      "action": "eligible",
      "reason": "passed",
      "detail": "the outcome is PROVED",
      "obligation": {"project": ".", "kind": "case", "name": "billing", "method": "prove"}
    }
  ]
},
"next_action": "review",
"exit_code": 3
```

- **The first finding decides.** The other findings stay in the list.
- **The facts come only from the other parts of the report.** So a program can calculate them again, and compare.
- **`run.head` is the commit**, and `run.dirty` must be `false`. Without `--gate`, both are `null`, and the runner can add them.
- **`project` is the path from the root of the repository.** Without `--gate`, it is the path in the command.

## The witness of a failed goal

`witness` is `null` if no solver refuted the goal. Otherwise it says what py-fv knows about an input for which the goal fails:

| `status` | Meaning | `arguments` |
| --- | --- | --- |
| `candidate` | A complete input. Each value has the correct type, and is inside the limits of the model. | All arguments |
| `intermediate` | The goal starts in the middle of a loop, from any totals and any item. Perhaps no input reaches them. | Empty |
| `incomplete` | A parameter has no exact value. py-fv has exact values only for `int` and `bool`, and only for numbers with up to 640 digits. | Empty |
| `unavailable` | There are no usable values. For example, only cvc5 refuted the goal. | Empty |

`reason` explains each status except `candidate`. For the billing example, the arguments are:

```json
[
  {"name": "price", "kind": "positional_or_keyword", "type": "int", "value": "2"},
  {"name": "paid", "kind": "positional_or_keyword", "type": "int", "value": "1"}
]
```

- **A number is a text**, because some JSON readers round a long number. A `bool` is `true` or `false`.
- **py-fv calculates the goal again** with exactly these arguments, and it must fail. If it does not, the status is `unavailable`.
- **An argument can be missing in `display_values`.** z3 gives no value for a parameter that does not change this failure. The witness then contains `0` or `false` for it. The calculation includes this value too.
- **Nobody ran the functions.** So a candidate does not confirm a difference, and it never changes the result of the proof.
- **The results can also be equal.** A goal is about the results only if `is_result` is `true`. Another goal can fail for a different reason: for example, the code gives a helper function a number outside of its type. So a different result confirms only the goals with `is_result`, also if another goal has the same arguments.
- **A goal can be about one field of the result.** `result_path` contains the names, for example `["payment", "paid"]`. It is empty for the complete result, and `null` if `is_result` is `false`. A difference in one field does not confirm a goal about another field.
- **An old report has no `witness`, no `is_result` and no `result_path`.** Then treat the input as `unavailable`.
- **Check the arguments before you use them.** `arguments_from` in [`witness.py`](../src/pyfv/witness.py) does this. It needs the parameters of the approved model, and rejects each other name, type, order or form. The option `--replay` does all of this for you.

## The result of generated tests

A case with `require = ["test"]` has [generated tests](TESTS.md), and `methods.test` contains the result:

| Field | Content |
| --- | --- |
| `summary` | `TESTED`, `FAILED`, or `NOT TESTED` if a part of the run is missing. |
| `outcomes` | Each different [result](TESTS.md#the-results). `TESTED` is always alone. |
| `confirmation` | The fact `replay` for the [strict rules](GATE.md). |
| `plan`, `generator_version` | The complete plan, also with the default values. The same plan and version give the same inputs. |
| `sample` | How many inputs ran. It is `null` if not all of them ran. |
| `findings` | One example for each kind of problem: the outcome, the reason, the input, and what both functions did. `original` is the input of the plan, if `arguments` is a simpler one. |

`TESTED` is only about these inputs. So it is not enough if `required` also contains `prove`.

## The result of a replay

With [`--replay`](REPLAY.md), `methods.replay` contains the result, and the summary of each required method is `NOT RUN`.

| Field | Content |
| --- | --- |
| `summary` | `SAME RESULTS`, `DIFFERENT RESULTS` or `NO CONCLUSION`. One difference is enough for `DIFFERENT RESULTS`. So look at each input. |
| `inputs` | One entry for each goal of a report that is not proved, and for each saved input. If the proof failed without any goal, or if a generated test in the report did not succeed, there is one entry without a `goal`. `outcome` is one of the [results](REPLAY.md#the-result-for-each-input). `model` and `code` contain what the functions did. |
| `inputs[].confirms_goal` | `true` if this input shows the failure of exactly this goal, for exactly the program of the report. |
| `confirmation` | The fact `replay` for the [strict rules](GATE.md). It is `confirmed` only if `confirms_goal` is `true` for each entry. It says nothing about the end of the run. So also look at `exit_code` and `issues`. |
| `reports` | Each JSON report that gave an input, with its SHA-256 hash. The confirmation is only about these files. A report that says that the case is proved is not in the list. |
| `unused_inputs` | One entry for each input that did not run, with its `file`, `case` and `goal`. It belongs to another case, or it is in the folder of `--save`. If `is_current` is `false`, the file has other functions than the ones that are registered for its case now. Then a person must check [the name of the case](REPLAY.md#the-name-of-a-case). |

A confirmation belongs only to the program with the same `fingerprints.program`. After each change of the code, the proof must run again. A confirmation also belongs only to the reports in `reports`. The replay guide lists [what a program must check](REPLAY.md#use-a-confirmation-in-another-program) before it uses a confirmation.

## Issues

An issue always gives the exit code 2. The results before the issue stay in the report.

| Code | Reason |
| --- | --- |
| `project_not_found` | The folder of the project does not exist. |
| `invalid_registration` | `pyproject.toml` contains an error. |
| `no_match` | No case or system has the name after `--only`, or nothing is registered. |
| `program_error` | Python cannot import the project, or the project stops its process, also after the answer. Or the answer is not complete. Or the import [changes a file or starts a program](DESIGN.md#53-the-project-never-decides-the-verdict): then the processes could load different files. With `--replay`, the import can also need too much time. |
| `not_independent` | The code and the model of a case use each other. |
| `not_tested` | The generated tests of a case are not complete. `findings` contains the reason. |
| `tool_error` | TLC cannot run, for example because Java is missing. Or the generated tests cannot start, for example on Windows. Or py-fv stopped, because it has a mistake: then the message starts with `py-fv stopped`. |
| `base_unavailable` | The comparison with `--base` is not possible. |
| `stale_checkout` | The folder does not have exactly the files of one commit, or they changed during the check. Only with [`--gate`](GATE.md#one-commit). |
| `nothing_checked` | No selected case or system was checked. Or the path after `--replay` has no input for the case. |
| `invalid_input` | A file after `--replay` does not exist or is not valid. Or its functions do not belong to its hashes or to its case. Or a report contradicts the present program: it has other goals, an input does not break its goal, an input breaks a proved goal, or another report refutes it. Or two files contradict each other. Or a file about the present model has arguments or result fields that this model cannot have. Or a saved input names a goal that did not fail for its arguments. |
| `incomplete_replay` | At least one input is `stale` or `failed`. |
| `not_saved` | The path after `--save` is not a folder, or py-fv cannot read or write it. Or a file with the new name exists, but it is not a saved input. |
| `replay_unavailable` | `--replay` does not work on Windows. It also needs a case that requires a proof. |

## Limits of version 1

- **The report is not a permission to merge.** A program can write any JSON file. A CI system must run py-fv itself, and decide with its own rules. [GATE.md](GATE.md) describes strict rules for this.
- **The report does not always name the checked commit.** Without `--gate`, `head` and `dirty` are `null`. The runner knows them, and must add them.
- **`display_values` are texts for a person.** They are not Python code, so do not evaluate them. They can also be incomplete or empty. A program must use `witness`.
- **`witness` supports only `int` and `bool` now.** A parameter with a `Literal`, a dataclass or a tuple gives `incomplete`.
- **`old_model.agrees` is `null` in many cases.** It is `false` only if a goal about the results is refuted outside a loop. It is also `null` if the check used an old file for the new code. `message` and `prove` contain the details.
- **Another run can show other values** for the same failure.
- **`where` contains only the name of a file**, and not its folder.
- **Long texts are shorter in the report.** After 10,000 characters, a text ends with the number of the missing ones. `omitted_details` counts the missing lines.
- **Some errors give no report.** Examples are an unknown option, a signal and an unexpected error of py-fv. The standard output is then empty, and the exit code is not 0. Treat a missing or incorrect report as a failure.

A later version of py-fv can add a field without a new `schema_version`. So ignore a field that you do not know. But reject an unknown value of a field with a fixed list, for example `summary`.
